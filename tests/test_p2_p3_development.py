import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

from index_valuation.api import IndexQueryService
from index_valuation.collectors import _fred_dgs10
from index_valuation.config import AnalyticsConfig
from index_valuation.features import add_features
from index_valuation.live_validation import (
    live_prediction_calibration,
    shadow_revision_diagnostics,
)
from index_valuation.storage import SQLiteStore


class P2P3DevelopmentTests(unittest.TestCase):
    @staticmethod
    def _rows(dates):
        return pd.DataFrame(
            {
                "trade_date": dates,
                "index_id": "US_TEST",
                "market": "US",
                "sector": "Test",
                "close": np.arange(len(dates), dtype=float) + 100.0,
                "total_return_close": np.arange(len(dates), dtype=float) + 100.0,
                "pe_ttm": 20.0,
                "pb_lf": np.nan,
                "ps_ttm": np.nan,
                "dividend_yield_ttm": np.nan,
                "risk_free_10y": 0.04,
                "risk_free_as_of_date": dates,
                "risk_free_source": "Federal Reserve H.15 DGS10 via FRED",
                "vintage_quality": "live_observed",
                "observed_at": "2026-09-13T06:00:00+00:00",
                "known_at": "2026-09-13T06:00:00+00:00",
                "data_vintage_id": "test-live-vintage",
                "collection_mode": "live_provider",
            }
        )

    @staticmethod
    def _report(expected_return=0.10):
        return {
            "metadata": {
                "report_date": "2026-09-11",
                "market": "US",
                "feature_version": "feature-test",
                "event_definition_version": "event-test",
                "model_version": "model-test",
                "generated_at": "2026-09-13T06:00:00+00:00",
                "prediction_mode": "live_frozen_v2",
            },
            "sectors": [
                {
                    "index_id": "US_TEST",
                    "sector": "Test",
                    "market": "US",
                    "trade_date": "2026-09-11",
                    "quality_status": "ok",
                    "data_vintage": {
                        "latest_data_vintage_id": "live-1",
                        "pit_quality": "live_vintage_accumulating_backfilled_history",
                    },
                    "valuation": {"valuation_score": 30.0, "erp": 0.01},
                    "position": {"total_return_close": 100.0, "running_high": 105.0},
                    "time_to_high": {
                        "confirmed_high": {
                            "probabilities": {"126": 0.4, "252": 0.6},
                            "unconditional_benchmark": {
                                "probabilities": {"126": 0.3, "252": 0.5}
                            },
                        }
                    },
                    "robust_forecast_6m": {
                        "expected_return": expected_return,
                        "baseline_expected_return": 0.04,
                        "positive_probability": 0.7,
                        "baseline_positive_probability": 0.6,
                        "path_risk": {
                            "severe_drawdown_probability": 0.2,
                            "baseline_severe_drawdown_probability": 0.3,
                            "entry_adverse_p10": -0.12,
                            "baseline_entry_adverse_p10": -0.15,
                        },
                    },
                    "model_diagnostics": {
                        "live_shadow_validation": {"status": "accumulating"},
                        "live_prediction_calibration": {"status": "accumulating"},
                    },
                }
            ],
        }

    def test_shadow_validation_uses_first_live_receipts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "rows.csv"
            self._rows(["2026-08-28", "2026-09-11"]).to_csv(path, index=False)
            store = SQLiteStore(str(root / "test.sqlite"))
            store.ingest_csv(str(path))
            config = AnalyticsConfig(
                shadow_min_trade_dates=2,
                shadow_min_calendar_months=2,
            )
            result = shadow_revision_diagnostics(store, "US_TEST", config)
            self.assertEqual(result["status"], "validated")
            self.assertEqual(result["trade_date_count"], 2)
            self.assertEqual(result["price_material_revision_rate"], 0.0)

    def test_frozen_prediction_is_not_overwritten_by_same_day_rerun(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteStore(str(Path(directory) / "test.sqlite"))
            store.save_report(self._report(0.10))
            store.save_report(self._report(0.90))
            predictions = store.load_live_predictions("US_TEST", "model-test")
            self.assertEqual(len(predictions), 1)
            self.assertAlmostEqual(predictions.iloc[0]["expected_return_6m"], 0.10)

    def test_live_calibration_waits_for_maturity_and_compares_baseline(self):
        dates = pd.bdate_range("2024-01-02", periods=800)
        history = self._rows(dates)
        history["trade_date"] = pd.to_datetime(history["trade_date"])
        history["source"] = "test"
        history["methodology_id"] = "test"
        history["return_series_kind"] = "total_return"
        origins = [1, 300]
        prediction_rows = []
        for position in origins:
            actual = float(
                history.iloc[position + 126]["total_return_close"]
                / history.iloc[position]["total_return_close"]
                - 1.0
            )
            prediction_rows.append(
                {
                    "report_date": dates[position - 1],
                    "generated_at": dates[position - 1].strftime("%Y-%m-%dT22:00:00+00:00"),
                    "market": "US",
                    "vintage_quality": "live_vintage_accumulating_backfilled_history",
                    "payload_json": '{"prediction_mode":"live_frozen_v2","source":"test","methodology_id":"test","position":{"return_series_kind":"total_return"}}',
                    "total_return_close": float(history.iloc[position - 1]["total_return_close"]),
                    "positive_probability_6m": 1.0,
                    "baseline_positive_probability_6m": 0.5,
                    "running_high": float(history.iloc[position]["total_return_close"]),
                    "expected_return_6m": actual,
                    "baseline_return_6m": 0.0,
                    "severe_drawdown_probability_6m": 0.0,
                    "baseline_severe_drawdown_probability_6m": 0.5,
                    "entry_adverse_p10_6m": 0.0,
                    "baseline_entry_adverse_p10_6m": -0.5,
                    "probability_high_6m": 1.0,
                    "baseline_probability_high_6m": 0.5,
                    "probability_high_12m": 1.0,
                    "baseline_probability_high_12m": 0.5,
                }
            )
        predictions = pd.DataFrame(prediction_rows)
        config = AnalyticsConfig(
            live_calibration_min_mature_6m_origins=2,
            live_calibration_min_non_overlapping_origins=2,
            live_calibration_min_subwindow_origins=1,
        )
        result = live_prediction_calibration(predictions, history, config)
        self.assertEqual(result["status"], "validated")
        self.assertTrue(result["model_upgrade_allowed"])
        self.assertEqual(result["mature_6m_origin_count"], 2)
        self.assertEqual(result["non_overlapping_6m_origin_count"], 2)

    def test_erp_is_diagnostic_and_uses_decimal_rate(self):
        frame = self._rows(pd.bdate_range("2020-01-02", periods=300))
        frame["trade_date"] = pd.to_datetime(frame["trade_date"])
        result = add_features(frame, AnalyticsConfig(min_percentile_observations=60))
        self.assertAlmostEqual(result.iloc[-1]["earnings_yield"], 0.05)
        self.assertAlmostEqual(result.iloc[-1]["erp"], 0.01)

    def test_readonly_query_service_returns_rankings_and_quality(self):
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / "test.sqlite")
            store = SQLiteStore(database)
            store.save_report(self._report())
            service = IndexQueryService(database)
            rankings = service.rankings()
            self.assertEqual(rankings[0]["index_id"], "US_TEST")
            self.assertEqual(rankings[0]["erp"], 0.01)
            self.assertTrue(service.quality_issues())

    def test_fred_dgs10_parser_preserves_observation_date(self):
        response = mock.Mock()
        response.raise_for_status.return_value = None
        response.text = "observation_date,DGS10\n2026-09-10,4.75\n2026-09-11,.\n"
        with mock.patch("index_valuation.collectors.requests.get", return_value=response):
            result = _fred_dgs10(pd.Timestamp("2026-09-01"), pd.Timestamp("2026-09-12"))
        self.assertEqual(len(result), 1)
        self.assertEqual(result.iloc[0]["risk_free_as_of_date"].strftime("%Y-%m-%d"), "2026-09-10")
        self.assertAlmostEqual(result.iloc[0]["risk_free_10y"], 0.0475)


if __name__ == "__main__":
    unittest.main()
