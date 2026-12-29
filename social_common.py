"""Shared utilities for social media monitoring (Weibo / Xueqiu).

Pure Python stdlib, compatible with Python 3.9.6+.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

from delivery_outbox import atomic_write_json, atomic_write_text


class ConfigLoadError(RuntimeError):
    """Raised when an existing config file cannot be read or parsed."""


def parse_iso_datetime(value: Any) -> dt.datetime | None:
    """Parse an ISO-8601 datetime safely on Python 3.9+ with consistent tzinfo."""
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # Python 3.9 fromisoformat rejects non-3/6-digit fractional seconds.
    match = re.match(
        r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})\.(\d+)([+-]\d{2}:\d{2})?$",
        text,
    )
    if match:
        head, frac, tz = match.groups()
        frac_norm = (frac + "000000")[:6]
        text = f"{head}.{frac_norm}{tz or ''}"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.datetime.now().astimezone().tzinfo)
    return parsed.astimezone()


def make_feishu_message_uuid(platform: str, account_id: str, post_id: str) -> str:
    """Deterministic idempotency key (<= 50 chars) for Feishu /im/v1/messages."""
    raw = f"{platform}:{account_id}:{post_id}".encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()[:40]
    return f"wb-{digest}"


def sanitize_cookie_value(raw: str | None) -> str:
    """Validate a cookie value; reject control chars, newlines, or non-latin1."""
    if not raw:
        return ""
    value = str(raw)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return ""
    try:
        value.encode("latin-1")
    except UnicodeEncodeError:
        return ""
    return value


def sanitize_cookie_header(raw: str | None) -> str:
    """Ensure a Cookie header string is safe for HTTP headers and shell .env."""
    if not raw:
        return ""
    cleaned = str(raw).strip()
    if not cleaned:
        return ""
    if any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        return ""
    try:
        cleaned.encode("latin-1")
    except UnicodeEncodeError:
        return ""
    return cleaned


def _shell_single_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def update_env_value(env_path: Path, key: str, value: str) -> None:
    """Atomically and safely update KEY=... in a shell .env file under flock."""
    if not re.match(r"^[A-Z0-9_]+$", key):
        raise ValueError(f"Invalid env key: {key}")
    if any(ch in value for ch in ("\r", "\n", "\x00")):
        raise ValueError(f"Refusing to write control characters into .env for {key}")
    env_path = Path(env_path)
    env_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = env_path.parent / ".env.lock"
    with lock_path.open("a+", encoding="utf-8") as lock:
        try:
            os.chmod(lock_path, 0o600)
        except OSError:
            pass
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
        prefix_plain = f"{key}="
        prefix_export = f"export {key}="
        kept = [
            line
            for line in lines
            if not line.startswith(prefix_plain) and not line.startswith(prefix_export)
        ]
        kept.append(f"{key}={_shell_single_quote(value)}")
        atomic_write_text(env_path, "\n".join(kept) + "\n", mode=0o600)


def load_json_object_strict(path: Path) -> dict[str, Any]:
    """Load JSON dict; return {} only if missing, raise ConfigLoadError if corrupt."""
    path = Path(path)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigLoadError(f"配置文件无法读取或 JSON 损坏：{path}（{exc}）") from exc
    if not isinstance(data, dict):
        raise ConfigLoadError(f"配置文件顶层必须为 JSON 对象：{path}")
    return data


def validate_feishu_delivery_config(config: dict[str, Any]) -> str | None:
    """Return an error string if auto-send is enabled with invalid configuration."""
    if not config.get("auto_send_enabled"):
        return None
    if parse_iso_datetime(config.get("auto_send_after")) is None:
        return "飞书自动发送已开启，但 auto_send_after 缺失或格式无效；已暂停推进抓取检查点以避免漏推。"
    return None


def archive_location(root: Path, platform: str, uid: str) -> tuple[Path, str]:
    """Reuse a legacy archive by identity, independent of its display name."""
    if not re.fullmatch(r"[A-Za-z0-9.-]+", uid) or uid in {".", ".."}:
        raise ValueError("无效账号 ID")
    suffix = "_雪球历史动态.jsonl" if platform == "xueqiu" else "_微博历史博文.jsonl"
    matches = []
    for folder in root.glob("*_" + uid):
        if not folder.is_dir():
            continue
        if folder.name.startswith("xueqiu_") != (platform == "xueqiu") and not any(folder.glob("*" + suffix)):
            continue
        checkpoints = list(folder.glob("*" + suffix))
        if not checkpoints and any(folder.glob("*历史*.jsonl")):
            continue
        if len(checkpoints) > 1:
            raise ValueError("同一账号有多个历史文件，请核对后再运行")
        if checkpoints or any((folder / name).exists() for name in (
            "delivery_outbox.json", "auto_feishu_sent.json", "pending_feishu_posts.json", "timeline_scan.json"
        )):
            stem = checkpoints[0].name[:-len(suffix)] if checkpoints else uid
            matches.append((folder, stem))
    if len(matches) > 1:
        raise ValueError("同一平台与 ID 存在多套归档，已暂停该账号，请核对历史与发送账本")
    return matches[0] if matches else (root / (platform + "_" + uid), uid)


class TimelineScan:
    """Bounded catch-up. Keep the original boundary even across partial checkpoints."""

    def __init__(self, folder: Path, previous, normal_pages: int):
        self.path = folder / "timeline_scan.json"
        self.normal_pages = normal_pages
        self.page = 1
        self.requests = 0
        self.complete = False
        self.connected = False
        self.partial_reason = ""
        self.resume_check = False
        self.head = []
        self.state = {}
        if self.path.exists():
            self.state = json.loads(self.path.read_text(encoding="utf-8"))
            if self.state.get("version") != 1 or not self.state.get("boundary"):
                raise ValueError("补抓进度损坏，请核对历史边界")
        elif previous:
            recent = [post for post in previous if not getattr(post, "is_pinned", False)]
            if recent:
                self.state = dict(version=1, boundary=[p.post_id for p in recent[:10]],
                                  cutoff=recent[0].created_at_iso, page=1, head=[], tail=[])
                atomic_write_json(self.path, self.state)
        self.limit = max(normal_pages, 8) if self.state else normal_pages
        self.cursor = self.state.get("page", 1)
        self.old_head = self.state.get("head", [])
        self.initial_tail = self.state.get("tail", [])
        self.gap_end = None
        self.rewind = False

    def include(self, post):
        if not self.gap_end and post.created_at_iso:
            self.gap_end = post.created_at_iso
        # Additional pages must not turn unrelated historical posts into notifications.
        if self.page <= self.normal_pages:
            return True
        cutoff = parse_iso_datetime(self.state.get("cutoff"))
        published = parse_iso_datetime(post.created_at_iso)
        if cutoff is None or published is None:
            self.partial_reason = "补抓时间无法核验"
            return False
        return published >= cutoff

    def advance(self, ids):
        """Call only after all rows on this page are durable."""
        self.requests += 1
        if not self.state:
            self.complete = not ids or self.page >= self.normal_pages
            self.page += 1
            return not self.complete
        self.state["checked_pages"] = self.state.get("checked_pages", 0) + 1
        self.state["gap_end"] = self.gap_end or dt.datetime.now().astimezone().isoformat(timespec="seconds")
        if self.resume_check and self.initial_tail != ids:
            # The timeline shifted. Rewind rather than skipping an unverified range.
            self.rewind = True
            self.cursor = 1
            self.resume_check = False
            self.page = 2
            self.state.update(page=1, tail=self.head, head=self.head)
            atomic_write_json(self.path, self.state)
            return self.requests < self.limit
        if self.partial_reason:
            return False
        if self.connected:
            self.complete = not ids or self.page >= self.normal_pages
            self.page += 1
            return not self.complete
        if not ids or self.partial_reason:
            self.partial_reason = self.partial_reason or "未找到原历史边界，可能存在缺口"
            return False
        if self.page == 1:
            self.head = ids
        self.resume_check = False
        hits = set(ids).intersection(self.state["boundary"])
        if hits and (len(hits) >= 2 or len(ids) == 1 or len(self.state["boundary"]) == 1
                     or self.state["boundary"][0] in hits):
            # Keep the ordinary overlap scan for late or reordered posts.
            self.connected = True
            self.complete = self.page >= self.normal_pages
            self.page += 1
            return not self.complete
        if self.cursor > 2 and self.page < self.cursor and self.old_head == ids and not self.rewind:
            # New items can move both ends of the previous scan by whole pages.
            self.page += self.cursor - 1
            self.resume_check = True
        else:
            if self.page >= self.cursor or (self.requests == self.limit and not self.rewind):
                # Keep the newest contiguous segment when incoming pages exceed the budget.
                # The old boundary stays fixed until actually observed again.
                self.state.update(page=self.page, tail=ids, head=self.head)
                atomic_write_json(self.path, self.state)
            self.page += 1
        return self.requests < self.limit

    def finish(self, status):
        if self.complete:
            self.path.unlink(missing_ok=True)
        elif self.state:
            reason = self.partial_reason or ("翻页重排，已回退核对" if self.rewind else
                                             "本轮页数已用尽，历史边界尚未接上")
            if self.requests < self.limit and status.get("error"):
                reason = status["error"]
            overflow = self.requests >= self.limit and self.cursor >= self.limit and self.state["page"] <= self.cursor
            if overflow and not self.rewind and not self.partial_reason:
                reason = "新增或重排超过本轮页数预算，尚未接回旧进度"
            stalled = overflow or self.initial_tail == self.state["tail"] or self.rewind
            self.state.update(stalled_rounds=self.state.get("stalled_rounds", 0) + 1 if stalled else 0,
                              reason=reason, gap_end=self.gap_end or self.state.get("gap_end") or
                              dt.datetime.now().astimezone().isoformat(timespec="seconds"))
            atomic_write_json(self.path, self.state)
            status.update(gap_start=self.state.get("cutoff"), gap_end=self.state["gap_end"],
                          checked_pages=self.state.get("checked_pages", 0),
                          stalled_rounds=self.state["stalled_rounds"], gap_reason=reason)
            status.update(fetch_ok=False, ok=False, partial=self.requests > 0, backfill_pending=True,
                          backfill_page=self.state["page"], error=status.get("error") or reason)


def run_platforms(commands, timeout, parent_pid=None, lock_dir=None):
    """One process group per platform includes credential refresh and all descendants."""
    running, codes = {}, {}
    def stop(proc):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()

    def terminate(signum, frame):
        raise SystemExit(128 + signum)

    old = signal.signal(signal.SIGTERM, terminate)
    try:
        for name, cmd in commands.items():
            try:
                if lock_dir is None:
                    proc = subprocess.Popen(cmd, start_new_session=True)
                else:
                    with (Path(lock_dir) / (".worker-" + name + ".lock")).open("a") as worker:
                        fcntl.flock(worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        proc = subprocess.Popen(cmd, start_new_session=True, pass_fds=(worker.fileno(),))
                running[name] = (proc, time.monotonic() + timeout)
            except OSError:
                codes[name] = 127
        while running:
            if parent_pid and os.getppid() != parent_pid:
                raise SystemExit(143)
            for name, (proc, deadline) in list(running.items()):
                if proc.poll() is not None:
                    codes[name] = proc.returncode
                elif time.monotonic() >= deadline:
                    stop(proc)
                    codes[name] = 124
                else:
                    continue
                del running[name]
            if running:
                time.sleep(0.1)
    finally:
        for proc, _ in running.values():
            stop(proc)
        signal.signal(signal.SIGTERM, old)
    return codes


def merge_monitor_status(output, run_id, results):
    accounts = []
    valid = True
    try:
        previous = json.loads(Path(output).read_text(encoding="utf-8"))
        platforms = previous.get("platforms", {})
    except (OSError, ValueError, AttributeError):
        platforms = {}
    for platform, path, code in results:
        info = platforms.setdefault(platform, {})
        info.update(exit_code=int(code), timed_out=int(code) == 124, ok=False)
        try:
            if info["timed_out"]:
                raise ValueError("平台运行超时，本轮未完成，下一轮从持久化记录恢复")
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            if not run_id or not isinstance(data, dict) or data.get("run_id") != run_id:
                raise ValueError("本轮未生成有效状态，历史结果已隔离")
            rows = data.get("accounts")
            if not isinstance(rows, list) or not all(isinstance(row, dict) and "ok" in row for row in rows):
                raise ValueError("账号状态格式错误")
            if int(code) and all(row["ok"] for row in rows):
                raise ValueError("平台进程异常退出")
            info["ok"] = bool(rows) and not int(code) and all(row["ok"] for row in rows)
            if info["ok"]:
                info["last_success_at"] = data.get("finished_at") or dt.datetime.now().astimezone().isoformat(timespec="seconds")
            accounts.extend(dict(row, platform=platform, run_id=run_id) for row in rows)
        except (OSError, ValueError) as exc:
            valid = False
            accounts.append(dict(platform=platform, uid="-", screen_name=platform, run_id=run_id,
                                 ok=False, fetch_ok=False, delivery_ok=None, error=str(exc)))
    atomic_write_json(output, dict(run_id=run_id, accounts=accounts, platforms=platforms,
                                  finished_at=dt.datetime.now().astimezone().isoformat(timespec="seconds")))
    return valid
