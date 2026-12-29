import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from index_valuation.email_delivery import deliver
from index_valuation.email_report import render_email
from scripts import send_index_valuation_email


CONFIG = {"enabled": True, "transport": "apple_mail", "recipient": "sample@example.org",
          "sent_mailbox": "Sent Mail"}


def fixture(root):
    day = "2026-10-08"
    report = {"metadata": {"market": "US", "report_date": "2026-10-07"}, "sectors": [{
        "index_id": "US_NDX",
        "valuation": {"pe_ttm": 28.2, "pb_lf": None, "valuation_label": "偏贵",
                      "percentiles": {"pe_ttm": {"5y": 64, "10y": 71}}},
        "position": {"drawdown_from_ath": -0.12, "trend_state": "persistent_up"},
        "time_to_high": {"confirmed_high": {"probabilities": {"126": 0.43}}},
    }]}
    (root / "2026-10-07_us.json").write_text(json.dumps(report))
    digest = {
        "market_freshness_gate_version": "market-current-batch-v1",
        "delivery_scope": "MORNING", "included_markets": ["US"],
        "market_trade_dates": {"US": "2026-10-07", "CN": "2026-09-30"},
        "market_collection_status": {
            "US": {"status": "updated", "trade_date": "2026-10-07"},
            "CN": {"status": "failed_previous_data", "trade_date": "2026-09-30"}},
        "collection_run": {"delivery_slot": "morning", "started_at": "2026-10-08T00:01:00+00:00"},
        "top_opportunities": [{"index_id": "US_NDX", "market": "US", "name": "纳斯达克100指数",
                               "capital_growth_label": "谨慎观察", "ranking_confidence": "medium",
                               "forward_6m_median_pct": 4.2, "downside_pct": -9.0,
                               "downside_metric_label": "预测下限", "stress_drawdown_pct": -13.0,
                               "recovery_required_pct": 14.9, "annualized_volatility_60d_pct": 22.1,
                               "episode_count": 12, "oos_non_overlapping_count": 9,
                               "risks": ["汇率与波动风险"]}],
        "fund_purchase": {"finished_at": "2026-10-08T00:10:00+00:00",
                          "counts": {"channel_verified": 0}, "funds": [{
            "index_id": "US_NDX", "match": "exact", "code": "019548",
            "name": "纳斯达克100ETF联接C", "share_class": "C", "instrument": "fund",
            "observations": [{"status": "observed", "provider": "eastmoney",
                              "observation": {"original_purchase_tiers": [{"rate": 0}],
                                              "sales_service_pct": 0.4,
                                              "status_observed": "开放申购",
                                              "daily_limit_observed": "10元"},
                              "evidence": {"fetched_at": "2026-10-08T00:09:00+00:00"}}]
        }]}}
    return day, digest


class Transport:
    def __init__(self, sent=False, error=None):
        self.sent = sent
        self.error = error
        self.sends = 0

    def found_in_sent(self, subject):
        return self.sent

    def send(self, subject, body):
        self.sends += 1
        if self.error:
            raise self.error
        self.sent = True


class IndexEmailTests(unittest.TestCase):
    def test_detail_is_plain_text_and_includes_product_cost_and_risk(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            day, digest = fixture(root)
            subject, body = render_email(digest, root, "morning", day)
            self.assertIn("[iv-2026-10-08-morning]", subject)
            for value in ("纳斯达克100指数", "019548", "销售服务费0.4%/年",
                          "10元", "支付宝/招行/证券账户", "-9.0%", "12段独立行情",
                          "A股行业2026-09-30（采集失败，未入榜）"):
                self.assertIn(value, body)
            self.assertIn("【先看结论】", body)
            self.assertIn("【逐项详情与同指数基金】", body)
            self.assertIn("【购买前核对】", body)
            self.assertNotIn("| --- |", body)
            self.assertNotIn("**", body)

    def test_renderer_rejects_failed_ranked_market(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            day, digest = fixture(root)
            digest["top_opportunities"][0]["market"] = "CN"
            with self.assertRaisesRegex(ValueError, "excluded market"):
                render_email(digest, root, "morning", day)

    def test_success_is_verified_and_duplicate_run_is_noop(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            transport = Transport()
            args = (path, CONFIG, "2026-10-08", "morning", "subject", "body", None, transport)
            self.assertEqual(deliver(*args), 0)
            self.assertEqual(deliver(*args), 0)
            self.assertEqual(transport.sends, 1)
            state = json.loads(path.read_text())
            self.assertEqual(state["outbox"]["2026-10-08:morning"]["state"], "sent")
            self.assertTrue(state["delivery_health"]["delivery_ok"])

    def test_send_exception_is_unknown_and_never_resends_without_review(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            transport = Transport(error=TimeoutError("Mail timeout"))
            args = (path, CONFIG, "2026-10-08", "morning", "subject", "body", None, transport)
            self.assertEqual(deliver(*args), 1)
            self.assertEqual(deliver(*args), 1)
            self.assertEqual(transport.sends, 1)
            item = json.loads(path.read_text())["outbox"]["2026-10-08:morning"]
            self.assertEqual(item["state"], "delivery_unknown")
            self.assertTrue(item["requires_review"])

    def test_restart_reconciles_sending_state_in_sent_folder(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            transport = Transport(error=TimeoutError("uncertain"))
            args = (path, CONFIG, "2026-10-08", "morning", "subject", "body", None, transport)
            self.assertEqual(deliver(*args), 1)
            state = json.loads(path.read_text())
            state["outbox"]["2026-10-08:morning"]["state"] = "sending"
            path.write_text(json.dumps(state))
            recovered = Transport(sent=True)
            self.assertEqual(deliver(*args[:-1], recovered), 0)
            self.assertEqual(recovered.sends, 0)
            self.assertEqual(json.loads(path.read_text())["outbox"]["2026-10-08:morning"]["state"], "sent")

    def test_expired_fund_snapshot_is_not_sent(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            transport = Transport()
            expired = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)).isoformat()
            self.assertEqual(deliver(path, CONFIG, "2026-10-08", "morning", "subject", "body", expired, transport), 1)
            self.assertEqual(transport.sends, 0)

    def test_prepared_draft_date_mismatch_cannot_send(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            draft = {"schema_version": "index-email-draft-v1", "recipient": CONFIG["recipient"],
                     "calendar_date": "2026-10-08", "slot": "manual", "subject": "subject", "body": "body",
                     "created_at": dt.datetime.now(dt.timezone.utc).isoformat()}
            (root / "draft.json").write_text(json.dumps(draft))
            (root / "config.json").write_text(json.dumps(CONFIG))
            with self.assertRaisesRegex(ValueError, "date or slot"):
                send_index_valuation_email.main([
                    "--action", "send-draft", "--config", str(root / "config.json"),
                    "--state", str(root / "state.json"), "--calendar-date", "2026-10-09",
                    "--slot", "manual", "--draft", str(root / "draft.json")])
            self.assertFalse((root / "state.json").exists())


if __name__ == "__main__":
    unittest.main()
