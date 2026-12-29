"""Durable digest delivery; uncertainty is retained beyond provider dedup TTL."""
import datetime as dt
import hashlib
import json
import uuid

from delivery_outbox import atomic_write_json


def _now():
    return dt.datetime.now(dt.timezone.utc)


def _target(config):
    return hashlib.sha256(json.dumps([config.get(k) for k in
        ("app_id", "receiver_id_type", "receiver_id")]).encode()).hexdigest()


def deliver(state_path, state, config, title, content, calendar_date, slot, sender, purchase_expires_at=None):
    queue = state.setdefault("outbox", {})
    deliveries = state.setdefault("deliveries", {})
    key = calendar_date + ":" + slot
    if slot not in deliveries.get(calendar_date, []) and key not in queue:
        queue[key] = {"state": "pending", "uuid": str(uuid.uuid4()), "title": title,
                      "content": content, "target": _target(config), "attempts": 0,
                      "purchase_expires_at": purchase_expires_at,
                      "created_at": _now().isoformat(), "calendar_date": calendar_date, "slot": slot}
        atomic_write_json(state_path, state)
    for item in queue.values():
        if item["state"] == "sent":
            continue
        if item["state"] == "sending":
            item["state"] = "delivery_unknown"
        if item["target"] != _target(config):
            item["last_error"] = "receiver_changed_requires_review"
            atomic_write_json(state_path, state)
            continue
        # At most three attempts in a run. Unknown delivery never receives a
        # new UUID or a new deduplication window, including after a restart.
        for _ in range(3):
            if item.get("purchase_expires_at") and _now() >= dt.datetime.fromisoformat(item["purchase_expires_at"]):
                if item["state"] != "delivery_unknown":
                    item["state"] = "retryable_failed"
                item["last_error"] = "purchase_snapshot_expired_requires_review"
                item["requires_review"] = True
                atomic_write_json(state_path, state)
                break
            if item["state"] == "delivery_unknown":
                age = (_now() - dt.datetime.fromisoformat(item["first_request_at"])).total_seconds()
                if age >= 50 * 60 or age < 0:
                    item["last_error"] = "dedup_window_expired_requires_review; potential_duplicate"
                    atomic_write_json(state_path, state)
                    break
            was_unknown = item["state"] == "delivery_unknown"
            item["state"] = "sending"
            item["attempts"] += 1
            item["last_attempt_at"] = _now().isoformat()
            item.setdefault("first_request_at", item["last_attempt_at"])
            atomic_write_json(state_path, state)
            try:
                result = sender(dict(config, message_uuid=item["uuid"]), item["title"], item["content"],
                                float(config.get("timeout") or 30))
            except Exception as exc:
                # Token/config errors provably precede sending. All other
                # failures are conservative unknowns, even foreign exceptions.
                item["state"] = "retryable_failed" if not was_unknown and getattr(exc, "stage", None) in {"configuration", "token"} else "delivery_unknown"
                item["last_error"] = type(exc).__name__ + ": " + str(exc)
                item["last_failed_at"] = _now().isoformat()
                if item["state"] == "retryable_failed":
                    item.pop("first_request_at", None)
                atomic_write_json(state_path, state)
                if item["state"] == "retryable_failed":
                    break
                continue
            item["state"] = "sent"
            item["sent_at"] = _now().isoformat()
            item["receipt"] = result if isinstance(result, dict) else {}
            date = item["calendar_date"]
            deliveries[date] = sorted(set(deliveries.get(date, []) + [item["slot"]]))
            state.update(last_sent_calendar_date=date, last_delivery_slot=item["slot"],
                         sent_at=item["sent_at"])
            atomic_write_json(state_path, state)
            break
    unresolved = [item for item in queue.values() if item["state"] != "sent"]
    state["delivery_health"] = {
        "delivery_ok": not unresolved, "pending_count": len(unresolved),
        "sent_count": sum(item["state"] == "sent" for item in queue.values()),
        "failed_count": sum(item["state"] in {"retryable_failed", "delivery_unknown"} for item in unresolved),
        "delivery_unknown_count": sum(item["state"] == "delivery_unknown" for item in unresolved),
        "oldest_pending_at": min((item["created_at"] for item in unresolved), default=None),
        "last_delivery_at": state.get("sent_at"),
    }
    atomic_write_json(state_path, state)
    print("index_valuation_delivery " + json.dumps(state["delivery_health"], ensure_ascii=False))
    return 0 if not unresolved else 1
