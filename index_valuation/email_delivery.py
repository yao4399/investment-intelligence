"""Durable email outbox; uncertain submissions are never blindly retried."""

from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

from delivery_outbox import atomic_write_json
from .smtp_delivery import SMTPDeliveryError, message_id

SCHEMA_VERSION = "index-email-delivery-v1"
EMAIL_PATTERN = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def _now():
    return dt.datetime.now(dt.timezone.utc)


def _target(config):
    if config.get("transport") == "smtp":
        value = [config.get("recipient"), "smtp", config.get("sender"),
                 config.get("smtp_host"), config.get("smtp_port"), config.get("smtp_security")]
        return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()
    value = [config.get("recipient"), config.get("transport"), config.get("sent_mailbox")]
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()


class AppleMailTransport:
    def __init__(self, script: Path, config: dict):
        self.script = Path(script)
        self.recipient = str(config["recipient"])
        self.sent_mailbox = str(config.get("sent_mailbox") or "Sent Mail")
        self.timeout = min(60, max(5, int(config.get("timeout_seconds") or 30)))

    def _call(self, mode, subject, body=None):
        args = ["/usr/bin/osascript", str(self.script), mode, self.recipient,
                subject, self.sent_mailbox]
        if body is not None:
            descriptor, path = tempfile.mkstemp(prefix="index-email-", suffix=".txt")
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    handle.write(body)
                args.append(path)
                result = subprocess.run(args, capture_output=True, text=True, timeout=self.timeout,
                                        check=False)
            finally:
                Path(path).unlink(missing_ok=True)
        else:
            result = subprocess.run(args, capture_output=True, text=True, timeout=self.timeout,
                                    check=False)
        if result.returncode:
            raise RuntimeError("Apple Mail %s failed: %s" %
                               (mode, (result.stderr or result.stdout).strip()[:300]))
        return result.stdout.strip()

    def found_in_sent(self, subject):
        result = self._call("check", subject)
        if result not in {"FOUND", "NOT_FOUND"}:
            raise RuntimeError("unexpected Apple Mail Sent lookup result")
        return result == "FOUND"

    def send(self, subject, body):
        if self._call("send", subject, body) != "SEND_REQUESTED":
            raise RuntimeError("Apple Mail did not acknowledge send request")


def review_rows(state):
    """Small, non-secret projection. Never copy SMTP text, subjects or recipients."""
    rows = []
    for key, item in sorted(state["outbox"].items(), reverse=True):
        if item["state"] == "sent" and not item.get("review"):
            continue
        error = str(item.get("last_error") or "")
        label = next((name for name in ("SMTPDeliveryError", "RuntimeError", "TimeoutError",
                      "interrupted_submission_requires_review", "recipient_or_transport_changed_requires_review",
                      "sent_folder_check_failed", "delivery_uncertain") if error.startswith(name)), None)
        rows.append(dict(batch=key, state=item["state"], attempts=item["attempts"],
                         last_error=label or ("其他交付错误" if error else "无"),
                         failed_at=item.get("last_failed_at"), review=item.get("review"),
                         expired_at=item.get("expired_at")))
    return rows


def _save(path, state):
    unresolved = [item for item in state["outbox"].values() if item["state"] not in {"sent", "expired"}]
    state["delivery_health"] = {
        "delivery_ok": not unresolved,
        "pending_count": len(unresolved),
        "expired_count": sum(item["state"] == "expired" for item in state["outbox"].values()),
        "sent_count": sum(item["state"] == "sent" for item in state["outbox"].values()),
        "failed_count": sum(item["state"] in {"retryable_failed", "delivery_unknown"}
                            for item in unresolved),
        "delivery_unknown_count": sum(item["state"] == "delivery_unknown" for item in unresolved),
        "oldest_pending_at": min((item["created_at"] for item in unresolved), default=None),
        "last_delivery_at": max((item["sent_at"] for item in state["outbox"].values()
                                  if item.get("sent_at")), default=None),
    }
    atomic_write_json(path, state)
    os.chmod(path, 0o600)
    if path.name in {"index_valuation_email_state.json", "evening_email_state.json"}:
        # A presentation failure must never downgrade an accepted SMTP submission.
        try:
            atomic_write_json(path.with_suffix(".health.json"), dict(state["delivery_health"], reviews=review_rows(state)))
        except (OSError, ValueError, TypeError, KeyError) as exc:
            print("email health snapshot unavailable:", type(exc).__name__)


AUTO_SLOTS = {"morning", "evening", "failure-morning", "failure-evening"}
SHANGHAI = dt.timezone(dt.timedelta(hours=8))
RETRY_DELAYS = (300, 900, 1800)


def _expired(item, now):
    expiry = item.get("expires_at")
    if expiry and now >= dt.datetime.fromisoformat(expiry):
        return True
    local = now.astimezone(SHANGHAI)
    if item["calendar_date"] != local.date().isoformat():
        return True
    return item["slot"].endswith("morning") and local.hour >= 20


def _retry_due(item, config, now):
    if (item.get("retry_policy") != "scheduled-smtp-v1"
            or item["state"] not in {"pending", "retryable_failed"}
            or item.get("requires_review") or item["slot"] not in AUTO_SLOTS
            or config.get("enabled") is not True or config.get("auto_send_enabled") is False
            or config.get("transport") != "smtp" or item["target"] != _target(config)
            or _expired(item, now)):
        return False
    attempts = item["attempts"]
    if attempts > len(RETRY_DELAYS):
        return False
    since = dt.datetime.fromisoformat(item.get("last_failed_at") or item["created_at"])
    return (now - since).total_seconds() >= RETRY_DELAYS[max(0, attempts - 1)]


def recover_scheduled(state_path, config, transport_factory):
    """Sweep the index ledger only. Recheck each claim under the normal send lock."""
    path = Path(state_path)
    if not path.exists():
        return 0
    due = []
    with path.with_suffix(path.suffix + ".lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        state = json.loads(path.read_text(encoding="utf-8"))
        if state.get("schema_version") != SCHEMA_VERSION:
            raise ValueError("unknown email ledger")
        changed = False
        now = _now()
        for key, item in state["outbox"].items():
            if item["state"] in {"sent", "expired", "delivery_unknown"}:
                continue
            if item["state"] == "sending":
                item.update(state="delivery_unknown", requires_review=True,
                            last_error="interrupted_submission_requires_review")
                changed = True
                continue
            if item.get("slot") not in AUTO_SLOTS or key != item["calendar_date"] + ":" + item["slot"]:
                continue
            if item["state"] not in {"pending", "retryable_failed"}:
                continue
            if _expired(item, now):
                item.update(state="expired", expired_at=now.isoformat())
                changed = True
            elif _retry_due(item, config, now):
                due.append(item)
        if changed or (path.name == "index_valuation_email_state.json" and not path.with_suffix(".health.json").exists()):
            _save(path, state)
    if not due:
        return 0
    transport = transport_factory(config)
    failures = 0
    for item in due:
        failures += deliver(path, config, item["calendar_date"], item["slot"],
                            item["subject"], item["body"], item.get("expires_at"),
                            transport, retry_only=True)
    return int(failures > 0)


def deliver(state_path, config, calendar_date, slot, subject, body, expiry, transport, *, html_body=None, report_context=None, format_version=None, retry_only=False):
    """Freeze once per date/slot. Reconcile uncertainty in Sent, never blindly resend."""
    if not EMAIL_PATTERN.fullmatch(str(config.get("recipient") or "")):
        raise ValueError("invalid email recipient")
    if config.get("transport") not in {"apple_mail", "smtp"}:
        raise ValueError("unsupported email transport")
    state_path = Path(state_path)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = state_path.with_suffix(state_path.suffix + ".lock")
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads(state_path.read_text()) if state_path.exists() else {
            "schema_version": SCHEMA_VERSION, "outbox": {}}
        if state.get("schema_version") != SCHEMA_VERSION or not isinstance(state.get("outbox"), dict):
            raise ValueError("invalid email delivery state; audit before continuing")
        key = calendar_date + ":" + slot
        item = state["outbox"].get(key)
        if retry_only and (not item or not _retry_due(item, config, _now())):
            return 0
        if item is None:
            item = {
                "state": "pending", "subject": subject, "body": body,
                "html_body": html_body, "report_context": report_context, "format_version": format_version,
                "target": _target(config), "created_at": _now().isoformat(),
                "expires_at": expiry, "attempts": 0,
                "calendar_date": calendar_date, "slot": slot,
            }
            if slot in AUTO_SLOTS and config["transport"] == "smtp":
                item["retry_policy"] = "scheduled-smtp-v1"
            state["outbox"][key] = item
            _save(state_path, state)
        # A confirmed slot remains deduplicated across a transport/account migration.
        if item["state"] == "sent":
            return 0
        if item["state"] == "expired":
            return 1
        if item.get("target") != _target(config):
            item["last_error"] = "recipient_or_transport_changed_requires_review"
            item["requires_review"] = True
            _save(state_path, state)
            return 1
        if item["state"] == "sending":
            item["state"] = "delivery_unknown"
            _save(state_path, state)
        try:
            already_sent = False if config["transport"] == "smtp" else transport.found_in_sent(item["subject"])
        except Exception as exc:
            if item["state"] != "delivery_unknown":
                item["state"] = "retryable_failed"
            item["last_error"] = "sent_folder_check_failed: %s: %s" % (type(exc).__name__, exc)
            _save(state_path, state)
            return 1
        if already_sent:
            item["state"] = "sent"
            item["sent_at"] = _now().isoformat()
            item["receipt"] = "verified_in_apple_mail_sent"
            item.pop("last_error", None)
            _save(state_path, state)
            return 0
        if item["state"] == "delivery_unknown":
            item["last_error"] = "delivery_uncertain; review_outbox_before_retry"
            item["requires_review"] = True
            _save(state_path, state)
            return 1
        if item.get("expires_at") and _now() >= dt.datetime.fromisoformat(item["expires_at"]):
            item["state"] = "expired"
            item["last_error"] = "fund_snapshot_expired_requires_new_batch"
            item["requires_review"] = True
            _save(state_path, state)
            return 1
        item["state"] = "sending"
        item["attempts"] += 1
        item["last_attempt_at"] = _now().isoformat()
        _save(state_path, state)
        try:
            if config["transport"] == "smtp":
                item["message_id"] = message_id(config, key)
                _save(state_path, state)
                if item.get("html_body"):
                    receipt = transport.send(item["subject"], item["body"], item["message_id"], html_body=item["html_body"])
                else:
                    receipt = transport.send(item["subject"], item["body"], item["message_id"])
                item["state"] = "sent"
                item["sent_at"] = _now().isoformat()
                item["receipt"] = receipt
                item.pop("last_error", None)
                item.pop("requires_review", None)
                _save(state_path, state)
                return 0
            transport.send(item["subject"], item["body"])
            for _ in range(8):
                if transport.found_in_sent(item["subject"]):
                    item["state"] = "sent"
                    item["sent_at"] = _now().isoformat()
                    item["receipt"] = "verified_in_apple_mail_sent"
                    _save(state_path, state)
                    return 0
                time.sleep(1)
            raise RuntimeError("send requested but message not yet visible in Sent")
        except Exception as exc:
            safe_to_retry = isinstance(exc, SMTPDeliveryError) and not exc.uncertain
            item["state"] = "retryable_failed" if safe_to_retry else "delivery_unknown"
            item["last_error"] = "%s: %s" % (type(exc).__name__, str(exc)[:300])
            item["last_failed_at"] = _now().isoformat()
            item["requires_review"] = not safe_to_retry
            _save(state_path, state)
            return 1
