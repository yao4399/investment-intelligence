import tempfile
import json
import unittest
from pathlib import Path
from unittest import mock

from index_valuation.signals import (
    _deepseek_commentary,
    _evaluate,
    _rank_opportunity,
    _required_recovery,
    _signal_transitions,
    generate_signal_digest,
)
from index_valuation.cn_regime import assess_cn_drawdown_regime
from index_valuation.config import AnalyticsConfig


def _item(confidence="medium", median=0.10):
    item = {
        "index_id": "TEST",
        "sector": "测试指数",
        "market": "US",
        "trade_date": "2026-08-07",
        "quality_status": "ok",
        "data_vintage": {
            "pit_quality": "strict_provider_point_in_time",
            "pit_confidence": "high",
            "latest_observed_at": "2026-08-08T00:00:00+00:00",
            "live_or_provider_pit_coverage_pct": 100.0,
        },
        "valuation": {"valuation_label": "适中", "valuation_score": 50},
        "position": {
            "drawdown_from_ath": -0.02,
            "trend_state": "persistent_up",
            "volatility_60d": 0.15,
        },
        "time_to_high": {
            "confirmed_high": {
                "confidence_grade": confidence,
                "estimation_scope": "own_index_history",
                "episode_count": 25,
                "probabilities": {"252": 0.70},
                "forward_return_6m": {
                    "status": "ok",
                    "median": median,
                    "p25": 0.02,
                    "p75": 0.16,
                    "positive_probability": 0.78,
                    "median_95ci": [0.03, 0.14],
                },
            }
        },
        "model_diagnostics": {
            "predictive_validity": "positive_pseudo_walk_forward_research_only",
            "window_sensitivity": {"stability_grade": "high"},
            "walk_forward": {
                "prediction_count": 12,
                "brier_skill_vs_unconditional": 0.12,
            },
        },
    }
    item["robust_forecast_6m"] = {
        "status": "ok",
        "expected_return": median,
        "positive_probability": 0.78,
        "prediction_interval_80": [0.02, 0.16],
        "prediction_interval_95": [-0.05, 0.22],
        "champion_model": "continuous_analog",
        "challenger_accepted": True,
        "oos_prediction_count": 20,
        "probability_brier_skill": 0.12,
        "metrics": {"continuous_analog": {"direction_accuracy": 0.70}},
        "path_risk": {
            "status": "ok",
            "entry_adverse_p10": -0.10,
            "peak_to_trough_p10": -0.12,
            "severe_drawdown_probability": 0.20,
            "quantile_model": "continuous_analog",
            "probability_model": "continuous_analog",
            "probability_model_accepted": True,
            "quantile_model_accepted": True,
            "training_samples": 180,
            "training_episodes": 25,
        },
    }
    return item


def _metadata(market, report_date):
    config = AnalyticsConfig()
    return {
        "market": market,
        "report_date": report_date,
        "feature_version": config.feature_version,
        "event_definition_version": config.event_definition_version,
        "model_version": config.model_version,
    }


class SignalTests(unittest.TestCase):
    def test_evening_failed_market_is_visible_but_excluded_before_ranking(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reports = root / "reports"
            output = root / "output"
            reports.mkdir()
            for market, suffix, date in (("US", "us", "2026-10-07"),
                                         ("CN", "cn", "2026-09-30"),
                                         ("CN_BROAD", "cn_broad", "2026-10-08")):
                item = _item()
                item["market"] = market
                item["index_id"] = market + "_TEST"
                item["sector"] = market + "测试"
                (reports / (date + "_" + suffix + ".json")).write_text(
                    json.dumps({"metadata": _metadata(market, date), "sectors": [item]}),
                    encoding="utf-8")
            manifest = root / "collection.json"
            manifest.write_text(json.dumps({"delivery_slot": "evening", "markets": {
                "US": {"status": "updated", "trade_date": "2026-10-07"},
                "CN": {"status": "failed_previous_data", "trade_date": "2026-09-30"},
                "CN_BROAD": {"status": "updated", "trade_date": "2026-10-08"},
            }}), encoding="utf-8")
            generate_signal_digest(str(reports), str(output), scope="ALL",
                                   collection_status_path=str(manifest))
            digest = json.loads((output / "latest_signals.json").read_text())
            self.assertEqual(set(digest["included_markets"]), {"US", "CN_BROAD"})
            self.assertNotIn("CN", [item["market"] for item in digest["top_opportunities"]])
            self.assertEqual(digest["market_collection_status"]["CN"]["status"],
                             "failed_previous_data")
            self.assertEqual(digest["excluded_stale_reports"][0]["market"], "CN")
            self.assertEqual(digest["market_freshness_gate_version"], "market-current-batch-v1")

    def test_morning_previous_close_only_uses_latest_available_cn_date(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reports = root / "reports"
            output = root / "output"
            reports.mkdir()
            for market, suffix, date in (("US", "us", "2026-10-08"),
                                         ("CN", "cn", "2026-09-30"),
                                         ("CN_BROAD", "cn_broad", "2026-10-08")):
                item = _item()
                item["market"] = market
                item["index_id"] = market + "_TEST"
                (reports / (date + "_" + suffix + ".json")).write_text(
                    json.dumps({"metadata": _metadata(market, date), "sectors": [item]}),
                    encoding="utf-8")
            manifest = root / "collection.json"
            manifest.write_text(json.dumps({"delivery_slot": "morning", "markets": {
                "US": {"status": "updated", "trade_date": "2026-10-08"},
                "CN": {"status": "previous_close_market_not_open", "trade_date": "2026-09-30"},
                "CN_BROAD": {"status": "previous_close_market_not_open", "trade_date": "2026-10-08"},
            }}), encoding="utf-8")
            generate_signal_digest(str(reports), str(output), scope="MORNING",
                                   collection_status_path=str(manifest))
            digest = json.loads((output / "latest_signals_morning.json").read_text())
            self.assertEqual(set(digest["included_markets"]), {"US", "CN_BROAD"})
            self.assertNotIn("CN", [item["market"] for item in digest["top_opportunities"]])

    def test_us_scope_excludes_cn_and_writes_distinct_morning_digest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reports = root / "reports"
            output = root / "output"
            reports.mkdir()
            us_item = _item()
            us_item["index_id"] = "US_TEST"
            us_item["sector"] = "美股测试"
            cn_item = _item()
            cn_item["index_id"] = "CN_TEST"
            cn_item["sector"] = "A股测试"
            cn_item["market"] = "CN"
            (reports / "2026-08-12_us.json").write_text(
                __import__("json").dumps(
                    {"metadata": _metadata("US", "2026-08-12"), "sectors": [us_item]},
                    ensure_ascii=False,
                ), encoding="utf-8"
            )
            (reports / "2026-08-13_cn.json").write_text(
                __import__("json").dumps(
                    {"metadata": _metadata("CN", "2026-08-13"), "sectors": [cn_item]},
                    ensure_ascii=False,
                ), encoding="utf-8"
            )
            generate_signal_digest(str(reports), str(output), scope="US")
            digest = __import__("json").loads(
                (output / "latest_signals_morning.json").read_text(encoding="utf-8")
            )
            self.assertEqual(digest["delivery_scope"], "US")
            self.assertEqual(digest["scope_label"], "美股早间版")
            self.assertEqual(digest["included_markets"], ["US"])
            self.assertEqual(digest["report_date"], "2026-08-12")
            self.assertEqual([x["market"] for x in digest["top_opportunities"]], ["US"])
            self.assertFalse((output / "latest_signals.json").exists())

    def test_morning_scope_includes_both_markets_and_cross_market_top(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reports = root / "reports"
            output = root / "output"
            reports.mkdir()
            sectors = []
            for index in range(6):
                item = _item(confidence="high", median=0.20 - index * 0.01)
                item["index_id"] = "US_%d" % index
                item["sector"] = "美股%d" % index
                sectors.append(item)
            cn_item = _item(confidence="medium", median=0.06)
            cn_item["index_id"] = "CN_TEST"
            cn_item["sector"] = "A股测试"
            cn_item["market"] = "CN"
            (reports / "2026-08-17_us.json").write_text(
                __import__("json").dumps(
                    {"metadata": _metadata("US", "2026-08-17"), "sectors": sectors},
                    ensure_ascii=False,
                ), encoding="utf-8"
            )
            (reports / "2026-08-17_cn.json").write_text(
                __import__("json").dumps(
                    {"metadata": _metadata("CN", "2026-08-17"), "sectors": [cn_item]},
                    ensure_ascii=False,
                ), encoding="utf-8"
            )
            generate_signal_digest(str(reports), str(output), scope="MORNING")
            digest = __import__("json").loads(
                (output / "latest_signals_morning.json").read_text(encoding="utf-8")
            )
            markets = [item["market"] for item in digest["top_opportunities"]]
            self.assertEqual(digest["delivery_scope"], "MORNING")
            self.assertEqual(digest["scope_label"], "中美市场早间版")
            self.assertIn("US", markets)
            self.assertIn("CN", markets)
            self.assertEqual(len(markets), 5)

    def test_incompatible_market_report_is_excluded_from_ranking(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reports = root / "reports"
            output = root / "output"
            reports.mkdir()
            (reports / "2026-08-17_us.json").write_text(
                __import__("json").dumps(
                    {
                        "metadata": _metadata("US", "2026-08-17"),
                        "sectors": [_item(confidence="high")],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            bad_metadata = _metadata("CN", "2026-08-17")
            bad_metadata["model_version"] = "obsolete-model"
            cn_item = _item(confidence="high")
            cn_item["market"] = "CN"
            cn_item["index_id"] = "CN_TEST"
            (reports / "2026-08-17_cn.json").write_text(
                __import__("json").dumps(
                    {"metadata": bad_metadata, "sectors": [cn_item]},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            generate_signal_digest(str(reports), str(output), scope="ALL")
            digest = __import__("json").loads(
                (output / "latest_signals.json").read_text(encoding="utf-8")
            )
            self.assertEqual(digest["included_markets"], ["US"])
            self.assertEqual(
                digest["excluded_incompatible_reports"][0]["market"], "CN"
            )

    def test_cn_deep_drawdown_penalty_only_while_trend_is_unresolved(self):
        recovery = {
            "status": "ok",
            "probabilities": {"126": 0.20},
            "confidence_grade": "low",
            "episode_count": 6,
        }
        falling = assess_cn_drawdown_regime(
            "CN", -0.25, "persistent_down", recovery, AnalyticsConfig()
        )
        rising = assess_cn_drawdown_regime(
            "CN", -0.25, "persistent_up", recovery, AnalyticsConfig()
        )
        self.assertEqual(falling["status"], "active")
        self.assertLess(falling["recommendation_risk_factor"], 0.70)
        self.assertEqual(rising["recommendation_risk_factor"], 1.0)

    def test_cn_overlay_does_not_apply_to_us_or_shallow_drawdown(self):
        empty = {}
        us = assess_cn_drawdown_regime(
            "US", -0.30, "persistent_down", empty, AnalyticsConfig()
        )
        shallow = assess_cn_drawdown_regime(
            "CN", -0.10, "persistent_down", empty, AnalyticsConfig()
        )
        self.assertEqual(us["status"], "not_applicable")
        self.assertEqual(shallow["status"], "inactive")
        self.assertEqual(us["recommendation_risk_factor"], 1.0)

    def test_rank_uses_cn_unresolved_recovery_overlay(self):
        baseline = _item(confidence="high", median=0.12)
        china = _item(confidence="high", median=0.12)
        china["market"] = "CN"
        china["cn_drawdown_regime"] = {
            "status": "active",
            "label": "深回撤修复期",
            "trend_resolution": "unresolved_down_or_range",
            "recovery_6m_probability": 0.20,
            "recommendation_risk_factor": 0.60,
        }
        china["position"]["trend_state"] = "persistent_down"
        ranked = _rank_opportunity(china)
        self.assertLess(ranked["opportunity_score"], _rank_opportunity(baseline)["opportunity_score"])
        self.assertEqual(ranked["cn_drawdown_regime_factor"], 0.60)
        self.assertIn("趋势未修复", "；".join(ranked["risks"]))

    def test_drawdown_recovery_is_asymmetric(self):
        self.assertAlmostEqual(_required_recovery(-0.20), 0.25)
        self.assertAlmostEqual(_required_recovery(-0.40), 2.0 / 3.0)
        self.assertAlmostEqual(_required_recovery(-0.50), 1.0)

    def test_path_drawdown_is_used_even_when_terminal_forecast_recovers(self):
        item = _item(confidence="high", median=0.12)
        item["robust_forecast_6m"] = {
            "status": "ok",
            "expected_return": 0.12,
            "positive_probability": 0.75,
            "prediction_interval_80": [-0.03, 0.22],
            "prediction_interval_95": [-0.08, 0.30],
            "champion_model": "historical_median",
            "challenger_accepted": False,
            "oos_prediction_count": 18,
            "metrics": {"historical_median": {"direction_accuracy": 0.60}},
            "path_risk": {
                "entry_adverse_p10": -0.25,
                "severe_drawdown_probability": 0.40,
                "quantile_model": "historical_baseline",
            },
        }
        ranked = _rank_opportunity(item)
        self.assertEqual(ranked["stress_drawdown_pct"], -25.0)
        self.assertEqual(ranked["path_adverse_p10_pct"], -25.0)
        self.assertEqual(ranked["severe_path_drawdown_probability_pct"], 40.0)
        self.assertIn("跌超10%", "；".join(ranked["risks"]))

    def test_backfilled_history_cannot_enter_configurable_tier(self):
        item = _item(confidence="high", median=0.14)
        item["data_vintage"] = {
            "pit_quality": "live_vintage_accumulating_backfilled_history",
            "pit_confidence": "low",
            "live_or_provider_pit_coverage_pct": 0.5,
        }
        ranked = _rank_opportunity(item)
        evaluated = _evaluate(item)
        self.assertNotEqual(ranked["capital_growth_tier"], "core_candidate")
        self.assertLess(ranked["pit_factor"], 1.0)
        self.assertIn("尚未通过真实PIT/影子期验证", evaluated["failed_gates"])

    def test_deepseek_commentary_reuses_weibo_client_and_cache(self):
        digest = {
            "report_date": "2026-08-07",
            "top_opportunities": [_rank_opportunity(_item())],
            "new_strong_attention": [],
            "invalidated_signals": [],
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "deepseek.json"
            config.write_text(
                '{"enabled":true,"api_key":"test","model":"deepseek-flash"}',
                encoding="utf-8",
            )
            commentary = (
                "测试指数：中等置信度，这是完整的稳健增长观察解读，明确说明收益、压力回撤和主要风险。"
                "该内容仅用于研究排序，不构成买入指令；必须持续关注预测区间与回撤风险。" * 4
            )
            with mock.patch("weibo_archive.call_deepseek_text", return_value=commentary) as call:
                first = _deepseek_commentary(digest, root, str(config))
                second = _deepseek_commentary(digest, root, str(config))
            self.assertEqual(first["model"], "deepseek-flash")
            self.assertEqual(first["cache"], "miss")
            self.assertEqual(second["cache"], "hit")
            self.assertEqual(call.call_count, 1)

    def test_opportunity_rank_balances_return_and_evidence(self):
        strong = _rank_opportunity(_item())
        weak_item = _item()
        weak_item["position"]["trend_state"] = "persistent_down"
        weak_item["model_diagnostics"]["walk_forward"]["brier_skill_vs_unconditional"] = -0.2
        weak = _rank_opportunity(weak_item)
        self.assertGreater(strong["opportunity_score"], weak["opportunity_score"])
        self.assertIn("短期趋势未向上", weak["risks"])

    def test_deepseek_commentary_rejects_incomplete_or_reordered_output(self):
        first = _rank_opportunity(_item())
        second_item = _item()
        second_item["index_id"] = "TEST2"
        second_item["sector"] = "第二指数"
        second = _rank_opportunity(second_item)
        digest = {
            "report_date": "2026-08-07",
            "top_opportunities": [first, second],
            "new_strong_attention": [],
            "invalidated_signals": [],
        }
        reordered = ("第二指数风险说明完整；测试指数机会说明完整。" * 20)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "deepseek.json"
            config.write_text(
                '{"enabled":true,"api_key":"test","model":"deepseek-flash"}',
                encoding="utf-8",
            )
            with mock.patch("weibo_archive.call_deepseek_text", return_value=reordered):
                result = _deepseek_commentary(digest, root, str(config))
        self.assertEqual(result["status"], "call_incomplete")

    def test_deepseek_commentary_rejects_wrong_confidence_label(self):
        high = _rank_opportunity(_item(confidence="high"))
        medium_item = _item(confidence="medium")
        medium_item["index_id"] = "TEST2"
        medium_item["sector"] = "第二指数"
        medium = _rank_opportunity(medium_item)
        digest = {
            "report_date": "2026-08-07",
            "scope_label": "美股早间版",
            "included_markets": ["US"],
            "top_opportunities": [high, medium],
            "new_strong_attention": [],
            "invalidated_signals": [],
        }
        wrong = (
            "测试指数：高置信度，完整说明机会和风险。" * 8
            + "第二指数：低置信度，完整说明机会和风险。" * 8
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "deepseek.json"
            config.write_text(
                '{"enabled":true,"api_key":"test","model":"deepseek-flash"}',
                encoding="utf-8",
            )
            with mock.patch("weibo_archive.call_deepseek_text", return_value=wrong):
                result = _deepseek_commentary(digest, root, str(config))
        self.assertEqual(result["status"], "call_incomplete")

    def test_deepseek_us_morning_commentary_rejects_cn_reference(self):
        high = _rank_opportunity(_item(confidence="high"))
        digest = {
            "report_date": "2026-08-07",
            "scope_label": "美股早间版",
            "included_markets": ["US"],
            "top_opportunities": [high],
            "new_strong_attention": [],
            "invalidated_signals": [],
        }
        mixed_scope = (
            "测试指数：高置信度，短期趋势与下行情景共同支持观察，风险仍需关注。"
            "本次不包含A股，仅讨论输入市场。" * 8
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "deepseek.json"
            config.write_text(
                '{"enabled":true,"api_key":"test","model":"deepseek-flash"}',
                encoding="utf-8",
            )
            with mock.patch("weibo_archive.call_deepseek_text", return_value=mixed_scope):
                result = _deepseek_commentary(digest, root, str(config))
        self.assertEqual(result["status"], "call_incomplete")

    def test_low_confidence_is_materially_penalized(self):
        high = _rank_opportunity(_item(confidence="high", median=0.20))
        low = _rank_opportunity(_item(confidence="low", median=0.20))
        self.assertLess(low["opportunity_score"], high["opportunity_score"] * 0.55)
        self.assertEqual(low["ranking_confidence"], "low")
        self.assertIn("只能作为弹性观察", low["risks"][0])
        self.assertEqual(low["capital_growth_tier"], "observe_only")

    def test_only_stable_high_evidence_item_enters_core_candidate_tier(self):
        core = _rank_opportunity(_item(confidence="high", median=0.12))
        self.assertEqual(core["capital_growth_tier"], "core_candidate")
        weakening = _item(confidence="high", median=0.12)
        weakening["position"]["trend_state"] = "weakening_or_mixed_down"
        self.assertNotEqual(
            _rank_opportunity(weakening)["capital_growth_tier"], "core_candidate"
        )

    def test_segmented_high_volatility_china_is_not_promoted_by_upside_alone(self):
        stable = _item(confidence="medium", median=0.10)
        speculative = _item(confidence="low", median=0.40)
        speculative["market"] = "CN"
        speculative["quality_status"] = "segmented_history"
        speculative["position"]["volatility_60d"] = 0.45
        speculative["time_to_high"]["confirmed_high"]["episode_count"] = 5
        stable_rank = _rank_opportunity(stable)
        speculative_rank = _rank_opportunity(speculative)
        self.assertLess(
            speculative_rank["opportunity_score"], stable_rank["opportunity_score"]
        )
        self.assertIn("近60日年化波动率较高", "；".join(speculative_rank["risks"]))

    def test_medium_confidence_candidate_passes_all_gates(self):
        result = _evaluate(_item())
        self.assertTrue(result["is_candidate"])
        self.assertTrue(result["is_strong_attention"])

    def test_threshold_alone_does_not_trigger_without_enough_oos_evidence(self):
        item = _item()
        item["robust_forecast_6m"]["oos_prediction_count"] = 10
        result = _evaluate(item)
        self.assertFalse(result["is_candidate"])
        self.assertFalse(result["is_strong_attention"])
        self.assertIn("综合置信度不足", result["failed_gates"][0])

    def test_low_confidence_never_enters_configurable_reference(self):
        self.assertFalse(_evaluate(_item(confidence="low", median=0.20))["is_candidate"])
        self.assertFalse(_evaluate(_item(confidence="low", median=0.40))["is_candidate"])

    def test_transitions_are_idempotent_for_same_report_date(self):
        evaluated = [_evaluate(_item())]
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            first = _signal_transitions("2026-08-07", evaluated, output)
            (output / "signal_state.json").write_text(
                __import__("json").dumps(first["state"], ensure_ascii=False),
                encoding="utf-8",
            )
            second = _signal_transitions("2026-08-07", evaluated, output)
            self.assertEqual(len(first["new"]), 1)
            self.assertEqual(len(second["new"]), 1)

    def test_prior_active_signal_can_be_invalidated(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            current = _evaluate(_item())
            state = {
                "last_report_date": "2026-08-06",
                "active_signals": {"TEST": current},
                "prior_active_signals": {},
            }
            (output / "signal_state.json").write_text(
                __import__("json").dumps(state, ensure_ascii=False), encoding="utf-8"
            )
            below_threshold = _evaluate(_item(median=0.05))
            result = _signal_transitions("2026-08-07", [below_threshold], output)
            self.assertEqual(len(result["invalidated"]), 1)
            self.assertIn("不再达到", result["invalidated"][0]["invalidation_reasons"][0])


if __name__ == "__main__":
    unittest.main()
