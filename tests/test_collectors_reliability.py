import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd
import requests

from index_valuation.collectors import _stamp_vintage, _worldperatio_monthly_pe, _yahoo_chart, collect_us_indices


class CollectorReliabilityTests(unittest.TestCase):
    def _cache(self, root: Path, age_hours: float) -> Path:
        path = root / "worldperatio_sp-500.csv"
        pd.DataFrame(
            {"valuation_as_of_date": ["2026-08-01"], "pe_ttm": [25.4]}
        ).to_csv(path, index=False)
        stamp = time.time() - age_hours * 3600
        os.utime(path, (stamp, stamp))
        return path

    def test_recent_monthly_valuation_cache_avoids_duplicate_network_call(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._cache(root, age_hours=2)
            with mock.patch.dict(
                os.environ, {"INDEX_VALUATION_SOURCE_CACHE_DIR": str(root)}
            ), mock.patch("index_valuation.collectors.requests.get") as get:
                frame = _worldperatio_monthly_pe("sp-500")
            get.assert_not_called()
            self.assertEqual(frame.attrs["source_mode"], "fresh_cache")
            self.assertEqual(float(frame.iloc[-1]["pe_ttm"]), 25.4)

    def test_provider_failure_uses_labelled_monthly_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._cache(root, age_hours=24)
            with mock.patch.dict(
                os.environ, {"INDEX_VALUATION_SOURCE_CACHE_DIR": str(root)}
            ), mock.patch(
                "index_valuation.collectors.requests.get",
                side_effect=requests.ReadTimeout("provider timeout"),
            ):
                frame = _worldperatio_monthly_pe("sp-500")
            self.assertEqual(frame.attrs["source_mode"], "cached_after_provider_failure")

    def test_yahoo_request_has_bounded_connect_and_read_timeout(self):
        response = mock.Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "chart": {
                "result": [
                    {
                        "timestamp": [1786924800],
                        "indicators": {
                            "quote": [{"close": [100.0]}],
                            "adjclose": [{"adjclose": [101.0]}],
                        },
                    }
                ]
            }
        }
        with mock.patch("index_valuation.collectors.requests.get", return_value=response) as get:
            frame = _yahoo_chart(
                "SPY", pd.Timestamp("2026-08-01"), pd.Timestamp("2026-08-18")
            )
        self.assertEqual(len(frame), 1)
        self.assertEqual(get.call_args.kwargs["timeout"], (5, 15))

    def test_us_total_return_proxy_lag_cannot_relabel_old_day_as_fresh(self):
        def chart(symbol, *_):
            dates = ['2026-10-06', '2026-10-07'] if symbol.startswith('^') else ['2026-10-06']
            return pd.DataFrame({'trade_date': pd.to_datetime(dates),
                                 'close': [100.0] * len(dates), 'adjusted_close': [100.0] * len(dates)})
        with mock.patch('index_valuation.collectors._yahoo_chart', side_effect=chart), \
             mock.patch('index_valuation.collectors._fred_dgs10', return_value=pd.DataFrame()):
            with self.assertRaisesRegex(ValueError, 'total-return proxy lags index price'):
                collect_us_indices(years=2)

    def test_vintage_stamp_uses_receipt_time_and_only_latest_row_is_live(self):
        frame = pd.DataFrame(
            {
                "trade_date": pd.to_datetime(["2026-09-10", "2026-09-11"]),
                "index_id": ["US_TEST", "US_TEST"],
                "market": ["US", "US"],
                "sector": ["Test", "Test"],
                "parent_index_id": [None, None],
                "close": [100.0, 101.0],
                "total_return_close": [100.0, 101.0],
                "pe_ttm": [20.0, 20.0],
                "pb_lf": [None, None],
                "ps_ttm": [None, None],
                "dividend_yield_ttm": [None, None],
                "methodology_id": ["test", "test"],
                "source": ["provider", "provider"],
                "known_at": [None, None],
                "revision_no": [1, 1],
                "is_backfilled": [1, 1],
                "profitable_weight": [None, None],
                "top10_weight": [None, None],
                "return_series_kind": ["total_return", "total_return"],
                "valuation_as_of_date": pd.to_datetime(["2026-09-01", "2026-09-01"]),
            }
        )
        result = _stamp_vintage(frame, "US", collection_mode="fresh_cache")
        self.assertEqual(result["vintage_quality"].tolist(), [
            "backfilled_latest", "live_observed_cached_valuation"
        ])
        self.assertEqual(result["is_backfilled"].tolist(), [1, 0])
        self.assertNotIn("2026-09-11T23:59:59", result.iloc[-1]["known_at"])
        self.assertEqual(result.iloc[0]["data_vintage_id"], result.iloc[1]["data_vintage_id"])


if __name__ == "__main__":
    unittest.main()
