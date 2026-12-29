"""Offline ledger review. No transport, credentials or resend action."""
import argparse
import datetime as dt
import fcntl
import hashlib
import json
from pathlib import Path

from .email_delivery import SCHEMA_VERSION, SHANGHAI, _now, _save, review_rows

LEDGERS = {"index": "index_valuation_email_state.json",
           "author": "author_discovery_runtime/data/evening_email_state.json"}


def archive_failed_authors(state, now):
    """Caller holds the delivery lock. Legacy ledgers remain read-only."""
    if state.get("schema_version") != SCHEMA_VERSION:
        return []
    changed = []
    for key, item in state["outbox"].items():
        if key != item["calendar_date"] + ":" + item["slot"]:
            raise ValueError("批次标识不一致")
        if (item["state"] == "retryable_failed" and item["slot"] == "author_evening"
                and dt.date.fromisoformat(item["calendar_date"]) < now.astimezone(SHANGHAI).date()):
            item.update(state="expired", expired_at=now.isoformat(), requires_review=False,
                        review=dict(at=now.isoformat(), action="晚报已过期，归档失败记录，未补发"))
            changed.append(key)
    return changed


def review(path, *, evidence=None, archive=False, apply=False):
    """Evidence is an independent Sent-folder observation, never just a locally generated ID."""
    if not path.is_file():
        raise FileNotFoundError(path)
    with path.with_suffix(path.suffix + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads(path.read_text(encoding="utf-8"))
        if state.get("schema_version") != SCHEMA_VERSION or not isinstance(state.get("outbox"), dict):
            raise ValueError("邮件账本格式异常")
        now = _now()
        changed = archive_failed_authors(state, now) if archive else []
        if evidence:
            key = evidence["batch"]
            item = state["outbox"][key]
            if key != item["calendar_date"] + ":" + item["slot"]:
                raise ValueError("批次标识不一致")
            when = dt.datetime.fromisoformat(evidence["sent_at"].replace("Z", "+00:00"))
            attempt = dt.datetime.fromisoformat(item["last_attempt_at"])
            # Older Apple Mail batches have no stored Message-ID. Require an
            # exact digest from the independently retrieved message in that case.
            if item.get("message_id"):
                matches = evidence.get("message_id") == item["message_id"]
            else:
                body = "".join(item["body"].split()).encode("utf-8")
                matches = bool(body) and evidence.get("body_sha256") == hashlib.sha256(body).hexdigest()
            if (not matches
                    or not evidence.get("sent_record_id") or evidence.get("body_and_addresses_match") is not True
                    or when.tzinfo is None or abs((when - attempt).total_seconds()) > 120):
                raise ValueError("已发送证据不足或不匹配")
            if item["state"] == "delivery_unknown":
                item.update(state="sent", sent_at=when.isoformat(), requires_review=False,
                            receipt="verified_in_sent", sent_record_id=evidence["sent_record_id"],
                            review=dict(at=now.isoformat(), action="已核对已发送记录、收发方和正文"))
                changed.append(key)
            elif item.get("sent_record_id") != evidence["sent_record_id"]:
                raise ValueError("批次不在待核实状态")
        if apply:
            if changed or not path.with_suffix(".health.json").exists():
                _save(path, state)
        return dict(changed=changed, reviews=review_rows(state))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--service", type=Path, default=Path.home() / ".investment_intelligence")
    parser.add_argument("--archive-authors", action="store_true")
    parser.add_argument("--evidence", type=Path, help="JSON from independent mailbox review")
    parser.add_argument("--apply", action="store_true", help="write verified changes, default dry-run")
    args = parser.parse_args()
    evidence = json.loads(args.evidence.read_text()) if args.evidence else None
    if evidence and evidence.get("channel") not in LEDGERS:
        parser.error("unknown channel")
    for channel, relative in LEDGERS.items():
        result = review(args.service / relative, archive=channel == "author" and args.archive_authors,
                        evidence=evidence if evidence and evidence["channel"] == channel else None, apply=args.apply)
        print(json.dumps(dict(result, channel=channel, applied=args.apply), ensure_ascii=False))


if __name__ == "__main__":
    main()
