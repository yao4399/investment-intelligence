#!/usr/bin/env python3
from __future__ import annotations

import argparse
import http.cookiejar
import http.client
import datetime as dt
import hashlib
import html
import json
import os
import random
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from delivery_outbox import (
    DeliveryOutbox,
    DeliveryRunResult,
    OutboxCorruptionError,
    atomic_write_json,
    atomic_write_text,
)
from social_common import (
    TimelineScan,
    archive_location,
    ConfigLoadError,
    load_json_object_strict,
    make_feishu_message_uuid,
    parse_iso_datetime as common_parse_iso_datetime,
    sanitize_cookie_value,
    validate_feishu_delivery_config,
)


DEFAULT_ACCOUNTS_CONFIG = "xueqiu_accounts.json"
DEFAULT_OUTPUT_DIR = "accounts"
DEFAULT_STATUS_FILE = "xueqiu_monitor_status.json"
DEFAULT_DEEPSEEK_CONFIG = "deepseek_config.json"
DEFAULT_FEISHU_CONFIG = "feishu_config.json"
DEFAULT_COOKIE_ENV = "XUEQIU_COOKIE"
XUEQIU_BASE = "https://xueqiu.com"

try:
    from weibo_archive import (
        call_deepseek_json,
        call_deepseek_text,
        deepseek_append_ledger_path,
        deepseek_append_only_messages,
        deepseek_cache_base_messages,
        deepseek_configured,
        load_json_object,
        send_feishu_notification,
        stable_json_dumps,
        stable_json_hash,
        write_json,
    )
except Exception:
    call_deepseek_json = None
    call_deepseek_text = None
    send_feishu_notification = None
    deepseek_configured = lambda config: False

    def load_json_object(path: Path) -> dict[str, Any]:
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def write_json(path: Path, payload: dict[str, Any]) -> None:
        atomic_write_json(path, payload)

    def stable_json_hash(value: Any, length: int = 20) -> str:
        data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(data.encode("utf-8")).hexdigest()[:length]

    def stable_json_dumps(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class XueqiuCrawlerError(RuntimeError):
    pass


@dataclass
class XueqiuAccount:
    user_id: str
    screen_name: str
    enabled: bool = True
    cookie: str | None = None
    cookie_env: str | None = DEFAULT_COOKIE_ENV


@dataclass
class XueqiuPost:
    platform: str
    post_id: str
    user_id: str
    screen_name: str
    created_at: str
    created_at_iso: str | None
    text: str
    url: str
    source: str
    reposts_count: int
    comments_count: int
    attitudes_count: int
    symbols: list[str]
    is_repost: bool
    raw_title: str


def safe_filename(value: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\s]+', "_", value.strip())
    cleaned = cleaned.strip("._")
    return cleaned or "xueqiu_account"


def account_paths(account: XueqiuAccount, output_dir: Path) -> tuple[Path, Path, Path, Path, Path]:
    account_dir, stem = archive_location(output_dir, "xueqiu", account.user_id)
    checkpoint = account_dir / f"{stem}_雪球历史动态.jsonl"
    markdown = account_dir / f"{stem}_雪球历史动态汇总.md"
    delta = account_dir / "latest_new_posts.json"
    status = account_dir / "status.json"
    return account_dir, checkpoint, markdown, delta, status


def latest_post_summary_path(markdown: Path) -> Path:
    return markdown.parent / "latest_post_summary.json"


def deepseek_recent_cache_path(markdown: Path) -> Path:
    return markdown.parent / "deepseek_xueqiu_recent_analysis.json"


def deepseek_latest_cache_path(markdown: Path, post_id: str | None = None) -> Path:
    if post_id:
        safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(post_id)).strip("_") or "unknown"
        return markdown.parent / "deepseek_cache" / f"xueqiu_latest_{safe_id}.json"
    return markdown.parent / "deepseek_xueqiu_latest_analysis.json"


def deepseek_stable_profile_path(markdown: Path) -> Path:
    return markdown.parent / "deepseek_stable_profile.json"


def auto_feishu_sent_path(markdown: Path) -> Path:
    return markdown.parent / "auto_feishu_sent.json"


def delivery_outbox_path(markdown: Path) -> Path:
    return markdown.parent / "delivery_outbox.json"


def pending_feishu_posts_path(markdown: Path) -> Path:
    return markdown.parent / "pending_feishu_posts.json"


def load_post_queue(path: Path) -> list[XueqiuPost]:
    data = load_json_object(path)
    rows = data.get("pending_posts") if isinstance(data.get("pending_posts"), list) else []
    posts: list[XueqiuPost] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            row.setdefault("platform", "xueqiu")
            row.setdefault("symbols", [])
            row.setdefault("is_repost", False)
            row.setdefault("raw_title", "")
            posts.append(XueqiuPost(**row))
        except (TypeError, ValueError):
            continue
    return sort_posts(posts)


def write_post_queue(path: Path, account: XueqiuAccount, posts: list[XueqiuPost]) -> None:
    unique = {post.post_id: post for post in posts if post.post_id}
    write_json(
        path,
        {
            "platform": "xueqiu",
            "uid": account.user_id,
            "screen_name": account.screen_name,
            "updated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "pending_posts": [asdict(post) for post in sort_posts(unique.values())],
        },
    )


def read_chrome_xueqiu_cookie() -> str | None:
    """Public builds use explicit local configuration only."""
    return None


def sanitize_cookie_header(cookie: str | None) -> str | None:
    if not cookie:
        return None
    parts: list[str] = []
    for raw_part in cookie.split(";"):
        part = raw_part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        value = value.strip()
        if not name:
            continue
        try:
            f"{name}={value}".encode("latin-1")
        except UnicodeEncodeError:
            continue
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            continue
        parts.append(f"{name}={value}")
    cleaned = "; ".join(parts)
    return cleaned or None


def load_accounts(path: Path) -> list[XueqiuAccount]:
    if not path.exists():
        atomic_write_text(path, "[]\n")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise XueqiuCrawlerError(f"{path} must contain a JSON array.")
    accounts: list[XueqiuAccount] = []
    for row in data:
        if not isinstance(row, dict):
            continue
        user_id = str(row.get("user_id") or row.get("uid") or "").strip()
        screen_name = str(row.get("screen_name") or row.get("name") or user_id).strip()
        if not user_id:
            continue
        accounts.append(
            XueqiuAccount(
                user_id=user_id,
                screen_name=screen_name,
                enabled=bool(row.get("enabled", True)),
                cookie=str(row.get("cookie") or "").strip() or None,
                cookie_env=str(row.get("cookie_env") or DEFAULT_COOKIE_ENV).strip() or DEFAULT_COOKIE_ENV,
            )
        )
    return accounts


def request_headers(cookie: str | None) -> dict[str, str]:
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Referer": "https://xueqiu.com/",
        "Origin": "https://xueqiu.com",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
        "X-Requested-With": "XMLHttpRequest",
    }
    cleaned_cookie = sanitize_cookie_header(cookie)
    if cleaned_cookie:
        headers["Cookie"] = cleaned_cookie
    return headers


def is_auth_or_waf_error(message: str) -> bool:
    lower = message.lower()
    return any(
        marker in lower
        for marker in (
            "400016",
            "aliyun_waf",
            "_waf_",
            "renderdata",
            "重新登录",
            "非 json",
            "forbidden",
            "unauthorized",
            "http 401",
            "http 403",
        )
    )


def warm_up_xueqiu_session(account: XueqiuAccount, cookie: str | None, timeout: float) -> None:
    if not cookie:
        return
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    for url in (XUEQIU_BASE + "/", f"{XUEQIU_BASE}/u/{account.user_id}"):
        headers = request_headers(cookie)
        headers["Accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        headers.pop("X-Requested-With", None)
        request = urllib.request.Request(url, headers=headers)
        try:
            with opener.open(request, timeout=timeout) as response:
                response.read(2048)
        except Exception:
            continue


def fetch_json(url: str, cookie: str | None, timeout: float) -> dict[str, Any]:
    """Fetch one API endpoint, retrying only failures that are normally transient."""
    last_error: XueqiuCrawlerError | None = None
    for attempt in range(3):
        request = urllib.request.Request(url, headers=request_headers(cookie))
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            error = XueqiuCrawlerError(f"雪球返回 HTTP {exc.code}: {body[:300]}")
            # Login / WAF failures must reach the Chrome-cookie fallback promptly.
            if exc.code not in (408, 429) and not 500 <= exc.code < 600:
                raise error from exc
            last_error = error
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError, http.client.HTTPException) as exc:
            last_error = XueqiuCrawlerError(f"无法访问雪球: {getattr(exc, 'reason', exc)}")
        else:
            try:
                data = json.loads(payload)
            except json.JSONDecodeError as exc:
                # A HTML WAF page is not transient; allow the caller to switch cookies/endpoints.
                raise XueqiuCrawlerError(f"雪球返回非 JSON 数据: {payload[:300]}") from exc
            if isinstance(data, dict) and data.get("error_code"):
                raise XueqiuCrawlerError(
                    f"雪球接口错误 {data.get('error_code')}: {data.get('error_description') or data}"
                )
            return data

        if attempt < 2:
            wait_seconds = 1.0 + attempt * 1.5 + random.uniform(0.0, 0.6)
            print(
                f"xueqiu transient request failure; retrying in {wait_seconds:.1f}s "
                f"({attempt + 1}/2): {last_error}",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(wait_seconds)
    raise last_error or XueqiuCrawlerError("无法访问雪球")


def strip_html(value: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", value, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip()


def parse_created_at(value: Any) -> tuple[str, str | None]:
    if isinstance(value, (int, float)):
        seconds = float(value) / 1000 if value > 10_000_000_000 else float(value)
        parsed = dt.datetime.fromtimestamp(seconds, tz=dt.timezone.utc).astimezone()
        return (parsed.isoformat(timespec="seconds"), parsed.isoformat(timespec="seconds"))
    text = str(value or "").strip()
    return (text, None)


def extract_symbols(row: dict[str, Any], text: str) -> list[str]:
    symbols: set[str] = set()
    for item in row.get("symbols") or []:
        if isinstance(item, dict):
            symbol = str(item.get("symbol") or item.get("code") or "").strip()
            if symbol:
                symbols.add(symbol)
    for match in re.findall(r"\$([^$]+)\$", text):
        symbols.add(match.strip())
    return sorted(symbols)


def row_to_post(row: dict[str, Any], account: XueqiuAccount) -> XueqiuPost:
    post_id = str(row.get("id") or row.get("status_id") or row.get("target") or "")
    title = strip_html(str(row.get("title") or ""))
    text = strip_html(str(row.get("text") or row.get("description") or ""))
    if title and title not in text:
        text = f"{title}\n{text}".strip()
    created_at, created_iso = parse_created_at(row.get("created_at") or row.get("timeBefore"))
    url = str(row.get("target") or "")
    if url.startswith("/"):
        url = XUEQIU_BASE + url
    if not url and post_id:
        url = f"{XUEQIU_BASE}/{account.user_id}/{post_id}"
    return XueqiuPost(
        platform="xueqiu",
        post_id=post_id,
        user_id=account.user_id,
        screen_name=account.screen_name,
        created_at=created_at,
        created_at_iso=created_iso,
        text=text,
        url=url,
        source=str(row.get("source") or "雪球"),
        reposts_count=int(row.get("retweet_count") or row.get("reply_count") or 0),
        comments_count=int(row.get("reply_count") or row.get("comment_count") or 0),
        attitudes_count=int(row.get("like_count") or row.get("fav_count") or 0),
        symbols=extract_symbols(row, text),
        is_repost=bool(row.get("retweeted_status") or row.get("quote_cards")),
        raw_title=title,
    )


def candidate_urls(user_id: str, page: int, count: int) -> list[str]:
    query = urllib.parse.urlencode({"user_id": user_id, "page": page, "count": count})
    return [
        f"{XUEQIU_BASE}/statuses/user_timeline.json?{query}",
        f"{XUEQIU_BASE}/v4/statuses/user_timeline.json?{query}",
        f"{XUEQIU_BASE}/statuses/original/timeline.json?{query}",
        f"{XUEQIU_BASE}/v4/statuses/public_timeline_by_category.json?{query}",
    ]


def extract_rows(data: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(data, dict):
        raise XueqiuCrawlerError("雪球响应不是对象")
    for container in (data, data.get("data")):
        if not isinstance(container, dict):
            continue
        for key in ("list", "statuses"):
            rows = container.get(key)
            if not isinstance(rows, list):
                continue
            decoded = []
            for row in rows:
                if not isinstance(row, dict):
                    raise XueqiuCrawlerError("雪球列表包含无法识别的动态")
                nested = row.get("data")
                if isinstance(nested, str):
                    try:
                        nested = json.loads(nested)
                    except ValueError:
                        nested = None
                if isinstance(nested, dict) and (nested.get("id") or nested.get("status_id")):
                    row = nested
                decoded.append(row)
            return decoded
    raise XueqiuCrawlerError("雪球响应缺少动态列表，接口结构可能已变化")


def fetch_page(account: XueqiuAccount, page: int, count: int, cookie: str | None, timeout: float) -> list[XueqiuPost]:
    failures: list[str] = []
    for url in candidate_urls(account.user_id, page, count):
        try:
            data = fetch_json(url, cookie, timeout)
            rows = extract_rows(data)
            posts = []
            for row in rows:
                try:
                    post = row_to_post(row, account)
                except (ValueError, TypeError, OverflowError) as exc:
                    raise XueqiuCrawlerError("雪球动态字段解析异常") from exc
                if not post.post_id:
                    raise XueqiuCrawlerError("雪球动态缺少 ID，无法核实完整性")
                posts.append(post)
            print(f"xueqiu page={page} rows={len(rows)} posts={len(posts)} url={urllib.parse.urlparse(url).path}", file=sys.stderr, flush=True)
            return posts
        except XueqiuCrawlerError as exc:
            failures.append(str(exc))
            # Authentication failures and WAF pages apply to the session rather
            # than one endpoint. Trying every legacy endpoint only multiplies
            # rejected requests and can extend Xueqiu's temporary block.
            if is_auth_or_waf_error(str(exc)):
                raise XueqiuCrawlerError(f"雪球登录态失效或触发风控: {exc}") from exc
    raise XueqiuCrawlerError("雪球所有抓取策略失败: " + " || ".join(failures))


def load_checkpoint(path: Path) -> dict[str, XueqiuPost]:
    posts: dict[str, XueqiuPost] = {}
    if not path.exists():
        return posts
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        row.setdefault("platform", "xueqiu")
        row.setdefault("symbols", [])
        row.setdefault("is_repost", False)
        row.setdefault("raw_title", "")
        posts[str(row["post_id"])] = XueqiuPost(**row)
    return posts


def write_checkpoint(path: Path, posts: list[XueqiuPost]) -> None:
    text = "".join(
        json.dumps(asdict(post), ensure_ascii=False) + "\n"
        for post in sorted(posts, key=lambda p: p.created_at_iso or p.created_at, reverse=True)
    )
    atomic_write_text(path, text)


def sort_posts(posts: list[XueqiuPost] | Any) -> list[XueqiuPost]:
    return sorted(list(posts), key=lambda p: p.created_at_iso or p.created_at, reverse=True)


def parse_iso_datetime(value: str | None) -> dt.datetime | None:
    if not value or str(value).strip() == "-":
        return None
    return common_parse_iso_datetime(value)


def recent_two_week_posts(posts: list[XueqiuPost]) -> list[XueqiuPost]:
    now = dt.datetime.now().astimezone()
    cutoff = now - dt.timedelta(days=14)
    recent: list[XueqiuPost] = []
    for post in posts:
        parsed = parse_iso_datetime(post.created_at_iso or post.created_at)
        if parsed and parsed >= cutoff:
            recent.append(post)
    return recent


def markdown_cell(value: str, limit: int = 180) -> str:
    text = re.sub(r"\s+", " ", value or "").strip()
    text = text.replace("|", "\\|")
    if len(text) > limit:
        return text[:limit].rstrip() + "..."
    return text or "-"


def posts_for_deepseek(
    posts: list[XueqiuPost],
    limit: int = 60,
    text_limit: int = 700,
    include_engagement: bool = True,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for post in posts[:limit]:
        row = {
            "created_at": post.created_at_iso or post.created_at,
            "url": post.url,
            "text": post.text[:text_limit],
            "symbols": post.symbols,
            "is_repost": post.is_repost,
        }
        if include_engagement:
            row.update(
                {
                    "reposts_count": post.reposts_count,
                    "comments_count": post.comments_count,
                    "attitudes_count": post.attitudes_count,
                }
            )
        rows.append(row)
    return rows


def history_context_for_deepseek(posts: list[XueqiuPost], current_post_id: str | None = None) -> dict[str, Any]:
    history = [post for post in posts if post.post_id != current_post_id]
    chosen: list[XueqiuPost] = []
    seen: set[str] = set()
    latest = history[:18]
    middle_start = max(0, len(history) // 2 - 6)
    middle = history[middle_start : middle_start + 12]
    oldest = history[-10:] if len(history) > 10 else []
    for post in latest + middle + oldest:
        if post.post_id in seen:
            continue
        seen.add(post.post_id)
        chosen.append(post)
    words = re.findall(r"[\u4e00-\u9fa5A-Za-z0-9$]{2,}", "\n".join(post.text for post in history[:80]))
    stop = {"一个", "这个", "不是", "没有", "就是", "因为", "所以", "但是", "如果", "他们", "我们", "雪球", "转发"}
    counts: dict[str, int] = {}
    for word in words:
        if word in stop:
            continue
        counts[word] = counts.get(word, 0) + 1
    keywords = [word for word, _ in sorted(counts.items(), key=lambda item: item[1], reverse=True)[:20]]
    return {
        "total_history_posts": len(history),
        "keywords": keywords,
        "representative_posts": posts_for_deepseek(chosen, limit=36, text_limit=420),
    }


def cache_stable_history_context_for_deepseek(posts: list[XueqiuPost]) -> dict[str, Any]:
    history = [post for post in posts if post.post_id]
    if not history:
        return {"context_version": "xueqiu-stable-history-v2-compact", "keywords": [], "representative_posts": []}
    oldest_first = list(reversed(history))
    stable_sample = oldest_first[:12]
    keyword_source = oldest_first[:80]
    words = re.findall(r"[\u4e00-\u9fa5A-Za-z0-9$]{2,}", "\n".join(post.text for post in keyword_source))
    stop = {"一个", "这个", "不是", "没有", "就是", "因为", "所以", "但是", "如果", "他们", "我们", "雪球", "转发"}
    counts: dict[str, int] = {}
    for word in words:
        if word in stop:
            continue
        counts[word] = counts.get(word, 0) + 1
    keywords = [word for word, _ in sorted(counts.items(), key=lambda item: item[1], reverse=True)[:32]]
    return {
        "context_version": "xueqiu-stable-history-v2-compact",
        "selection_rule": "oldest_archived_posts_only; intentionally excludes latest posts for DeepSeek prompt-cache reuse",
        "keywords": keywords,
        "representative_posts": posts_for_deepseek(
            stable_sample,
            limit=12,
            text_limit=220,
            include_engagement=False,
        ),
    }


def pinned_deepseek_stable_profile(markdown: Path | None, posts: list[XueqiuPost]) -> dict[str, Any]:
    if markdown is not None:
        stored = load_json_object(deepseek_stable_profile_path(markdown))
        profile = stored.get("profile")
        if isinstance(profile, dict) and profile.get("context_version") == "xueqiu-stable-history-v2-compact":
            return profile
    return cache_stable_history_context_for_deepseek(posts)


def write_deepseek_stable_profile(markdown: Path, posts: list[XueqiuPost], account: XueqiuAccount) -> None:
    path = deepseek_stable_profile_path(markdown)
    stored = load_json_object(path)
    existing = stored.get("profile")
    if isinstance(existing, dict) and existing.get("context_version") == "xueqiu-stable-history-v2-compact":
        return
    profile = cache_stable_history_context_for_deepseek(posts)
    serialized = stable_json_dumps(profile)
    write_json(
        path,
        {
            "platform": "xueqiu",
            "uid": account.user_id,
            "screen_name": account.screen_name,
            "updated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "profile_char_count": len(serialized),
            "estimated_token_floor": max(1, len(serialized) // 3),
            "profile": profile,
        },
    )


def local_inferred_targets(posts: list[XueqiuPost]) -> list[dict[str, str]]:
    recent = recent_two_week_posts(posts) or posts[:20]
    explicit: dict[str, str] = {}
    for post in recent:
        for symbol in post.symbols:
            explicit.setdefault(symbol, post.text)
    if explicit:
        return [
            {
                "target": symbol,
                "type": "股票/基金/行业标的",
                "stance": "中性/需结合原文复核",
                "reason": "本地规则只识别到雪球显式标的符号，未启用或未成功调用 DeepSeek，暂不推断看好看衰。",
                "evidence": markdown_cell(text, 120),
                "confidence": "低",
            }
            for symbol, text in list(explicit.items())[:8]
        ]
    return [
        {
            "target": "暂无可本地确认的标的",
            "type": "-",
            "stance": "中性/无明确判断",
            "reason": "雪球内容未出现显式 `$标的$` 或股票代码；需要 DeepSeek 结合历史语境做推测。",
            "evidence": "-",
            "confidence": "低",
        }
    ]


def analyze_xueqiu_recent_with_deepseek(
    posts: list[XueqiuPost],
    account: XueqiuAccount,
    markdown: Path,
    deepseek_config: dict[str, Any] | None,
) -> str:
    local_rows = local_inferred_targets(posts)
    fallback_lines = [
        "## 近期思想变化与核心想法",
        "",
        "### 思想变化主线",
        "",
        "DeepSeek 未启用或调用失败，暂使用本地规则生成。雪球场景下很多内容不会公开点名推荐标的，因此下表仅列显式提及或提示需要模型推测的方向。",
        "",
        "### 最近两周推测标的与态度",
        "",
        "| 推测标的/方向 | 类型 | 态度 | 理由 | 依据 | 置信度 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for row in local_rows:
        fallback_lines.append(
            f"| {markdown_cell(row['target'])} | {markdown_cell(row['type'])} | {markdown_cell(row['stance'])} | "
            f"{markdown_cell(row['reason'])} | {markdown_cell(row['evidence'])} | {markdown_cell(row['confidence'])} |"
        )
    fallback_lines.extend(["", "### 一句话归纳", "", "未获得 DeepSeek 分析结果，建议先确认 DeepSeek 配置和网络可用。", ""])
    if not deepseek_configured(deepseek_config) or call_deepseek_text is None:
        return "\n".join(fallback_lines)

    model = str((deepseek_config or {}).get("model") or "deepseek-flash")
    cache_payload = {
        "version": "xueqiu-recent-v4-low-token",
        "model": model,
        "user_id": account.user_id,
        "recent_post_ids": [post.post_id for post in posts[:16]],
        "two_week_post_ids": [post.post_id for post in recent_two_week_posts(posts)[:24]],
    }
    cache_key = f"{account.user_id}|xueqiu-recent-v4|{model}|{stable_json_hash(cache_payload)}"
    cache_path = deepseek_recent_cache_path(markdown)
    named_cache_path = markdown.parent / "deepseek_cache" / f"xueqiu_recent_{stable_json_hash(cache_key, 24)}.json"
    cache = load_json_object(cache_path)
    if cache.get("cache_key") == cache_key and isinstance(cache.get("markdown"), str):
        return str(cache["markdown"])
    failed_at = parse_iso_datetime(str(cache.get("failed_at") or ""))
    failure_retry_hours = float((deepseek_config or {}).get("failure_retry_hours") or 24)
    if failed_at and (dt.datetime.now().astimezone() - failed_at) < dt.timedelta(hours=failure_retry_hours):
        print(
            f"deepseek_failure_cooldown platform=xueqiu uid={account.user_id}",
            file=sys.stderr,
            flush=True,
        )
        return "\n".join(fallback_lines)
    generated_at = parse_iso_datetime(str(cache.get("generated_at") or ""))
    max_age_hours = float((deepseek_config or {}).get("recent_summary_max_age_hours") or 168)
    if generated_at and (dt.datetime.now().astimezone() - generated_at) < dt.timedelta(hours=max_age_hours):
        markdown = cache.get("markdown")
        if isinstance(markdown, str) and "最近两周推测标的" in markdown:
            print(
                f"deepseek_recent_summary_reuse platform=xueqiu uid={account.user_id} age_hours={(dt.datetime.now().astimezone() - generated_at).total_seconds() / 3600:.2f}",
                file=sys.stderr,
                flush=True,
            )
            return markdown
    named_cache = load_json_object(named_cache_path)
    if named_cache.get("cache_key") == cache_key and isinstance(named_cache.get("markdown"), str):
        write_json(cache_path, named_cache)
        return str(named_cache["markdown"])

    history_context = pinned_deepseek_stable_profile(markdown, posts)
    task_contract = (
        "任务类型：雪球近期思想汇总。雪球用户可能不公开点名推荐，可以根据动态、历史语境、行业词和隐含线索推测，"
        "但推测标的名前必须加“推测：”，不得写成作者明示荐股。直接输出 Markdown，不要代码块。必须包含"
        "“## 近期思想变化与核心想法”、“### 思想变化主线”、“### 最近两周推测标的与态度”和“### 一句话归纳”。"
        "表格列固定为：推测标的/方向、类型、态度、理由、依据、置信度。以追加事件中最后一个 analysis_reference 日期"
        "为最近两周截止日。理由要说明线索类型，依据引用短句或关键词，整体控制在2500字以内。"
    )
    messages = deepseek_cache_base_messages(task_contract) + [
        {
            "role": "user",
            "content": (
                f"账号：{account.screen_name}（雪球 user_id={account.user_id}）\n"
                "以下是已锁定且不会重写的长期历史动态画像 JSON：\n"
                f"{stable_json_dumps(history_context)}"
            ),
        },
    ]
    selected: dict[str, XueqiuPost] = {}
    for item in list(posts[:8]) + list(recent_two_week_posts(posts)[:12]):
        if item.post_id:
            selected[item.post_id] = item
    ordered = sorted(selected.values(), key=lambda item: (item.created_at_iso or item.created_at, item.post_id))
    ledger_rows = [
        {
            "event_key": f"post:{item.post_id}",
            "kind": "xueqiu_post",
            "post_id": item.post_id,
            "created_at": item.created_at_iso or item.created_at,
            "text": item.text[:240],
            "symbols": item.symbols,
            "is_repost": item.is_repost,
        }
        for item in ordered
    ]
    messages.append({"role": "user", "content": "近期事件：" + stable_json_dumps(ledger_rows)})
    markdown_text = call_deepseek_text(
        deepseek_config,
        messages,
        max_tokens=1200,
        temperature=0.2,
        timeout=120,
        purpose="xueqiu_recent_summary",
        thinking=False,
    )
    if not isinstance(markdown_text, str) or "最近两周推测标的" not in markdown_text:
        write_json(
            cache_path,
            {
                "cache_key": cache_key,
                "failed_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                "provider": "local",
            },
        )
        return "\n".join(fallback_lines)
    markdown_text = markdown_text.strip() + "\n"
    payload = {
        "cache_key": cache_key,
        "provider": "deepseek",
        "model": model,
        "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "markdown": markdown_text,
    }
    write_json(cache_path, payload)
    write_json(named_cache_path, payload)
    return markdown_text


def analyze_latest_post_with_deepseek(
    account: XueqiuAccount,
    post: XueqiuPost,
    posts: list[XueqiuPost],
    markdown: Path,
    deepseek_config: dict[str, Any] | None,
) -> dict[str, Any]:
    local = {
        "summary": "DeepSeek 未启用或调用失败，暂未对这条雪球动态做推测。",
        "targets": local_inferred_targets([post]),
        "provider": "local",
        "push_relevant": True,
        "relevance_category": "待模型判断",
        "relevance_reason": "模型不可用时不冒险过滤，默认保留推送。",
    }
    if not deepseek_configured(deepseek_config) or call_deepseek_json is None:
        return local
    model = str((deepseek_config or {}).get("model") or "deepseek-flash")
    cache_path = deepseek_latest_cache_path(markdown, post.post_id)
    history_context = pinned_deepseek_stable_profile(markdown, posts)
    cache_payload = {
        "version": "xueqiu-latest-v6-low-token",
        "model": model,
        "user_id": account.user_id,
        "post": posts_for_deepseek([post], limit=1, text_limit=420, include_engagement=False)[0],
        "history_context": history_context,
    }
    cache_key = f"{account.user_id}|{post.post_id}|xueqiu-latest-v6-low-token|{stable_json_hash(cache_payload)}"
    cache = load_json_object(cache_path)
    if cache.get("cache_key") == cache_key and isinstance(cache.get("analysis"), dict):
        if not cache.get("is_fallback"):
            return cache["analysis"]
        expires = parse_iso_datetime(str(cache.get("fallback_expires_at") or ""))
        if expires is not None and expires > dt.datetime.now().astimezone():
            return cache["analysis"]
    task_contract = (
        "任务类型：雪球单条分析。推测当前动态可能对应的股票、行业或资产方向，并判断看好、看衰、风险提示或中性。"
        "推测标的必须以“推测：”开头，不能伪装成作者明示推荐。识别谐音、社交梗、外号、代称或隐语。产业、公司经营、"
        "商业模式、技术趋势、政策宏观、投资、资产价格、股票走势、市场情绪及疑似隐语必须推送；不确定也推送；仅明确"
        "纯个人生活且完全无关时过滤。只输出 JSON object，包含 summary、push_relevant、relevance_category、"
        "relevance_reason 和 targets；targets 每项包含 target、type、stance、reason、evidence、confidence。"
        "无法推测具体股票时可给行业或资产方向，仍无法判断时 target 写“暂无可推测标的”。若输入包含多条归档追加事件，"
        "只分析最后一条 kind 为 xueqiu_latest_analysis_request 的事件。"
    )
    messages = deepseek_cache_base_messages(task_contract) + [
        {
            "role": "user",
            "content": (
                f"账号：{account.screen_name}（{account.user_id}）\n"
                "以下是已锁定且不会重写的长期历史动态画像 JSON：\n"
                f"{stable_json_dumps(history_context)}"
            ),
        },
    ]
    current_event = {
        "event_key": f"post:{post.post_id}",
        "kind": "xueqiu_latest_analysis_request",
        "post_id": post.post_id,
        **posts_for_deepseek([post], limit=1, text_limit=420, include_engagement=False)[0],
        "instruction": "只分析本事件；理由和依据优先来自当前动态，历史仅用于识别隐语和态度变化。",
    }
    # Analyze only the current event.  Replaying an ever-growing ledger made a
    # short post cost up to ~38k input tokens on every 20-minute poll.
    messages.append({"role": "user", "content": "当前待分析事件：" + stable_json_dumps(current_event)})
    result = call_deepseek_json(
        deepseek_config,
        messages,
        max_tokens=650,
        temperature=0.15,
        timeout=120,
        purpose="xueqiu_latest",
    )
    if not isinstance(result, dict):
        now_dt = dt.datetime.now().astimezone()
        write_json(
            cache_path,
            {
                "cache_key": cache_key,
                "provider": "local",
                "is_fallback": True,
                "generated_at": now_dt.isoformat(timespec="seconds"),
                "fallback_expires_at": (now_dt + dt.timedelta(hours=1)).isoformat(timespec="seconds"),
                "analysis": local,
            },
        )
        return local
    if not isinstance(result.get("targets"), list) or not result["targets"]:
        result["targets"] = local["targets"]
    result.setdefault("summary", local["summary"])
    if not isinstance(result.get("push_relevant"), bool):
        result["push_relevant"] = True
        result.setdefault("relevance_reason", "模型未给出可靠的相关性布尔值，按保守策略保留推送。")
    result.setdefault("relevance_category", "未分类")
    result["provider"] = "deepseek"
    write_json(
        cache_path,
        {
            "cache_key": cache_key,
            "provider": "deepseek",
            "model": model,
            "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "analysis": result,
        },
    )
    return result


def write_latest_post_summary(
    account: XueqiuAccount,
    markdown: Path,
    post: XueqiuPost | None,
    posts: list[XueqiuPost],
    deepseek_config: dict[str, Any] | None,
) -> Path:
    path = latest_post_summary_path(markdown)
    if post is None:
        write_json(
            path,
            {
                "platform": "xueqiu",
                "uid": account.user_id,
                "screen_name": account.screen_name,
                "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                "latest_post": {},
                "ai_summary": {
                    "summary": "暂无可见雪球动态。",
                    "targets": local_inferred_targets([]),
                    "provider": "local",
                },
            },
        )
        return path
    existing = load_json_object(path)
    existing_post = existing.get("latest_post") if isinstance(existing.get("latest_post"), dict) else {}
    existing_ai = existing.get("ai_summary") if isinstance(existing.get("ai_summary"), dict) else {}
    if str(existing_post.get("post_id") or "") == post.post_id and existing_ai:
        return path
    write_json(
        path,
        {
            "platform": "xueqiu",
            "uid": account.user_id,
            "screen_name": account.screen_name,
            "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "latest_post": asdict(post),
            "ai_summary": analyze_latest_post_with_deepseek(account, post, posts, markdown, deepseek_config),
        },
    )
    return path


def build_feishu_notification_payload(
    account: XueqiuAccount,
    post: XueqiuPost,
    markdown: Path,
    posts: list[XueqiuPost],
    deepseek_config: dict[str, Any] | None,
) -> dict[str, Any]:
    ai_summary = analyze_latest_post_with_deepseek(account, post, posts, markdown, deepseek_config)
    targets = ai_summary.get("targets") if isinstance(ai_summary.get("targets"), list) else []
    target_lines = "\n".join(
        f"- {target.get('target', '未知标的')}｜{target.get('stance', '未知态度')}：{target.get('reason', '-')}"
        for target in targets
        if isinstance(target, dict)
    )
    post_text = re.sub(r"\s+", " ", post.text).strip()
    if len(post_text) > 1500:
        post_text = post_text[:1500].rstrip() + "..."
    content = [
        f"账号：{account.screen_name}（{account.user_id}）",
        "平台：雪球",
        f"时间：{post.created_at_iso or post.created_at}",
        f"来源：{post.source or '-'}",
        f"转评赞：{post.reposts_count}/{post.comments_count}/{post.attitudes_count}",
        "",
        "最新雪球动态：",
        post_text or "暂无正文",
        "",
        "AI 标的判断：",
        target_lines or "- 暂无可推测标的。",
        "",
        f"原文：{post.url}" if post.url else "",
    ]
    raw_json = {
        "event_type": "xueqiu_archive_latest_post_analysis",
        "schema_version": "1.0",
        "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "account": {
            "platform": "xueqiu",
            "platform_name": "雪球",
            "uid": account.user_id,
            "screen_name": account.screen_name,
            "homepage": f"https://xueqiu.com/u/{account.user_id}",
        },
        "archive": {
            "posts_count": len(posts),
            "latest_post_at": post.created_at_iso or post.created_at,
            "markdown_path": str(markdown),
            "latest_post_file": str(latest_post_summary_path(markdown)),
        },
        "latest": {
            "platform": "xueqiu",
            "uid": account.user_id,
            "screen_name": account.screen_name,
            "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "latest_post": asdict(post),
            "ai_summary": ai_summary,
        },
    }
    return {
        "title": f"雪球最新分析：{account.screen_name}",
        "content": "\n".join(line for line in content if line),
        "account_name": account.screen_name,
        "account_uid": account.user_id,
        "platform": "xueqiu",
        "platform_name": "雪球",
        "latest_post_time": post.created_at_iso or post.created_at,
        "latest_post_url": post.url,
        "latest_post_text": post_text,
        "source": post.source or "-",
        "metrics": f"{post.reposts_count}/{post.comments_count}/{post.attitudes_count}",
        "targets_text": target_lines or "- 暂无可推测标的。",
        "targets": targets,
        "push_relevant": ai_summary.get("push_relevant") is not False,
        "relevance_category": ai_summary.get("relevance_category", "未分类"),
        "relevance_reason": ai_summary.get("relevance_reason", ""),
        "raw_json": raw_json,
    }


def _delivery_outbox(account: XueqiuAccount, markdown: Path) -> DeliveryOutbox:
    outbox = DeliveryOutbox(
        delivery_outbox_path(markdown),
        platform="xueqiu",
        account_id=account.user_id,
        account_name=account.screen_name,
    )
    legacy = load_json_object(auto_feishu_sent_path(markdown))
    outbox.import_legacy(
        sent_ids={str(value) for value in legacy.get("sent_post_ids", []) if value},
        filtered_ids={str(value) for value in legacy.get("filtered_post_ids", []) if value},
        failed_posts=legacy.get("failed_posts") if isinstance(legacy.get("failed_posts"), dict) else {},
    )
    recovered = outbox.recover_interrupted_sends()
    if recovered:
        print(
            f"delivery_recovered_unknown platform=xueqiu account={account.screen_name} count={recovered}",
            file=sys.stderr,
            flush=True,
        )
    return outbox


def _delivery_is_eligible(
    post: XueqiuPost,
    config: dict[str, Any],
    *,
    allow_unparseable_fallback: bool = False,
) -> bool:
    if not config.get("auto_send_enabled"):
        return False
    auto_after = parse_iso_datetime(str(config.get("auto_send_after") or ""))
    if auto_after is None:
        return False
    posted_at = parse_iso_datetime(post.created_at_iso or post.created_at)
    if posted_at is None:
        return bool(allow_unparseable_fallback and dt.datetime.now().astimezone() >= auto_after)
    return bool(posted_at >= auto_after)


def _enqueue_xueqiu_delivery(
    outbox: DeliveryOutbox,
    post: XueqiuPost,
    config: dict[str, Any],
    *,
    allow_unparseable_fallback: bool = False,
) -> bool:
    if not _delivery_is_eligible(post, config, allow_unparseable_fallback=allow_unparseable_fallback):
        return False
    published_at = post.created_at_iso or post.created_at
    if parse_iso_datetime(published_at) is None and allow_unparseable_fallback:
        published_at = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    return outbox.enqueue(post.post_id, asdict(post), published_at)


def _sync_legacy_delivery_state(
    account: XueqiuAccount,
    markdown: Path,
    outbox: DeliveryOutbox,
) -> None:
    legacy = outbox.legacy_state()
    legacy.update(
        {
            "platform": "xueqiu",
            "uid": account.user_id,
            "screen_name": account.screen_name,
            "updated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "source_of_truth": str(delivery_outbox_path(markdown)),
        }
    )
    write_json(auto_feishu_sent_path(markdown), legacy)


def auto_send_feishu(
    account: XueqiuAccount,
    markdown: Path,
    posts: list[XueqiuPost],
    new_posts: list[XueqiuPost],
    feishu_config: dict[str, Any] | None,
    deepseek_config: dict[str, Any] | None,
    timeout: float,
    outbox: DeliveryOutbox | None = None,
) -> DeliveryRunResult:
    config = feishu_config or {}
    if not config.get("auto_send_enabled"):
        return DeliveryRunResult()
    has_official_bot = all(str(config.get(key) or "").strip() for key in ("app_id", "app_secret", "receiver_id"))
    if not has_official_bot:
        return DeliveryRunResult(error="飞书自动发送已开启，但官方应用机器人配置不完整。")
    if parse_iso_datetime(str(config.get("auto_send_after") or "")) is None:
        return DeliveryRunResult(error="飞书自动发送已开启，但 auto_send_after 无效。")

    outbox = outbox or _delivery_outbox(account, markdown)
    for post in sort_posts(new_posts):
        _enqueue_xueqiu_delivery(outbox, post, config, allow_unparseable_fallback=True)

    result = DeliveryRunResult()
    errors: list[str] = []
    for item in outbox.ready_items():
        post_id = str(item.get("post_id") or "")
        request_completed = False
        try:
            post = XueqiuPost(**item["post"])
            post_id = post.post_id
            payload = build_feishu_notification_payload(account, post, markdown, posts, deepseek_config)
            if payload.get("push_relevant") is False:
                category = str(payload.get("relevance_category") or "未分类")
                reason = str(payload.get("relevance_reason") or "")
                outbox.mark_filtered(post.post_id, category, reason)
                result.filtered_count += 1
                print(
                    f"auto_feishu_filtered platform=xueqiu account={account.screen_name} post_id={post.post_id} "
                    f"category={category} reason={reason}",
                    file=sys.stderr,
                    flush=True,
                )
                continue
            if send_feishu_notification is None:
                raise XueqiuCrawlerError("飞书官方机器人发送模块不可用。")
            message_uuid = make_feishu_message_uuid("xueqiu", account.user_id, post.post_id)
            if not outbox.mark_sending(post.post_id, idempotency_key=message_uuid):
                continue
            send_config = dict(config)
            send_config["message_uuid"] = message_uuid
            response = send_feishu_notification(
                send_config,
                str(payload.get("title") or "雪球最新分析"),
                str(payload.get("content") or ""),
                timeout,
            )
            request_completed = True
            provider_message_id = response.get("message_id") if isinstance(response, dict) else None
            outbox.mark_sent(post.post_id, provider_message_id)
        except Exception as exc:
            delivery_unknown = request_completed or bool(getattr(exc, "delivery_unknown", False))
            if post_id:
                outbox.mark_failed(post_id, exc, delivery_unknown=delivery_unknown)
            if delivery_unknown:
                result.delivery_unknown_count += 1
            else:
                result.retryable_failed_count += 1
            errors.append(f"{post_id or 'unknown'}: {exc}")
            continue
        result.sent_count += 1
        print(
            f"auto_feishu_sent platform=xueqiu account={account.screen_name} post_id={post.post_id} created_at={post.created_at_iso or post.created_at}",
            file=sys.stderr,
            flush=True,
        )
    _sync_legacy_delivery_state(account, markdown, outbox)
    result.error = "；".join(errors) if errors else None
    return result


def unresolved_feishu_posts(
    markdown: Path,
    candidates: list[XueqiuPost],
    feishu_config: dict[str, Any] | None,
) -> list[XueqiuPost]:
    if not (feishu_config or {}).get("auto_send_enabled"):
        return []
    outbox_path = delivery_outbox_path(markdown)
    if outbox_path.exists():
        outbox = DeliveryOutbox(
            outbox_path,
            platform="xueqiu",
            account_id=candidates[0].user_id if candidates else "unknown",
            account_name=candidates[0].screen_name if candidates else "unknown",
        )
        result: list[XueqiuPost] = []
        for item in outbox.snapshot()["items"].values():
            if item.get("state") in {"sent", "filtered"} or not isinstance(item.get("post"), dict):
                continue
            try:
                result.append(XueqiuPost(**item["post"]))
            except (TypeError, ValueError):
                continue
        return sort_posts(result)
    sent_data = load_json_object(auto_feishu_sent_path(markdown))
    handled_ids = {
        str(value)
        for key in ("sent_post_ids", "filtered_post_ids")
        for value in sent_data.get(key, [])
        if value
    }
    return sort_posts({post.post_id: post for post in candidates if post.post_id not in handled_ids}.values())


def render_markdown(posts: list[XueqiuPost], account: XueqiuAccount, markdown: Path, deepseek_config: dict[str, Any] | None) -> str:
    now = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    write_deepseek_stable_profile(markdown, posts, account)
    recent = [post for post in posts if post.symbols][:30]
    lines = [
        f"# {account.screen_name}雪球历史动态汇总",
        "",
        f"- 平台：雪球",
        f"- 用户：{account.screen_name}",
        f"- User ID：{account.user_id}",
        f"- 抓取时间：{now}",
        f"- 抓取数量：{len(posts)} 条可见动态",
        f"- 主页：https://xueqiu.com/u/{account.user_id}",
        "",
        analyze_xueqiu_recent_with_deepseek(posts, account, markdown, deepseek_config).strip(),
        "",
        "## 近期标的提及",
        "",
        "| 时间 | 标的 | 动态 |",
        "| --- | --- | --- |",
    ]
    if recent:
        for post in recent:
            snippet = post.text.replace("\n", " ")[:120]
            lines.append(f"| {post.created_at_iso or post.created_at} | {', '.join(post.symbols)} | [{snippet}]({post.url}) |")
    else:
        lines.append("| - | - | 最近动态暂未识别到显式股票代码或雪球 `$标的$`。 |")
    lines.extend(["", "## 历史动态（按发布时间倒序）", ""])
    for post in posts:
        flags = " [转发]" if post.is_repost else ""
        lines.extend(
            [
                f"### {post.created_at_iso or post.created_at}{flags}",
                "",
                f"- 链接：{post.url}",
                f"- 来源：{post.source or '-'}",
                f"- 转评赞：{post.reposts_count}/{post.comments_count}/{post.attitudes_count}",
                f"- 标的：{', '.join(post.symbols) if post.symbols else '-'}",
                "",
                post.text or "_无正文_",
                "",
            ]
        )
    return "\n".join(lines)


def write_delta(path: Path, account: XueqiuAccount, posts: list[XueqiuPost]) -> Path:
    payload = {
        "platform": "xueqiu",
        "uid": account.user_id,
        "screen_name": account.screen_name,
        "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "new_posts": [asdict(post) for post in posts],
    }
    write_json(path, payload)
    return path


def _apply_delivery_status(
    status: dict[str, Any],
    *,
    fetch_ok: bool,
    outbox: DeliveryOutbox,
    config: dict[str, Any],
    result: DeliveryRunResult,
) -> None:
    enabled = bool(config.get("auto_send_enabled"))
    health = outbox.health(delivery_enabled=enabled)
    if enabled and result.error:
        health["delivery_ok"] = False
    status.update(health)
    status.update(
        {
            "fetch_ok": fetch_ok,
            "auto_feishu_sent": result.sent_count,
            "filtered_count": result.filtered_count,
            "retryable_failed_count": result.retryable_failed_count,
        }
    )
    status["pending_feishu_posts"] = health["pending_count"]
    status["ok"] = fetch_ok and health.get("delivery_ok") is not False
    if result.error:
        status["auto_feishu_error"] = result.error


def run_one_account(
    account: XueqiuAccount,
    output_dir: Path,
    cookie: str | None,
    deepseek_config: dict[str, Any] | None,
    feishu_config: dict[str, Any] | None,
    *,
    max_pages: int,
    count: int,
    timeout: float,
    delay: float,
    chrome_cookie_fallback: bool,
) -> dict[str, Any]:
    started = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    delivery_config = feishu_config or {}
    account_dir, checkpoint, markdown, delta_path, status_path = account_paths(account, output_dir)
    account_dir.mkdir(parents=True, exist_ok=True)
    previous = load_checkpoint(checkpoint)
    outbox = _delivery_outbox(account, markdown)
    for post_id, item in outbox.snapshot()["items"].items():
        post = previous.get(post_id)
        if item.get("state") not in {"sent", "filtered"} and not item.get("post") and post is not None:
            outbox.enqueue(post_id, asdict(post), post.created_at_iso or post.created_at)
    active_cookie = cookie
    if chrome_cookie_fallback:
        chrome_cookie = read_chrome_xueqiu_cookie()
        if chrome_cookie:
            active_cookie = chrome_cookie
            print(
                f"refreshed xueqiu cookie from browser len={len(chrome_cookie)}",
                file=sys.stderr,
                flush=True,
            )
        elif not active_cookie:
            print("xueqiu browser cookie not found; using unauthenticated request", file=sys.stderr, flush=True)
    posts_by_id = dict(previous)
    error: str | None = None
    warning: str | None = None
    scan = TimelineScan(account_dir, sort_posts(previous.values()), max_pages)
    pending_path = pending_feishu_posts_path(markdown)
    queued = load_post_queue(pending_path)

    def persist_candidates(candidates):
        if not candidates:
            return
        config_err = validate_feishu_delivery_config(delivery_config)
        if config_err:
            raise XueqiuCrawlerError(config_err)
        for post in candidates:
            _enqueue_xueqiu_delivery(outbox, post, delivery_config, allow_unparseable_fallback=True)

    persist_candidates(queued)
    fetched_current_posts = False
    for attempt in range(2):
        try:
            warm_up_xueqiu_session(account, active_cookie, timeout)
            while True:
                page_posts = fetch_page(account, scan.page, count, active_cookie, timeout)
                if not page_posts and scan.page == 1 and previous:
                    raise XueqiuCrawlerError("有历史记录的雪球账号首页为空，待核实登录态或数据源")
                if page_posts:
                    fetched_current_posts = True
                    accepted = [post for post in page_posts if post.post_id in posts_by_id or scan.include(post)]
                    persist_candidates([post for post in accepted if post.post_id not in posts_by_id])
                    posts_by_id.update((post.post_id, post) for post in accepted)
                    write_checkpoint(checkpoint, sort_posts(posts_by_id.values()))
                if not scan.advance([post.post_id for post in page_posts]):
                    break
                if delay > 0:
                    time.sleep(delay + random.uniform(0.2, 1.5))
            break
        except XueqiuCrawlerError as exc:
            if fetched_current_posts:
                warning = f"后续翻页失败，已保留本轮最新页内容: {exc}"
                break
            if attempt == 0 and chrome_cookie_fallback and is_auth_or_waf_error(str(exc)):
                refreshed = read_chrome_xueqiu_cookie()
                if refreshed and refreshed != active_cookie:
                    active_cookie = refreshed
                    continue
            error = str(exc)
            break
    posts = sort_posts(posts_by_id.values())
    new_posts = [post for post in posts if post.post_id not in previous]
    notification_candidates = sort_posts({post.post_id: post for post in queued + new_posts}.values())

    delivery_result = auto_send_feishu(
        account,
        markdown,
        posts,
        [],
        delivery_config,
        deepseek_config,
        timeout,
        outbox=outbox,
    )
    write_post_queue(
        pending_path,
        account,
        unresolved_feishu_posts(markdown, notification_candidates, delivery_config),
    )

    atomic_write_text(markdown, render_markdown(posts, account, markdown, deepseek_config))
    write_delta(delta_path, account, new_posts if error is None else [])
    latest = posts[0] if posts else None
    latest_summary_path = write_latest_post_summary(account, markdown, latest, posts, deepseek_config)
    status = {
        "platform": "xueqiu",
        "uid": account.user_id,
        "screen_name": account.screen_name,
        "stale": error is not None and bool(posts),
        "started_at": started,
        "finished_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "posts": len(posts),
        "new_posts": 0 if error else len(new_posts),
        "latest_post_at": (latest.created_at_iso or latest.created_at) if latest else "-",
        "latest_post_url": latest.url if latest else "",
        "checkpoint": str(checkpoint),
        "markdown": str(markdown),
        "new_posts_file": str(delta_path),
        "latest_post_file": str(latest_summary_path),
    }
    _apply_delivery_status(
        status,
        fetch_ok=error is None and warning is None,
        outbox=outbox,
        config=delivery_config,
        result=delivery_result,
    )
    if error:
        status["error"] = error
        if is_auth_or_waf_error(error):
            status["hint"] = "请在浏览器确认雪球登录状态和访问限制。"
        else:
            status["hint"] = "请核对网络和接口响应，原归档已保留。"
    if warning:
        status.update(warning=warning, partial=True, error=warning)
    scan.finish(status)
    write_json(status_path, status)
    if not posts and error:
        raise XueqiuCrawlerError(error)
    return status


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Archive visible Xueqiu user timeline into Markdown.")
    parser.add_argument("--accounts", default=DEFAULT_ACCOUNTS_CONFIG)
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--status-file", default=DEFAULT_STATUS_FILE)
    parser.add_argument("--deepseek-config", default=DEFAULT_DEEPSEEK_CONFIG)
    parser.add_argument("--feishu-config", default=DEFAULT_FEISHU_CONFIG)
    parser.add_argument("--cookie", default=os.getenv(DEFAULT_COOKIE_ENV))
    parser.add_argument("--chrome-cookie-fallback", action="store_true")
    parser.add_argument("--max-pages", type=int, default=3)
    parser.add_argument("--count", type=int, default=20)
    parser.add_argument("--timeout", type=float, default=12)
    parser.add_argument("--delay", type=float, default=1.0)
    parser.add_argument("--account-delay", type=float, default=3.0)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    accounts = [account for account in load_accounts(Path(args.accounts)) if account.enabled]
    deepseek_config = load_json_object(Path(args.deepseek_config))
    try:
        feishu_config = load_json_object_strict(Path(args.feishu_config))
    except ConfigLoadError as exc:
        print(f"飞书配置读取失败，已停止抓取以避免推进检查点漏推：{exc}", file=sys.stderr)
        return 1
    statuses: list[dict[str, Any]] = []
    failures = 0
    for account in accounts:
        try:
            paths = account_paths(account, Path(args.output_dir))
        except (ValueError, OSError) as exc:
            failures += 1
            statuses.append(dict(platform="xueqiu", uid=account.user_id, screen_name=account.screen_name,
                                 ok=False, fetch_ok=False, delivery_ok=None, error=str(exc)))
            continue
        account_cookie = account.cookie or (os.getenv(account.cookie_env or DEFAULT_COOKIE_ENV) if account.cookie_env else None) or args.cookie
        print(f"== 雪球 {account.screen_name} ({account.user_id}) ==", file=sys.stderr, flush=True)
        try:
            status = run_one_account(
                account,
                Path(args.output_dir),
                account_cookie,
                deepseek_config,
                feishu_config,
                max_pages=max(1, args.max_pages),
                count=max(1, args.count),
                timeout=args.timeout,
                delay=max(0, args.delay),
                chrome_cookie_fallback=args.chrome_cookie_fallback,
            )
            statuses.append(status)
            if not status.get("ok"):
                failures += 1
            print(f"已写入 {status['markdown']}，共 {status['posts']} 条。")
        except Exception as exc:
            failures += 1
            markdown = paths[2]
            try:
                health = _delivery_outbox(account, markdown).health(
                    delivery_enabled=bool(feishu_config.get("auto_send_enabled"))
                )
            except Exception:
                health = {
                    "delivery_enabled": bool(feishu_config.get("auto_send_enabled")),
                    "delivery_ok": False if isinstance(exc, OutboxCorruptionError) else None,
                    "pending_count": 0,
                    "failed_count": 0,
                    "delivery_unknown_count": 0,
                    "sending_count": 0,
                    "oldest_pending_at": None,
                    "last_delivery_at": None,
                }
            status = {
                "platform": "xueqiu",
                "uid": account.user_id,
                "screen_name": account.screen_name,
                "ok": False,
                "fetch_ok": False,
                "finished_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                "posts": 0,
                "new_posts": 0,
                "markdown": str(markdown),
                "new_posts_file": str(paths[3]),
                "latest_post_file": str(latest_post_summary_path(paths[2])),
                "auto_feishu_sent": 0,
                "error": str(exc),
                "hint": "雪球抓取失败，通常是 XUEQIU_COOKIE 失效、浏览器未登录雪球/没有雪球 Cookie，或雪球临时风控。请用浏览器打开 https://xueqiu.com 并确认已登录后再试。",
            }
            status.update(health)
            try:
                write_json(paths[4], status)
            except Exception:
                pass
            statuses.append(status)
            print(f"雪球 {account.screen_name} 运行失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        if args.account_delay > 0:
            time.sleep(args.account_delay + random.uniform(0.3, 2.0))
    write_json(
        Path(args.status_file),
        {"run_id": os.getenv("ARCHIVE_RUN_ID"),
         "finished_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"), "accounts": statuses},
    )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
