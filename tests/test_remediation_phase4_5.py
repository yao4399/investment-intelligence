from __future__ import annotations

import json
import math
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from index_valuation.config import AnalyticsConfig
from index_valuation.cn_regime import assess_cn_drawdown_regime


class RemediationPhase41Tests(unittest.TestCase):
    def test_cn_regime_rejects_nan_and_none_drawdown(self) -> None:
        cfg = AnalyticsConfig()
        for bad in (float("nan"), None, float("inf")):
            res = assess_cn_drawdown_regime("CN", bad, "down_or_range", {}, cfg)
            self.assertEqual(res["status"], "unavailable")
            self.assertEqual(res["recommendation_risk_factor"], 1.0)

    def test_empty_dataframes_do_not_crash_analytics(self) -> None:
        try:
            import pandas as pd
            from index_valuation.forecast import robust_forward_forecast
            from index_valuation.survival import estimate_time_to_high
            from index_valuation.validation import walk_forward_validate
        except ModuleNotFoundError:
            self.skipTest("pandas/numpy not available in this interpreter")
        cfg = AnalyticsConfig()
        empty = pd.DataFrame()
        self.assertEqual(robust_forward_forecast(empty, cfg)["status"], "insufficient_history")
        self.assertEqual(estimate_time_to_high(empty, "confirmed_high", cfg)["status"], "insufficient_history")
        self.assertEqual(walk_forward_validate(empty, cfg)["status"], "insufficient_history")

    def test_api_returns_400_on_malformed_date_parameters(self) -> None:
        try:
            from index_valuation.api import IndexQueryService, make_handler
            from index_valuation.storage import SQLiteStore
        except ModuleNotFoundError:
            self.skipTest("pandas/numpy not available in this interpreter")
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "test.sqlite"
            SQLiteStore(str(db))  # initialize schema
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(IndexQueryService(str(db))))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                for path in (
                    "/v1/reports/daily?date=not-a-date",
                    "/v1/sectors/rankings?known_at=bad-timestamp",
                    "/v1/quality/issues?as_of=2026-99-99",
                    "/v1/sectors/CN_CSI300/snapshot?date=invalid",
                ):
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5)
                    self.assertEqual(ctx.exception.code, 400)
                    body = json.loads(ctx.exception.read().decode("utf-8"))
                    self.assertEqual(body["error"], "invalid_parameter")
            finally:
                server.shutdown()
                server.server_close()

    def test_storage_validation_rejects_nan_close(self) -> None:
        try:
            import pandas as pd
            from index_valuation.storage import SQLiteStore, ValidationError
        except ModuleNotFoundError:
            self.skipTest("pandas/numpy not available in this interpreter")
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(str(Path(tmp) / "test.sqlite"))
            df = pd.DataFrame([{
                "trade_date": "2026-11-20",
                "index_id": "CN_CSI300",
                "market": "CN_BROAD",
                "sector": "沪深300",
                "close": math.nan,
                "total_return_close": 100.0,
                "pe_ttm": 12.0,
                "methodology_id": "test",
                "source": "test",
                "known_at": "2026-11-20T08:00:00+00:00",
                "observed_at": "2026-11-20T08:00:00+00:00",
                "vintage_quality": "live_observed_close",
            }])
            with self.assertRaises(ValidationError):
                store._normalize_frame(df)

    def test_confidence_monotonicity_and_pit_gate_and_version_bump(self) -> None:
        try:
            from index_valuation.signals import _rank_opportunity
            from tests.test_signals import _item
        except ModuleNotFoundError:
            self.skipTest("pandas/numpy not available in this interpreter")
        cfg = AnalyticsConfig()
        self.assertIn("v10", cfg.feature_version)
        self.assertIn("km-v7", cfg.model_version)

        unavail = _item(confidence="unavailable")
        unavail["robust_forecast_6m"] = {}
        ranked_unavail = _rank_opportunity(unavail)
        self.assertEqual(ranked_unavail["ranking_confidence"], "unavailable")

        low_pit = _item(confidence="high", median=0.14)
        low_pit["data_vintage"]["pit_confidence"] = "low"
        low_pit["data_vintage"]["pit_quality"] = "live_vintage_accumulating_backfilled_history"
        ranked_pit = _rank_opportunity(low_pit)
        self.assertEqual(ranked_pit["ranking_confidence"], "low")

    def test_km_bootstrap_ci_preserves_right_censored_draws(self) -> None:
        try:
            import pandas as pd
            from index_valuation.survival import _bootstrap_intervals
        except ModuleNotFoundError:
            self.skipTest("pandas/numpy not available in this interpreter")
        # Construct episodes where >50% are right-censored so many bootstrap draws have median=None
        rows = []
        for ep in range(10):
            observed = ep < 4  # 40% observed, 60% right-censored
            rows.append({
                "episode_id": f"ep-{ep}",
                "duration": 100 if observed else 500,
                "event_observed": observed,
            })
        df = pd.DataFrame(rows)
        cfg = AnalyticsConfig(bootstrap_iterations=60)
        out = _bootstrap_intervals(df, cfg)
        self.assertTrue(out.get("median_days_95ci_upper_censored"))
        ci = out.get("median_days_95ci")
        self.assertTrue(ci is None or ci[1] is None)


if __name__ == "__main__":
    unittest.main()
