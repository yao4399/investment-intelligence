import json
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

from index_valuation.config import AnalyticsConfig
from index_valuation.features import add_features
from index_valuation.forecast import _monthly_samples, robust_forward_forecast
from index_valuation.service import IndexValuationService, history_quality_status
from index_valuation.storage import SQLiteStore, ValidationError
from index_valuation.survival import (
    _event_duration,
    _forward_return_summary,
    _select_cohort,
    estimate_pooled_time_to_high,
    kaplan_meier,
    trend_bucket,
)
from scripts.compact_index_valuation_db import compact_database


class FeatureTests(unittest.TestCase):
    def test_tiny_prelaunch_stub_is_trimmed_without_material_quality_penalty(self):
        self.assertEqual(history_quality_status(1, 2, 5), "ok")
        self.assertEqual(history_quality_status(1, 5, 5), "ok")
        self.assertEqual(history_quality_status(1, 6, 5), "segmented_history")
        self.assertEqual(history_quality_status(5, 0, 5), "stale")

    def test_historical_percentile_does_not_change_when_future_is_appended(self):
        dates = pd.bdate_range("2020-01-01", periods=80)
        base = pd.DataFrame(
            {
                "trade_date": dates,
                "total_return_close": np.linspace(100, 120, len(dates)),
                "pe_ttm": np.linspace(10, 20, len(dates)),
                "pb_lf": np.linspace(1, 2, len(dates)),
                "ps_ttm": np.linspace(2, 3, len(dates)),
                "dividend_yield_ttm": np.linspace(0.04, 0.02, len(dates)),
            }
        )
        config = AnalyticsConfig(min_percentile_observations=20)
        first = add_features(base.iloc[:60], config)
        second = add_features(base, config).iloc[:60]
        pd.testing.assert_series_equal(
            first["pe_ttm_percentile_10y"],
            second["pe_ttm_percentile_10y"],
            check_names=False,
        )

    def test_monthly_valuation_is_counted_once_per_month(self):
        months = pd.date_range("2020-01-01", periods=72, freq="MS")
        observation_ids = np.repeat(months.strftime("%Y-%m-%d"), 20)
        dates = pd.bdate_range("2020-01-01", periods=len(observation_ids))
        monthly_pe = np.repeat(np.linspace(10.0, 30.0, len(months)), 20)
        frame = pd.DataFrame(
            {
                "trade_date": dates,
                "valuation_as_of_date": observation_ids,
                "total_return_close": np.linspace(100, 180, len(dates)),
                "pe_ttm": monthly_pe,
                "pb_lf": np.nan,
                "ps_ttm": np.nan,
                "dividend_yield_ttm": np.nan,
            }
        )
        result = add_features(frame, AnalyticsConfig(min_percentile_observations=20))
        current = result.iloc[-1]
        self.assertEqual(current["valuation_observation_frequency"], "monthly")
        self.assertEqual(current["pe_ttm_observations_10y"], 72)
        self.assertAlmostEqual(current["pe_ttm_percentile_10y"], 1.0)

    def test_disconnected_stub_is_removed_before_features(self):
        dates = pd.to_datetime(["2006-07-30"] + list(pd.bdate_range("2020-01-02", periods=140)))
        values = np.linspace(100.0, 130.0, len(dates))
        frame = pd.DataFrame(
            {
                "trade_date": dates,
                "total_return_close": values,
                "pe_ttm": 20.0,
                "pb_lf": np.nan,
                "ps_ttm": np.nan,
                "dividend_yield_ttm": np.nan,
            }
        )
        result = add_features(frame, AnalyticsConfig(min_percentile_observations=20))
        self.assertEqual(result["trade_date"].min(), pd.Timestamp("2020-01-02"))
        self.assertEqual(int(result.iloc[-1]["dropped_disconnected_rows"]), 1)

    def test_only_material_drawdown_starts_a_new_episode(self):
        dates = pd.bdate_range("2020-01-02", periods=8)
        values = [100.0, 99.0, 98.0, 96.0, 94.0, 97.0, 100.0, 101.0]
        frame = pd.DataFrame(
            {
                "trade_date": dates,
                "total_return_close": values,
                "pe_ttm": 20.0,
                "pb_lf": np.nan,
                "ps_ttm": np.nan,
                "dividend_yield_ttm": np.nan,
            }
        )
        result = add_features(frame, AnalyticsConfig(min_percentile_observations=1))
        self.assertTrue(result.loc[1, "drawdown_episode_id"].startswith("near-high-"))
        self.assertTrue(result.loc[4, "drawdown_episode_id"].startswith("drawdown-"))
        self.assertTrue(result.loc[6, "drawdown_episode_id"].startswith("near-high-"))


class SurvivalTests(unittest.TestCase):
    def test_recovery_and_record_are_distinct(self):
        values = np.array([100.0, 90.0, 99.0, 100.0, 101.0])
        config = AnalyticsConfig(confirmed_high_epsilon=0.0, confirmed_high_days=1)
        self.assertEqual(_event_duration(values, 1, 100.0, "recovery", config), (2, True))
        self.assertEqual(_event_duration(values, 1, 100.0, "confirmed_high", config), (3, True))

    def test_confirmation_days_must_both_clear_epsilon_threshold(self):
        values = np.array([100.0, 100.6, 100.1, 100.6, 100.6])
        config = AnalyticsConfig(confirmed_high_epsilon=0.005, confirmed_high_days=2)
        self.assertEqual(_event_duration(values, 0, 100.0, "confirmed_high", config), (3, True))

    def test_right_censored_sample_is_kept(self):
        records = pd.DataFrame(
            {"duration": [5, 10, 20], "event_observed": [True, False, False]}
        )
        times, survival = kaplan_meier(records)
        self.assertEqual(times.tolist(), [5])
        self.assertAlmostEqual(survival[-1], 2.0 / 3.0)

    def test_long_episode_does_not_receive_more_total_weight(self):
        records = pd.DataFrame(
            {
                "duration": [5, 10, 20, 5],
                "event_observed": [True, False, False, False],
                "episode_id": ["long", "long", "long", "short"],
            }
        )
        times, survival = kaplan_meier(records)
        self.assertEqual(times.tolist(), [5])
        # Long episode has total weight 1 and contributes only 1/3 at day 5;
        # short episode also has total weight 1. Survival is 1 - (1/3)/2.
        self.assertAlmostEqual(survival[-1], 5.0 / 6.0)

    def test_trend_requires_direction_and_persistence(self):
        self.assertEqual(trend_bucket(0.03, 0.08, 0.8), "persistent_up")
        self.assertEqual(trend_bucket(-0.03, -0.08, 0.2), "persistent_down")
        self.assertEqual(trend_bucket(0.03, -0.02, 0.4), "rebound_or_mixed_up")

    def test_sparse_state_never_falls_back_to_unconditional_history(self):
        landmarks = pd.DataFrame(
            {
                "drawdown_bucket": ["over_30pct"] * 3 + ["0_to_5pct"] * 40,
                "valuation_bucket": ["q2"] * 43,
                "underwater_bucket": ["over_12m"] * 3 + ["0_to_1m"] * 40,
                "trend_bucket": ["persistent_up"] * 43,
                "episode_id": ["deep-%d" % i for i in range(3)] + ["high-%d" % i for i in range(40)],
            }
        )
        current = pd.Series(
            {
                "drawdown_from_ath": -0.45,
                "valuation_score": 25.0,
                "underwater_days": 400,
                "return_20d": 0.03,
                "return_60d": 0.08,
                "trend_positive_share_20d": 0.8,
            }
        )
        cohort, level = _select_cohort(
            landmarks,
            current,
            AnalyticsConfig(min_landmark_observations=10, min_independent_episodes=8),
        )
        self.assertEqual(level, "drawdown")
        self.assertEqual(len(cohort), 3)

    def test_exploratory_fallback_stays_in_same_drawdown_bucket(self):
        landmarks = pd.DataFrame(
            {
                "drawdown_bucket": ["10_to_20pct"] * 15 + ["0_to_5pct"] * 40,
                "valuation_bucket": ["q2"] * 55,
                "underwater_bucket": ["3_to_6m"] * 15 + ["0_to_1m"] * 40,
                "trend_bucket": ["persistent_down"] * 15 + ["persistent_up"] * 40,
                "episode_id": (["down-%d" % (i % 3) for i in range(15)] + ["high-%d" % i for i in range(40)]),
            }
        )
        current = pd.Series(
            {
                "drawdown_from_ath": -0.15,
                "valuation_score": 25.0,
                "underwater_days": 100,
                "return_20d": -0.03,
                "return_60d": -0.08,
                "trend_positive_share_20d": 0.2,
            }
        )
        cohort, level = _select_cohort(landmarks, current, AnalyticsConfig())
        self.assertEqual(level, "drawdown_exploratory")
        self.assertEqual(set(cohort["drawdown_bucket"]), {"10_to_20pct"})

    def test_forward_return_is_mature_only_and_episode_balanced(self):
        records = pd.DataFrame(
            {
                "forward_return_6m": [0.0, 0.0, 0.0, 1.0, np.nan],
                "episode_id": ["long", "long", "long", "short", "unfinished"],
            }
        )
        summary = _forward_return_summary(
            records,
            AnalyticsConfig(min_landmark_observations=1, min_independent_episodes=1),
            "drawdown",
        )
        self.assertEqual(summary["observation_count"], 4)
        self.assertAlmostEqual(summary["weighted_mean"], 0.5)
        self.assertAlmostEqual(summary["positive_probability"], 0.5)

    def test_pooled_fallback_is_explicitly_labeled_and_year_clustered(self):
        dates = pd.bdate_range("2015-01-02", periods=1800)
        frames = []
        config = AnalyticsConfig(
            min_percentile_observations=40,
            min_landmark_observations=6,
            min_independent_episodes=2,
            min_exploratory_landmarks=6,
            min_exploratory_episodes=2,
            bootstrap_iterations=0,
        )
        for phase in [0.0, 1.2]:
            x = np.arange(len(dates), dtype=float)
            values = 100.0 * np.exp(0.0002 * x + 0.12 * np.sin(x / 80.0 + phase))
            raw = pd.DataFrame(
                {
                    "trade_date": dates,
                    "total_return_close": values,
                    "pe_ttm": 20.0 + np.sin(x / 100.0),
                    "pb_lf": np.nan,
                    "ps_ttm": np.nan,
                    "dividend_yield_ttm": np.nan,
                }
            )
            frames.append(add_features(raw, config))
        result = estimate_pooled_time_to_high(frames, frames[0], "confirmed_high", config)
        self.assertEqual(result["estimation_scope"], "pooled_market_year_cluster")
        self.assertEqual(result["pooled_index_count"], 2)
        self.assertEqual(result["pool_cluster_definition"], "calendar_year_across_market_family")


class EndToEndTests(unittest.TestCase):
    @staticmethod
    def _demo_frame() -> pd.DataFrame:
        dates = pd.bdate_range("2012-01-02", periods=2200)
        x = np.arange(len(dates), dtype=float)
        total_return = 100.0 * np.exp(0.00022 * x + 0.14 * np.sin(x / 85.0))
        price = total_return * (1.0 - 0.00003 * x / len(dates))
        return pd.DataFrame(
            {
                "trade_date": dates.strftime("%Y-%m-%d"),
                "index_id": "CN_TEST_SECTOR",
                "market": "CN",
                "sector": "测试行业",
                "close": price,
                "total_return_close": total_return,
                "pe_ttm": 18.0 + 4.0 * np.sin(x / 120.0),
                "pb_lf": 2.0 + 0.3 * np.sin(x / 150.0),
                "ps_ttm": 2.5 + 0.4 * np.sin(x / 130.0),
                "dividend_yield_ttm": 0.025 - 0.004 * np.sin(x / 120.0),
                "profitable_weight": 0.92,
                "top10_weight": 0.48,
                "methodology_id": "demo-v1",
                "source": "test",
                "revision_no": 1,
            }
        )

    def test_update_is_idempotent_and_report_is_valid_json(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            csv_path = root / "input.csv"
            self._demo_frame().to_csv(csv_path, index=False)
            config = AnalyticsConfig(
                min_percentile_observations=60,
                min_landmark_observations=12,
                min_independent_episodes=2,
                bootstrap_iterations=10,
            )
            service = IndexValuationService(str(root / "valuation.sqlite"), config=config)
            first_batch = service.update_from_csv(str(csv_path))
            second_batch = service.update_from_csv(str(csv_path))
            self.assertEqual(first_batch, second_batch)
            with service.store.connect() as connection:
                batch = connection.execute(
                    "SELECT archive_file, archive_sha256, build_id FROM ingestion_batch"
                ).fetchone()
            self.assertTrue(Path(batch["archive_file"]).exists())
            self.assertEqual(len(batch["archive_sha256"]), 64)
            self.assertTrue(batch["build_id"])
            reports = service.build_reports(output_directory=str(root / "reports"))
            self.assertEqual(len(reports), 1)
            self.assertEqual(reports[0]["metadata"]["sector_count"], 1)
            json_path = Path(reports[0]["output_files"]["json"])
            payload = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["sectors"][0]["sector"], "测试行业")
            self.assertIsNotNone(payload["sectors"][0]["valuation"]["valuation_score"])
            self.assertEqual(
                payload["metadata"]["decision_readiness"],
                "research_only_not_as_known_backtest",
            )
            self.assertEqual(payload["metadata"]["pit_quality"], "research_backfill_only")
            self.assertIn("data_vintage", payload["sectors"][0])
            self.assertIn("walk_forward", payload["sectors"][0]["model_diagnostics"])
            self.assertIn("robust_forecast_6m", payload["sectors"][0])

    def test_rejects_percentage_instead_of_decimal(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.csv"
            frame = self._demo_frame().iloc[:2].copy()
            frame["dividend_yield_ttm"] = 3.0
            frame.to_csv(path, index=False)
            store = SQLiteStore(str(Path(directory) / "db.sqlite"))
            with self.assertRaises(ValidationError):
                store.ingest_csv(str(path))

    def test_reingested_latest_revision_does_not_grow_database(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = SQLiteStore(str(root / "db.sqlite"))
            original = self._demo_frame().iloc[:3].copy()
            original.to_csv(root / "first.csv", index=False)
            store.ingest_csv(str(root / "first.csv"))

            revised = original.copy()
            revised.loc[revised.index[-1], "pe_ttm"] = 99.0
            revised["ignored_vendor_note"] = "revision"
            revised.to_csv(root / "second.csv", index=False)
            store.ingest_csv(str(root / "second.csv"))

            repeated = revised.copy()
            repeated["ignored_vendor_note"] = "same values, different file checksum"
            repeated.to_csv(root / "third.csv", index=False)
            store.ingest_csv(str(root / "third.csv"))

            with store.connect() as connection:
                rows = connection.execute(
                    "SELECT trade_date, COUNT(*) AS count FROM daily_metric_revision GROUP BY trade_date ORDER BY trade_date"
                ).fetchall()
            self.assertEqual([row["count"] for row in rows], [1, 1, 2])
            latest = store.load_latest()
            self.assertEqual(float(latest.iloc[-1]["pe_ttm"]), 99.0)

    def test_retrieval_mode_and_timestamp_do_not_create_economic_revision(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = SQLiteStore(str(root / "db.sqlite"))
            first = self._demo_frame().iloc[:1].copy()
            first["observed_at"] = "2026-09-13T00:00:00+00:00"
            first["known_at"] = first["observed_at"]
            first["data_vintage_id"] = "us-first"
            first["vintage_quality"] = "backfilled_latest"
            first["collection_mode"] = "live_provider"
            first.to_csv(root / "first.csv", index=False)
            store.ingest_csv(str(root / "first.csv"))

            repeated = first.copy()
            repeated["source"] = "test (fresh_cache)"
            repeated["total_return_close"] = repeated["total_return_close"] + 0.00006
            repeated["observed_at"] = "2026-09-13T12:00:00+00:00"
            repeated["known_at"] = repeated["observed_at"]
            repeated["data_vintage_id"] = "us-second"
            repeated["vintage_quality"] = "live_observed_cached_valuation"
            repeated["collection_mode"] = "fresh_cache"
            repeated.to_csv(root / "second.csv", index=False)
            store.ingest_csv(str(root / "second.csv"))

            with store.connect() as connection:
                revisions = connection.execute(
                    "SELECT COUNT(*) FROM daily_metric_revision"
                ).fetchone()[0]
                receipts = connection.execute(
                    "SELECT COUNT(*) FROM live_observation_receipt"
                ).fetchone()[0]
            self.assertEqual(revisions, 1)
            self.assertEqual(receipts, 1)
            latest = store.load_latest()
            self.assertEqual(int(latest.iloc[0]["has_live_observation"]), 1)
            self.assertEqual(latest.iloc[0]["source"], "test")

            changed = repeated.copy()
            changed["total_return_close"] = changed["total_return_close"] + 0.02
            changed["observed_at"] = "2026-09-14T00:00:00+00:00"
            changed["known_at"] = changed["observed_at"]
            changed["data_vintage_id"] = "us-third"
            changed.to_csv(root / "third.csv", index=False)
            store.ingest_csv(str(root / "third.csv"))
            with store.connect() as connection:
                revisions = connection.execute(
                    "SELECT COUNT(*) FROM daily_metric_revision"
                ).fetchone()[0]
            self.assertEqual(revisions, 2)

    def test_as_known_loader_uses_actual_first_observation_time(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = SQLiteStore(str(root / "db.sqlite"))
            first = self._demo_frame().iloc[:1].copy()
            first["observed_at"] = "2026-01-10T00:00:00+00:00"
            first["known_at"] = first["observed_at"]
            first["data_vintage_id"] = "v1"
            first["vintage_quality"] = "backfilled_latest"
            first.to_csv(root / "first.csv", index=False)
            store.ingest_csv(str(root / "first.csv"))

            revised = first.copy()
            revised["pe_ttm"] = 99.0
            revised["observed_at"] = "2026-02-10T00:00:00+00:00"
            revised["known_at"] = revised["observed_at"]
            revised["data_vintage_id"] = "v2"
            revised.to_csv(root / "second.csv", index=False)
            store.ingest_csv(str(root / "second.csv"))

            january = store.load_as_known("2026-01-31T23:59:59+00:00")
            march = store.load_as_known("2026-03-01T00:00:00+00:00")
            self.assertEqual(float(january.iloc[0]["pe_ttm"]), 18.0)
            self.assertEqual(float(march.iloc[0]["pe_ttm"]), 99.0)

    def test_database_compaction_removes_only_consecutive_duplicate_revisions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.sqlite"
            destination = root / "compact.sqlite"
            store = SQLiteStore(str(source))
            original = self._demo_frame().iloc[:1].copy()
            original.to_csv(root / "original.csv", index=False)
            store.ingest_csv(str(root / "original.csv"))
            revised = original.copy()
            revised["pe_ttm"] = 21.0
            revised.to_csv(root / "revised.csv", index=False)
            store.ingest_csv(str(root / "revised.csv"))
            with store.connect() as connection:
                columns = [row["name"] for row in connection.execute("PRAGMA table_info(daily_metric_revision)")]
                latest = dict(connection.execute(
                    "SELECT * FROM daily_metric_revision ORDER BY revision_no DESC LIMIT 1"
                ).fetchone())
                latest["revision_no"] = 3
                latest["payload_hash"] = "legacy-hash-including-revision-number"
                connection.execute(
                    "INSERT INTO daily_metric_revision (%s) VALUES (%s)" % (
                        ",".join(columns), ",".join("?" for _ in columns)
                    ),
                    [latest[column] for column in columns],
                )
            result = compact_database(source, destination)
            self.assertEqual(result["source_rows"], 3)
            self.assertEqual(result["retained_rows"], 2)
            compact = SQLiteStore(str(destination))
            with compact.connect() as connection:
                revisions = connection.execute(
                    "SELECT revision_no, pe_ttm FROM daily_metric_revision ORDER BY revision_no"
                ).fetchall()
            self.assertEqual([(row["revision_no"], row["pe_ttm"]) for row in revisions], [(1, 18.0), (2, 21.0)])


class RobustForecastTests(unittest.TestCase):
    def test_targets_are_only_available_after_the_horizon_matures(self):
        config = AnalyticsConfig(min_percentile_observations=60)
        frame = EndToEndTests._demo_frame()
        frame["trade_date"] = pd.to_datetime(frame["trade_date"])
        features = add_features(frame, config)
        samples = _monthly_samples(features, config.forward_return_horizon)
        mature = samples.dropna(subset=["target"])
        pending = samples[samples["target"].isna()]
        self.assertTrue((mature["end_position"] < len(features)).all())
        self.assertTrue((pending["end_position"] >= len(features)).all())

    def test_robust_forecast_uses_non_overlapping_oos_origins(self):
        config = AnalyticsConfig(
            min_percentile_observations=60,
            forecast_min_training_samples=30,
            forecast_min_oos_predictions=4,
        )
        frame = EndToEndTests._demo_frame()
        frame["trade_date"] = pd.to_datetime(frame["trade_date"])
        features = add_features(frame, config)
        result = robust_forward_forecast(features, config)
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["oos_non_overlapping"])
        self.assertGreaterEqual(result["oos_prediction_count"], 4)
        self.assertIn(result["champion_model"], result["metrics"])
        self.assertEqual(
            result["prediction_interval_method"],
            "signed_non_overlapping_oos_residual_quantiles",
        )
        self.assertIn("severe_drawdown_probability", result["path_risk"])
        self.assertIn("entry_adverse_p10", result["path_risk"])
        self.assertLessEqual(result["path_risk"]["entry_adverse_p10"], 0.0)

    def test_sparse_oos_still_returns_explicit_historical_path_baseline(self):
        config = AnalyticsConfig(
            min_percentile_observations=60,
            forecast_min_training_samples=30,
            forecast_min_oos_predictions=999,
        )
        frame = EndToEndTests._demo_frame()
        frame["trade_date"] = pd.to_datetime(frame["trade_date"])
        result = robust_forward_forecast(add_features(frame, config), config)
        self.assertEqual(result["status"], "insufficient_oos_predictions")
        self.assertEqual(result["path_risk"]["status"], "ok")
        self.assertEqual(
            result["path_risk"]["quantile_model"], "historical_baseline"
        )


if __name__ == "__main__":
    unittest.main()
