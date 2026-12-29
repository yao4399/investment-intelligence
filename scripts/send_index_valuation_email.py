#!/usr/bin/env python3
"""Prepare or deliver the detailed index email from the runtime's fresh digest."""

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from delivery_outbox import atomic_write_json, atomic_write_text
from index_valuation.email_delivery import _target, deliver, recover_scheduled
from index_valuation.smtp_delivery import SMTPTransport
from index_valuation.email_report import render_email_content, purchase_expiry, FORMAT_VERSION
from scripts.update_index_valuation_daily import _expected_us_close_date, _expected_cn_close_date


def _config(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data.get("enabled") is not True:
        raise ValueError("index email is not enabled")
    return data


def _fresh_digest(path, slot, calendar_date):
    digest = json.loads(Path(path).read_text(encoding="utf-8"))
    run = digest.get("collection_run") or {}
    source_slot = "evening" if digest.get("delivery_scope") == "ALL" else "morning"
    if slot != "manual" and source_slot != slot:
        raise ValueError("digest scope does not match email slot")
    if run.get("delivery_slot") != source_slot:
        raise ValueError("digest lacks a matching current collection run")
    started = dt.datetime.fromisoformat(run["started_at"])
    if started.astimezone(dt.timezone(dt.timedelta(hours=8))).date().isoformat() != calendar_date:
        raise ValueError("collection batch is not from the email calendar date")
    if source_slot == "morning" or "US" in digest.get("included_markets", []):
        status = digest.get("market_collection_status", {}).get("US", {})
        actual = digest.get("market_trade_dates", {}).get("US")
        required = _expected_us_close_date(dt.date.fromisoformat(calendar_date), dt.datetime.now(dt.timezone.utc) if slot == "manual" else started)
        if status.get("status") not in {"updated", "partial_updated"} or actual != required:
            raise ValueError("morning US market did not pass trade-date freshness gate")
        if source_slot == 'morning' and run.get('morning_publication_policy'):
            from index_valuation.targets import US_INDICES
            snapshots = digest.get('report_snapshots', {})
            if (status.get('status') != 'updated'
                    or set(status.get('included_index_ids', [])) != set(US_INDICES)
                    or any(snapshots.get(identity, {}).get('trade_date') != required for identity in US_INDICES)):
                raise ValueError('morning email waits for all three US indices')
    at = dt.datetime.now(dt.timezone.utc) if slot == "manual" else started
    for market in ('CN', 'CN_BROAD'):
        if market in digest.get('included_markets', []) and digest.get('market_trade_dates', {}).get(market) != _expected_cn_close_date(dt.date.fromisoformat(calendar_date), at):
            raise ValueError('CN market did not pass completed-session freshness gate')
    return digest


def _draft_from_digest(args, config):
    digest = _fresh_digest(args.digest, args.slot, args.calendar_date)
    previous = None
    state_path = Path(args.state)
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        sent = [x for x in state.get("outbox", {}).values() if x.get("state") == "sent" and x.get("report_context") and x.get("target") == _target(config)]
        if sent:
            previous = max(sent, key=lambda x: x.get("sent_at", ""))["report_context"]
    note = None
    if getattr(args, "completion_note", None):
        note = Path(args.completion_note).read_text(encoding="utf-8").strip()
    content = render_email_content(digest, Path(args.reports), args.slot, args.calendar_date, previous, note)
    return {
        "schema_version": "index-email-draft-v1",
        "request_id": uuid.uuid4().hex,
        "recipient": config["recipient"],
        "target": _target(config),
        **content,
        "calendar_date": args.calendar_date,
        "slot": args.slot,
        "expires_at": purchase_expiry(digest),
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "market_trade_dates": digest.get("market_trade_dates", {}),
        "top_names": [item.get("name") for item in digest.get("top_opportunities", [])],
    }


def _failure_draft(args, config):
    log = Path(args.log)
    try:
        with log.open("rb") as handle:
            handle.seek(max(0, log.stat().st_size - 4096))
            tail = handle.read().decode("utf-8", errors="replace").splitlines()[-8:]
    except OSError:
        tail = []
    label = "早间" if args.slot == "morning" else "晚间"
    subject = "%s%s指数报告更新失败 [iv-%s-failure-%s]" % (
        args.calendar_date, label, args.calendar_date, args.slot)
    body = ("本次更新失败，无法形成新综述。\n%s指数采集或计算失败，未发送旧榜单。\n退出码：%s\n时间：%s\n"
            "请查看指数服务日志和本次分市场采集状态。" %
            (label, args.exit_code, dt.datetime.now().astimezone().isoformat(timespec="seconds")))
    # Customer-facing reason comes from the current batch, never a raw stack trace.
    runtime_root = Path(os.environ.get("INDEX_VALUATION_RUNTIME_DIR") or (Path(args.log).parent.parent / "index_valuation_runtime"))
    status_path = runtime_root / "reports/index_valuation/latest_collection_status.json"
    try:
        run = json.loads(status_path.read_text(encoding='utf-8'))
        if run.get('started_at', '')[:10] == args.calendar_date and run.get('delivery_slot') == args.slot:
            categories = {r.get('category') for s in run.get('markets', {}).values() for r in s.get('index_errors', {}).values()}
            reason_label = ('程序运行异常' if run.get('stage') == 'program_error' or 'program_error' in categories else
                            '报告计算异常' if run.get('stage') == 'signals_failed' or any(s.get('status') == 'calculation_failed' for s in run.get('markets', {}).values()) else
                            '数据解析异常' if 'provider_schema' in categories else
                            '收盘数据发布延迟' if 'provider_lag' in categories else '数据暂未获取')
            subject = '%s%s指数%s [iv-%s-failure-%s]' % (args.calendar_date, label, reason_label, args.calendar_date, args.slot)
            body = run.get('summary', '本次未获取有效数据') + '\n未发送旧榜单。\n'
            if reason_label == '收盘数据发布延迟':
                body += '交易已收盘，但数据源尚未提供完整的最新收盘及复权数据。已完成本时段的有界重试，未用旧值替代。\n'
            for market, status in run.get('markets', {}).items():
                body += '\n%s：%s；所需交易日%s；最后已知%s\n' % (market,
                    status.get('error') or status.get('reason') or status.get('status'), status.get('required_trade_date') or '见交易日历',
                    status.get('last_known_trade_date') or status.get('trade_date') or '无')
                for identity, reason in status.get('index_errors', {}).items():
                    body += '  %s：%s\n' % (reason.get('name') or identity, reason.get('user_reason', '数据缺失'))
    except (OSError, ValueError, TypeError):
        pass
    return {"schema_version": "index-email-draft-v1", "recipient": config["recipient"],
            "target": _target(config),
            "subject": subject, "body": body, "calendar_date": args.calendar_date,
            "slot": "failure-" + args.slot, "expires_at": None}


def _deliver(draft, config, state_path):
    if draft.get("recipient") != config["recipient"]:
        raise ValueError("draft recipient no longer matches email config")
    if draft.get("target") != _target(config):
        raise ValueError("发件账号或服务器已变更，请重新预览邮件")
    slot = draft["slot"]
    if slot == "manual":
        request_id = draft.get("request_id")
        if not isinstance(request_id, str) or len(request_id) != 32 or any(c not in "0123456789abcdef" for c in request_id):
            raise ValueError("请重新生成手动邮件预览")
        slot = "manual-" + request_id
    transport = SMTPTransport(config)
    code = deliver(state_path, config, draft["calendar_date"], slot,
                   draft["subject"], draft["body"], draft.get("expires_at"), transport,
                   html_body=draft.get("html_body"), report_context=draft.get("report_context"),
                   format_version=draft.get("format_version"))
    print(json.dumps({"email_delivery_ok": code == 0, "calendar_date": draft["calendar_date"],
                      "slot": draft["slot"], "recipient": config["recipient"],
                      "submission_only": True}, ensure_ascii=False))
    return code


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--action", choices=("send", "prepare", "send-draft", "failure", "check", "status", "recover"), required=True)
    parser.add_argument("--config", required=True)
    parser.add_argument("--state")
    parser.add_argument("--calendar-date")
    parser.add_argument("--slot", choices=("morning", "evening", "manual"))
    parser.add_argument("--digest")
    parser.add_argument("--reports")
    parser.add_argument("--draft")
    parser.add_argument("--draft-directory")
    parser.add_argument("--completion-note", help="软件发送的本次完成说明文件")
    parser.add_argument("--log")
    parser.add_argument("--exit-code", type=int)
    args = parser.parse_args(argv)
    if args.action == "recover":
        if not args.state:
            raise ValueError("state is required")
        config = json.loads(Path(args.config).read_text(encoding="utf-8"))
        return recover_scheduled(args.state, config, SMTPTransport)
    config = _config(args.config)
    if args.action in {"status", "check"}:
        transport = SMTPTransport(config)
        if args.action == "check":
            transport.check_connection()
        print(json.dumps({"smtp_config_ok": True, "connection_checked": args.action == "check"}))
        return 0
    if not args.state or not args.calendar_date or not args.slot:
        raise ValueError("state, calendar date and slot are required")
    if args.slot != "manual" and args.action in {"send", "failure"} and config.get("auto_send_enabled") is False:
        print(json.dumps({"email_skipped": "automatic_email_disabled"}))
        return 0
    if args.action == "send-draft":
        if not args.draft:
            raise ValueError("draft path is required")
        draft = json.loads(Path(args.draft).read_text(encoding="utf-8"))
        if draft.get("schema_version") != "index-email-draft-v1":
            raise ValueError("invalid email draft")
        if draft.get("calendar_date") != args.calendar_date or draft.get("slot") != args.slot:
            raise ValueError("draft date or slot does not match the send request")
        created = dt.datetime.fromisoformat(draft["created_at"])
        if created.tzinfo is None or not dt.timedelta(0) <= dt.datetime.now(dt.timezone.utc) - created <= dt.timedelta(minutes=30):
            raise ValueError("email preview expired; refresh the report")
        return _deliver(draft, config, args.state)
    if args.action == "failure":
        if args.slot == "manual":
            raise ValueError("manual failure notification unsupported")
        return _deliver(_failure_draft(args, config), config, args.state)
    if not args.digest or not args.reports:
        raise ValueError("digest and reports are required")
    draft = _draft_from_digest(args, config)
    if args.action == "send":
        return _deliver(draft, config, args.state)
    if not args.draft_directory:
        raise ValueError("draft directory is required")
    directory = Path(args.draft_directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / ("%s-%s-%s.json" % (args.calendar_date, args.slot, uuid.uuid4().hex[:12]))
    atomic_write_json(path, draft)
    path.chmod(0o600)
    uncertain_count = 0
    state_path = Path(args.state)
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        uncertain_count = sum(item.get("state") in {"sending", "delivery_unknown"}
                              for item in state.get("outbox", {}).values())
    html_path = path.with_suffix(".html")
    atomic_write_text(html_path, draft["html_body"], mode=0o600)
    preview = draft["body"][:600]
    if uncertain_count:
        preview = ("有 %s 封旧邮件交付结果待核对，软件未自动重发。本次确认将新增发送一封报告，内容可能与旧邮件重复。\n\n" % uncertain_count) + preview
    print(json.dumps({"draft_path": str(path), "html_preview_path": str(html_path), "recipient": draft["recipient"],
                      "sender": config.get("sender"), "transport": config.get("transport"),
                      "previous_uncertain_count": uncertain_count,
                      "subject": draft["subject"], "preview": preview,
                      "market_trade_dates": draft["market_trade_dates"],
                      "top_names": draft["top_names"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        # Do not emit a traceback/local variables containing SMTP credentials.
        print(json.dumps({"email_delivery_ok": False, "error": str(exc)}, ensure_ascii=False))
        raise SystemExit(1)
