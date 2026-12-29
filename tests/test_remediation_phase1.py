from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from index_valuation import market_calendar
from index_valuation.allocation_policy import current_members


class RemediationPhase1Tests(unittest.TestCase):
    def test_cn_calendar_covers_2027_holidays_and_expiry_warning(self):
        cst = ZoneInfo("Asia/Shanghai")
        # 2027-01-02 (New Year holiday) -> 2026-12-31
        self.assertEqual(
            market_calendar.latest_completed_cn_session(dt.datetime(2027, 1, 2, 16, 0, tzinfo=cst)),
            "2026-12-31",
        )
        # 2027-02-10 (Spring Festival 02-05..02-13) -> 2027-02-04
        self.assertEqual(
            market_calendar.latest_completed_cn_session(dt.datetime(2027, 2, 10, 16, 0, tzinfo=cst)),
            "2027-02-04",
        )
        # 2027-10-05 (National Day 10-01..10-07) -> 2027-09-30
        self.assertEqual(
            market_calendar.latest_completed_cn_session(dt.datetime(2027, 10, 5, 16, 0, tzinfo=cst)),
            "2027-09-30",
        )
        # Trading days behind during Spring Festival should be 0 despite 6+ calendar days
        behind = market_calendar.trading_days_behind(
            dt.date(2027, 2, 4), dt.datetime(2027, 2, 12, 20, 0, tzinfo=cst), "CN"
        )
        self.assertEqual(behind, 0)
        # 3 completed trading days behind after holiday ends (Feb 15, 16, 17)
        behind_after = market_calendar.trading_days_behind(
            dt.date(2027, 2, 4), dt.datetime(2027, 2, 17, 16, 0, tzinfo=cst), "CN"
        )
        self.assertEqual(behind_after, 3)

        # Coverage warning triggers within 45 days of max covered year end
        warn = market_calendar.calendar_coverage_status(
            dt.datetime(2027, 11, 20, 10, 0, tzinfo=cst), "CN", warn_days=45
        )
        self.assertIsNotNone(warn["warning"])
        ok = market_calendar.calendar_coverage_status(
            dt.datetime(2026, 11, 22, 10, 0, tzinfo=cst), "CN", warn_days=45
        )
        self.assertIsNone(ok["warning"])

    def test_allocation_policy_allows_morning_cn_previous_close(self):
        digest = {
            "delivery_scope": "MORNING",
            "market_trade_dates": {"CN_BROAD": "2026-11-20", "US": "2026-11-20"},
            "market_collection_status": {
                "CN_BROAD": {"status": "previous_close_market_not_open"},
                "US": {"status": "updated"},
            },
            "market_overview": {
                "per_index": [
                    {
                        "index_id": "CN_CSI300",
                        "name": "沪深300",
                        "market": "CN_BROAD",
                        "trade_date": "2026-11-20",
                        "quality_status": "ok",
                        "pe_ttm": 12.5,
                        "percentiles_5y_10y": {"5y": 40.0, "10y": 45.0},
                        "trend_label": "持续上升",
                    }
                ]
            },
        }
        members = current_members(digest, "CN_BROAD")
        self.assertEqual(len(members), 1)
        # Evening scope must NOT accept previous_close_market_not_open
        digest["delivery_scope"] = "ALL"
        self.assertEqual(current_members(digest, "CN_BROAD"), [])

    def test_funds_rendering_suspended_status_and_safe_https_links(self):
        from index_valuation.funds.rendering import render_snapshot_html

        snapshot = {
            "batch_id": "test",
            "started_at": "2026-11-22T00:00:00Z",
            "finished_at": "2026-11-22T00:01:00Z",
            "status": "completed",
            "source_health": {},
            "coverage": {},
            "funds": [
                {
                    "code": "000001",
                    "name": "测试基金",
                    "index_id": "CN_CSI300",
                    "tracking_index": "沪深300",
                    "instrument": "otc",
                    "share_class": "A",
                    "currency": "CNY",
                    "manager_url": "javascript:alert(1)",
                    "identity_source": "https://example.com/id",
                    "options": [],
                    "observations": [
                        {
                            "provider": "eastmoney",
                            "status": "observed",
                            "observation": {
                                "status_observed": "暂停申购",
                                "scope": "公开页面",
                            },
                            "evidence": {
                                "url": "javascript:alert(2)",
                                "fetched_at": "2026-11-22T00:00:30Z",
                            },
                        }
                    ],
                }
            ],
        }
        html_out = render_snapshot_html(snapshot)
        self.assertIn("来源页面显示暂停；渠道状态未知", html_out)
        self.assertNotIn("javascript:alert", html_out)
        self.assertIn('href="https://example.com/id"', html_out)

    def test_cli_default_db_and_missing_db_guard(self):
        try:
            from index_valuation.cli import DEFAULT_DB_PATH, build_parser, main
        except ModuleNotFoundError:
            self.skipTest("pandas/numpy not available in this interpreter")
        args = build_parser().parse_args(["report"])
        self.assertEqual(args.db, DEFAULT_DB_PATH)
        self.assertEqual(args.db, "data/index_valuation/index_valuation.sqlite")
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "does_not_exist.sqlite"
            with self.assertRaises(SystemExit):
                main(["--db", str(missing), "report"])
            self.assertFalse(missing.exists())

    def test_service_history_quality_status_trading_days(self):
        try:
            from index_valuation.service import history_quality_status
        except ModuleNotFoundError:
            self.skipTest("pandas/numpy not available in this interpreter")
        # 9 calendar days during Spring Festival, 0 trading days behind -> ok
        self.assertEqual(history_quality_status(9, 0, 5, trading_days_behind=0), "ok")
        self.assertEqual(history_quality_status(9, 0, 5, trading_days_behind=2), "ok")
        self.assertEqual(history_quality_status(3, 0, 5, trading_days_behind=3), "stale")
        # Legacy fallback when trading_days_behind is None
        self.assertEqual(history_quality_status(5, 0, 5), "stale")

    def test_collectors_do_not_require_akshare(self):
        try:
            from index_valuation import collectors
            from index_valuation.collection_reliability import CollectionUnavailable
        except ModuleNotFoundError:
            self.skipTest("pandas/numpy/requests not available in this interpreter")
        with mock.patch.dict(sys.modules, {"akshare": None}):
            with mock.patch.object(collectors, "_csi_history", side_effect=RuntimeError("mock_stop")):
                with self.assertRaises(CollectionUnavailable):
                    collectors.collect_csi_sectors(years=1, index_ids=["CSI_000991"])

    def test_morning_updater_grace_and_afternoon_wake_and_calendar_error(self):
        from scripts import update_index_valuation_daily as updater

        cst = ZoneInfo("Asia/Shanghai")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report_dir = root / "reports" / "index_valuation"
            report_dir.mkdir(parents=True)
            # Pre-existing yesterday CN closes (2026-11-19)
            for suffix, market in (("cn", "CN"), ("cn_broad", "CN_BROAD")):
                (report_dir / f"2026-11-19_{suffix}.json").write_text(
                    json.dumps({"metadata": {"market": market, "report_date": "2026-11-19"}}),
                    encoding="utf-8",
                )
            # Case 1: US calendar lookup fails during scheduled morning -> exit 1 (not DEFERRED_EXIT)
            with mock.patch.object(updater, "_now_shanghai", return_value=dt.datetime(2026, 11, 20, 8, 0, tzinfo=cst)), \
                 mock.patch.object(updater, "_expected_us_close_date", side_effect=ValueError("no cal")), \
                 mock.patch.object(updater, "_expected_cn_close_date", return_value="2026-11-19"):
                rc = updater.main([
                    "--slot", "morning",
                    "--scheduled-morning",
                    "--runtime", str(root),
                ])
            self.assertEqual(rc, 1)

            # Case 2: Morning wake at 16:00 CST still evaluates CN against 08:00 CST (2026-11-19)
            captured_cn_at = []
            real_cn = updater._expected_cn_close_date

            def spy_cn(china_date, at=None):
                captured_cn_at.append(at)
                return real_cn(china_date, at)

            (report_dir / "morning_refresh_state.json").unlink(missing_ok=True)
            with mock.patch.object(updater, "_now_shanghai", return_value=dt.datetime(2026, 11, 20, 16, 0, tzinfo=cst)), \
                 mock.patch.object(updater, "_expected_cn_close_date", side_effect=spy_cn), \
                 mock.patch.object(updater, "_expected_us_close_date", side_effect=ValueError("stop")):
                updater.main([
                    "--slot", "morning",
                    "--scheduled-morning",
                    "--runtime", str(root),
                ])
            self.assertEqual(len(captured_cn_at), 1)
            self.assertEqual(captured_cn_at[0].astimezone(cst).hour, 8)

            # Case 3: Early wake 30s before next_retry_at (09:59:30 vs 10:00:00) proceeds instead of deferring
            (report_dir / "morning_refresh_state.json").write_text(
                json.dumps({
                    "policy_version": updater.MORNING_POLICY_VERSION,
                    "calendar_date": "2026-11-20",
                    "started_at": "2026-11-20T08:00:00+08:00",
                    "stage": "waiting_publication",
                    "next_retry_at": "2026-11-20T10:00:00+08:00",
                    "us": {"attempts": 1},
                }),
                encoding="utf-8",
            )
            with mock.patch.object(updater, "_now_shanghai", return_value=dt.datetime(2026, 11, 20, 9, 59, 30, tzinfo=cst)), \
                 mock.patch.object(updater, "_expected_us_close_date", side_effect=ValueError("reached_collect")):
                rc_early = updater.main([
                    "--slot", "morning",
                    "--scheduled-morning",
                    "--runtime", str(root),
                ])
            self.assertEqual(rc_early, 1)  # Did not defer early


if __name__ == "__main__":
    unittest.main()
