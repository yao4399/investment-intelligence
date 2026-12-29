#!/usr/bin/env python3
"""Send one deduplicated Feishu alert when a scheduled valuation run fails."""

import argparse
import datetime as dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from weibo_archive import load_json_object, send_feishu_notification, write_json


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--feishu-config", required=True)
    parser.add_argument("--state", required=True)
    parser.add_argument("--calendar-date", required=True)
    parser.add_argument("--delivery-slot", choices=("morning", "evening"), required=True)
    parser.add_argument("--exit-code", required=True, type=int)
    parser.add_argument("--log", required=True)
    args = parser.parse_args()

    config = load_json_object(Path(args.feishu_config))
    if not config.get("auto_send_enabled"):
        return 0
    state_path = Path(args.state)
    state = load_json_object(state_path)
    key = "%s:%s" % (args.calendar_date, args.delivery_slot)
    if key in state.get("notified", []):
        return 0
    log_path = Path(args.log)
    try:
        recent = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-8:]
    except OSError:
        recent = []
    slot_label = "中美市场早间版" if args.delivery_slot == "morning" else "全市场晚间版"
    content = (
        "指数估值%s更新或发送失败。\n退出码：%d\n时间：%s\n"
        "系统不会用旧数据冒充本次更新，请检查服务日志。"
        % (
            slot_label,
            args.exit_code,
            dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        )
    )
    if recent:
        content += "\n\n最近日志：\n" + "\n".join(recent)
    send_feishu_notification(
        config,
        "指数估值自动更新失败｜%s" % slot_label,
        content,
        float(config.get("timeout") or 30),
    )
    notified = list(state.get("notified", [])) + [key]
    write_json(state_path, {"notified": notified[-90:]})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
