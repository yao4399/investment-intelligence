import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import send_index_valuation_digest, send_index_valuation_failure


class IndexValuationDigestTests(unittest.TestCase):
    def test_morning_and_evening_are_independently_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            digest = root / "digest.json"
            config = root / "feishu.json"
            state = root / "state.json"
            digest.write_text(
                json.dumps(
                    {
                        "report_date": "2026-08-07",
                        "delivery_scope": "MORNING",
                        "scope_label": "中美市场早间版",
                        "included_markets": ["US", "CN"],
                        "market_trade_dates": {"US": "2026-08-07", "CN": "2026-08-07"},
                        "market_collection_status": {
                            "US": {"status": "updated"},
                            "CN": {"status": "previous_close_market_not_open"},
                        },
                        "top_opportunities": [],
                        "ai_commentary": {"status": "ok", "markdown": "测试"},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            config.write_text(
                json.dumps({"auto_send_enabled": True}), encoding="utf-8"
            )

            def run(slot):
                argv = [
                    "send_index_valuation_digest.py",
                    "--digest",
                    str(digest),
                    "--feishu-config",
                    str(config),
                    "--state",
                    str(state),
                    "--calendar-date",
                    "2026-08-09",
                    "--delivery-slot",
                    slot,
                ]
                with mock.patch.object(sys, "argv", argv):
                    self.assertEqual(send_index_valuation_digest.main(), 0)

            with mock.patch.object(
                send_index_valuation_digest, "send_feishu_notification"
            ) as send:
                run("morning")
                run("morning")
                run("evening")
                run("manual")

            self.assertEqual(send.call_count, 3)
            saved = json.loads(state.read_text(encoding="utf-8"))
            self.assertEqual(
                saved["deliveries"]["2026-08-09"], ["evening", "manual", "morning"]
            )

    def test_morning_rejects_full_market_digest_before_sending(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            digest = root / "digest.json"
            config = root / "feishu.json"
            state = root / "state.json"
            digest.write_text(
                json.dumps(
                    {
                        "report_date": "2026-08-07",
                        "delivery_scope": "ALL",
                        "scope_label": "中美全市场晚间版",
                        "top_opportunities": [
                            {"index_id": "000300.SH", "name": "沪深300", "market": "CN"}
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            config.write_text(
                json.dumps({"auto_send_enabled": True}), encoding="utf-8"
            )
            argv = [
                "send_index_valuation_digest.py",
                "--digest",
                str(digest),
                "--feishu-config",
                str(config),
                "--state",
                str(state),
                "--calendar-date",
                "2026-08-09",
                "--delivery-slot",
                "morning",
            ]
            with mock.patch.object(sys, "argv", argv), mock.patch.object(
                send_index_valuation_digest, "send_feishu_notification"
            ) as send:
                with self.assertRaisesRegex(SystemExit, "必须使用包含美股的中美早间摘要"):
                    send_index_valuation_digest.main()
            send.assert_not_called()
            self.assertFalse(state.exists())

    def test_failure_alert_is_deduplicated_per_slot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "feishu.json"
            state = root / "failure-state.json"
            log = root / "error.log"
            config.write_text('{"auto_send_enabled":true}', encoding="utf-8")
            log.write_text("upstream unavailable\n", encoding="utf-8")
            argv = [
                "send_index_valuation_failure.py",
                "--feishu-config", str(config),
                "--state", str(state),
                "--calendar-date", "2026-08-11",
                "--delivery-slot", "morning",
                "--exit-code", "1",
                "--log", str(log),
            ]
            with mock.patch.object(sys, "argv", argv), mock.patch.object(
                send_index_valuation_failure, "send_feishu_notification"
            ) as send:
                self.assertEqual(send_index_valuation_failure.main(), 0)
                self.assertEqual(send_index_valuation_failure.main(), 0)
            self.assertEqual(send.call_count, 1)
            saved = json.loads(state.read_text(encoding="utf-8"))
            self.assertEqual(saved["notified"], ["2026-08-11:morning"])


if __name__ == "__main__":
    unittest.main()
