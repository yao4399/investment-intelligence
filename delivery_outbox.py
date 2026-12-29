"""Crash-resilient delivery state shared by the Weibo and Xueqiu monitors.

The archive checkpoint and the delivery acknowledgement are deliberately
separate.  A newly discovered post is first recorded here; only then may the
crawler advance its archive checkpoint.  Every state transition is persisted
with an atomic replace so one bad message or process exit cannot erase the
rest of the queue.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator


SENDING_STALE_SECONDS = 900  # 15 minutes: recover even if OS recycled sender_pid
DELIVERY_UNKNOWN_MAX_AUTO_ATTEMPTS = 3

DELIVERY_STATES = {
    "pending",
    "sending",
    "sent",
    "filtered",
    "retryable_failed",
    "delivery_unknown",
}
TERMINAL_STATES = {"sent", "filtered"}
UNRESOLVED_STATES = DELIVERY_STATES - TERMINAL_STATES


class OutboxCorruptionError(RuntimeError):
    """Raised instead of silently discarding delivery state."""


@dataclass
class DeliveryRunResult:
    sent_count: int = 0
    filtered_count: int = 0
    retryable_failed_count: int = 0
    delivery_unknown_count: int = 0
    error: str | None = None

    def __iter__(self):
        """Keep the former ``sent_count, error = result`` API working."""
        yield self.sent_count
        yield self.error


def _now_iso(now: dt.datetime | None = None) -> str:
    value = now or dt.datetime.now().astimezone()
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.datetime.now().astimezone().tzinfo)
    return value.astimezone().isoformat(timespec="seconds")


def _parse_time(value: Any) -> dt.datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.datetime.now().astimezone().tzinfo)
    return parsed.astimezone()


def atomic_write_bytes(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Durably replace one file without exposing a partially written version."""
    path.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix=".%s." % path.name,
        suffix=".tmp",
        dir=str(path.parent),
    )
    temporary = Path(temporary_name)
    try:
        os.fchmod(file_descriptor, mode)
        with os.fdopen(file_descriptor, "wb") as handle:
            file_descriptor = -1
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        try:
            directory_fd = os.open(str(path.parent), os.O_RDONLY)
        except OSError:
            directory_fd = -1
        if directory_fd >= 0:
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        if file_descriptor >= 0:
            os.close(file_descriptor)
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def atomic_write_json(path: Path, payload: dict[str, Any], mode: int = 0o600) -> None:
    atomic_write_text(
        path,
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        mode=mode,
    )


class DeliveryOutbox:
    """Small file-backed outbox with a lock and atomic state transitions."""

    schema_version = "delivery-outbox-v1"

    def __init__(
        self,
        path: Path,
        *,
        platform: str,
        account_id: str,
        account_name: str,
        now_fn: Callable[[], dt.datetime] | None = None,
    ):
        self.path = Path(path)
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        self.platform = platform
        self.account_id = str(account_id)
        self.account_name = account_name
        self.now_fn = now_fn or (lambda: dt.datetime.now().astimezone())

    def _empty(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "platform": self.platform,
            "account_id": self.account_id,
            "account_name": self.account_name,
            "updated_at": _now_iso(self.now_fn()),
            "items": {},
        }

    def _read(self) -> dict[str, Any]:
        if not self.path.exists():
            return self._empty()
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise OutboxCorruptionError(
                "投递队列无法读取，已停止推进检查点以避免漏推：%s" % self.path
            ) from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), dict):
            raise OutboxCorruptionError(
                "投递队列格式无效，已停止推进检查点以避免漏推：%s" % self.path
            )
        if self.platform != "manual" and (
            payload.get("platform", self.platform) != self.platform
            or (self.account_id != "unknown" and str(payload.get("account_id", self.account_id)) != self.account_id)
        ):
            raise OutboxCorruptionError("投递队列所属平台或账号不匹配，已暂停该账号")
        for post_id, item in payload["items"].items():
            if not isinstance(item, dict) or item.get("state") not in DELIVERY_STATES:
                raise OutboxCorruptionError(
                    "投递队列包含无效状态 post_id=%s path=%s" % (post_id, self.path)
                )
        return payload

    @contextmanager
    def _transaction(self, *, write_only_if_changed: bool = False) -> Iterator[dict[str, Any]]:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+", encoding="utf-8") as lock:
            try:
                os.chmod(self.lock_path, 0o600)
            except OSError:
                pass
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            payload = self._read()
            before = (
                json.dumps(payload.get("items", {}), sort_keys=True, ensure_ascii=False)
                if write_only_if_changed
                else None
            )
            yield payload
            if write_only_if_changed:
                after = json.dumps(payload.get("items", {}), sort_keys=True, ensure_ascii=False)
                if after == before and self.path.exists():
                    return
            payload["updated_at"] = _now_iso(self.now_fn())
            atomic_write_json(self.path, payload)

    def import_legacy(
        self,
        *,
        sent_ids: set[str] | None = None,
        filtered_ids: set[str] | None = None,
        failed_posts: dict[str, Any] | None = None,
    ) -> None:
        sent_ids = sent_ids or set()
        filtered_ids = filtered_ids or set()
        failed_posts = failed_posts or {}
        if not sent_ids and not filtered_ids and not failed_posts:
            return
        now = _now_iso(self.now_fn())
        with self._transaction(write_only_if_changed=True) as payload:
            items = payload["items"]
            for post_id in sent_ids:
                items.setdefault(
                    str(post_id),
                    {"post_id": str(post_id), "state": "sent", "migrated_at": now, "migrated": True},
                )
            for post_id in filtered_ids:
                items.setdefault(
                    str(post_id),
                    {"post_id": str(post_id), "state": "filtered", "migrated_at": now, "migrated": True},
                )
            for post_id, failure in failed_posts.items():
                if str(post_id) in items:
                    continue
                failure = failure if isinstance(failure, dict) else {}
                items[str(post_id)] = {
                    "post_id": str(post_id),
                    "state": "retryable_failed",
                    "attempts": int(failure.get("attempts", 0) or 0),
                    "last_failed_at": failure.get("last_failed_at") or now,
                    "last_error": str(failure.get("error") or "legacy delivery failure")[:500],
                    "last_error_type": "LegacyDeliveryFailure",
                    "migrated": True,
                }

    def enqueue(self, post_id: str, post: dict[str, Any], published_at: str | None) -> bool:
        post_id = str(post_id)
        now = _now_iso(self.now_fn())
        created = False
        with self._transaction() as payload:
            items = payload["items"]
            existing = items.get(post_id)
            if existing is None:
                items[post_id] = {
                    "post_id": post_id,
                    "state": "pending",
                    "post": post,
                    "published_at": published_at,
                    "enqueued_at": now,
                    "updated_at": now,
                    "attempts": 0,
                }
                created = True
            elif existing.get("state") not in TERMINAL_STATES and not existing.get("post"):
                existing["post"] = post
                existing["published_at"] = published_at
                existing["updated_at"] = now
        return created

    def recover_interrupted_sends(self) -> int:
        if not self.path.exists():
            return 0
        recovered = 0
        now_value = self.now_fn().astimezone()
        now = _now_iso(now_value)
        retry_at = _now_iso(now_value + dt.timedelta(hours=6))
        with self._transaction(write_only_if_changed=True) as payload:
            for item in payload["items"].values():
                if item.get("state") != "sending":
                    continue
                started_at = _parse_time(item.get("sending_started_at") or item.get("last_attempt_at"))
                stale_send = (
                    started_at is not None
                    and (now_value - started_at).total_seconds() >= SENDING_STALE_SECONDS
                )
                sender_pid = int(item.get("sender_pid", 0) or 0)
                if sender_pid > 0 and not stale_send:
                    try:
                        os.kill(sender_pid, 0)
                    except ProcessLookupError:
                        pass
                    except PermissionError:
                        continue
                    else:
                        continue
                item.update(
                    {
                        "state": "delivery_unknown",
                        "updated_at": now,
                        "last_failed_at": now,
                        "last_error_type": "InterruptedWhileSending",
                        "last_error": (
                            "发送超过15分钟未落盘，已按异常中断恢复，服务端可能已经收到消息。"
                            if stale_send
                            else "进程在发送确认落盘前退出，服务端可能已经收到消息。"
                        ),
                        "next_attempt_at": retry_at,
                        "possible_duplicate_on_retry": True,
                    }
                )
                item.pop("sender_pid", None)
                item.pop("sending_started_at", None)
                recovered += 1
        return recovered

    def ready_items(self) -> list[dict[str, Any]]:
        now = self.now_fn().astimezone()
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_SH)
            payload = self._read()
        result = []
        for item in payload["items"].values():
            state = item.get("state")
            if state not in {"pending", "retryable_failed", "delivery_unknown"}:
                continue
            if state == "delivery_unknown" and int(item.get("attempts", 0) or 0) >= DELIVERY_UNKNOWN_MAX_AUTO_ATTEMPTS:
                continue
            retry_at = _parse_time(item.get("next_attempt_at"))
            if retry_at is not None and retry_at > now:
                continue
            if isinstance(item.get("post"), dict):
                result.append(dict(item))
        return sorted(
            result,
            key=lambda item: str(item.get("published_at") or item.get("enqueued_at") or ""),
            reverse=True,
        )

    def mark_sending(self, post_id: str, idempotency_key: str | None = None) -> bool:
        now = _now_iso(self.now_fn())
        with self._transaction() as payload:
            item = payload["items"][str(post_id)]
            if item.get("state") not in {"pending", "retryable_failed", "delivery_unknown"}:
                return False
            item.update(
                {
                    "state": "sending",
                    "updated_at": now,
                    "last_attempt_at": now,
                    "sending_started_at": now,
                    "attempts": int(item.get("attempts", 0) or 0) + 1,
                    "sender_pid": os.getpid(),
                }
            )
            if idempotency_key:
                item["idempotency_key"] = idempotency_key
            item.pop("next_attempt_at", None)
        return True

    def resolve_unknown(self, post_id: str, decision: str, note: str = "") -> dict[str, Any]:
        """Manually resolve a stuck delivery_unknown (or retryable_failed) entry."""
        if decision not in {"mark_sent", "retry_once", "mark_filtered"}:
            raise ValueError(f"Unsupported resolution decision: {decision}")
        now = _now_iso(self.now_fn())
        with self._transaction() as payload:
            item = payload["items"].get(str(post_id))
            if not isinstance(item, dict):
                raise KeyError(f"post_id not found in outbox: {post_id}")
            if item.get("state") not in {"delivery_unknown", "retryable_failed", "pending"}:
                raise ValueError(f"post_id={post_id} is already in state {item.get('state')}")
            if decision == "mark_sent":
                item.update({"state": "sent", "updated_at": now, "sent_at": now, "manual_resolution": note or "confirmed_sent"})
                for key in ("next_attempt_at", "last_error", "last_error_type", "possible_duplicate_on_retry", "sender_pid", "sending_started_at"):
                    item.pop(key, None)
            elif decision == "mark_filtered":
                item.update(
                    {
                        "state": "filtered",
                        "updated_at": now,
                        "filtered_at": now,
                        "filter_category": "人工处置",
                        "filter_reason": note or "人工确认为无需补发",
                        "manual_resolution": note or "confirmed_filtered",
                    }
                )
                for key in ("next_attempt_at", "sender_pid", "sending_started_at"):
                    item.pop(key, None)
            else:
                # retry_once: re-arm as pending with attempts reset below cap
                item.update(
                    {
                        "state": "pending",
                        "updated_at": now,
                        "attempts": 0,
                        "manual_resolution": note or "manual_retry_once",
                    }
                )
                item.pop("next_attempt_at", None)
                item.pop("sender_pid", None)
                item.pop("sending_started_at", None)
            return dict(item)

    def mark_sent(self, post_id: str, provider_message_id: str | None = None) -> None:
        now = _now_iso(self.now_fn())
        with self._transaction() as payload:
            item = payload["items"][str(post_id)]
            item.update({"state": "sent", "updated_at": now, "sent_at": now})
            if provider_message_id:
                item["provider_message_id"] = provider_message_id
            for key in (
                "next_attempt_at",
                "last_error",
                "last_error_type",
                "possible_duplicate_on_retry",
                "sender_pid",
            ):
                item.pop(key, None)

    def mark_filtered(self, post_id: str, category: str, reason: str) -> None:
        now = _now_iso(self.now_fn())
        with self._transaction() as payload:
            item = payload["items"][str(post_id)]
            item.update(
                {
                    "state": "filtered",
                    "updated_at": now,
                    "filtered_at": now,
                    "filter_category": category,
                    "filter_reason": reason,
                }
            )
            item.pop("next_attempt_at", None)
            item.pop("sender_pid", None)

    def mark_failed(self, post_id: str, exc: Exception, *, delivery_unknown: bool) -> None:
        now_value = self.now_fn()
        now = _now_iso(now_value)
        with self._transaction() as payload:
            item = payload["items"][str(post_id)]
            attempts = int(item.get("attempts", 0) or 0)
            if item.get("state") != "sending":
                attempts += 1
            if delivery_unknown:
                delay = dt.timedelta(hours=6)
                state = "delivery_unknown"
            else:
                delay = dt.timedelta(minutes=min(360, 5 * (2 ** max(0, attempts - 1))))
                state = "retryable_failed"
            item.update(
                {
                    "state": state,
                    "updated_at": now,
                    "last_failed_at": now,
                    "last_error_type": type(exc).__name__,
                    "last_error": str(exc)[:500],
                    "attempts": attempts,
                    "next_attempt_at": _now_iso(now_value + delay),
                    "possible_duplicate_on_retry": bool(delivery_unknown),
                }
            )
            item.pop("sender_pid", None)

    def snapshot(self) -> dict[str, Any]:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_SH)
            return self._read()

    def health(self, *, delivery_enabled: bool) -> dict[str, Any]:
        items = list(self.snapshot()["items"].values())
        unresolved = [item for item in items if item.get("state") in UNRESOLVED_STATES]
        failed = [item for item in items if item.get("state") == "retryable_failed"]
        unknown = [item for item in items if item.get("state") == "delivery_unknown"]
        unknown_exhausted = [
            item
            for item in unknown
            if int(item.get("attempts", 0) or 0) >= DELIVERY_UNKNOWN_MAX_AUTO_ATTEMPTS
        ]
        sending = [item for item in items if item.get("state") == "sending"]
        dates = [
            _parse_time(item.get("enqueued_at"))
            for item in unresolved
            if _parse_time(item.get("enqueued_at")) is not None
        ]
        sent_dates = [
            _parse_time(item.get("sent_at"))
            for item in items
            if item.get("state") == "sent" and _parse_time(item.get("sent_at")) is not None
        ]
        return {
            "delivery_enabled": delivery_enabled,
            "delivery_ok": None
            if not delivery_enabled
            else not unresolved,
            "pending_count": len(unresolved),
            "failed_count": len(failed),
            "delivery_unknown_count": len(unknown),
            "delivery_unknown_exhausted_count": len(unknown_exhausted),
            "sending_count": len(sending),
            "oldest_pending_at": _now_iso(min(dates)) if dates else None,
            "last_delivery_at": _now_iso(max(sent_dates)) if sent_dates else None,
        }

    def legacy_state(self) -> dict[str, Any]:
        items = self.snapshot()["items"]
        failed = {
            post_id: {
                "attempts": int(item.get("attempts", 0) or 0),
                "last_failed_at": item.get("last_failed_at"),
                "error": item.get("last_error", ""),
                "state": item.get("state"),
            }
            for post_id, item in items.items()
            if item.get("state") in {"retryable_failed", "delivery_unknown"}
        }
        return {
            "sent_post_ids": sorted(
                post_id for post_id, item in items.items() if item.get("state") == "sent"
            ),
            "filtered_post_ids": sorted(
                post_id for post_id, item in items.items() if item.get("state") == "filtered"
            ),
            "failed_posts": failed,
        }


def _cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect or manually resolve delivery_outbox.json entries.")
    sub = parser.add_subparsers(dest="command", required=True)
    inspect_p = sub.add_parser("inspect", help="Show unresolved entries in an outbox file.")
    inspect_p.add_argument("--outbox", required=True)
    resolve_p = sub.add_parser("resolve", help="Manually resolve a stuck delivery_unknown/failed entry.")
    resolve_p.add_argument("--outbox", required=True)
    resolve_p.add_argument("--post-id", required=True)
    resolve_p.add_argument("--decision", choices=("mark_sent", "retry_once", "mark_filtered"), required=True)
    resolve_p.add_argument("--note", default="")
    args = parser.parse_args(argv)
    outbox = DeliveryOutbox(Path(args.outbox), platform="manual", account_id="-", account_name="-")
    if args.command == "inspect":
        snap = outbox.snapshot()
        unresolved = {
            pid: item
            for pid, item in snap.get("items", {}).items()
            if item.get("state") in UNRESOLVED_STATES
        }
        print(json.dumps({"health": outbox.health(delivery_enabled=True), "unresolved": unresolved}, ensure_ascii=False, indent=2))
        return 0
    updated = outbox.resolve_unknown(args.post_id, args.decision, note=args.note)
    print(json.dumps(updated, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())
