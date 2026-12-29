from __future__ import annotations

from datetime import datetime, time as dt_time, timezone
from dataclasses import replace
from typing import Dict, List, Optional, Sequence
from zoneinfo import ZoneInfo

import pandas as pd

from .peg import expected_peg, historical_peg
from .config import AnalyticsConfig
from .cn_regime import assess_cn_drawdown_regime
from .features import add_features, valuation_label
from .forecast import robust_forward_forecast
from .live_validation import live_prediction_calibration, shadow_revision_diagnostics
from .market_calendar import trading_days_behind as calendar_trading_days_behind
from .report import json_safe, write_report
from .storage import SQLiteStore, runtime_build_id
from .survival import estimate_pooled_time_to_high, estimate_time_to_high, trend_bucket
from .targets import CN_BROAD_INDICES, CSI_SECTORS, US_INDICES
from .validation import walk_forward_validate


def history_quality_status(
    freshness_days: int,
    dropped_rows: int,
    max_trimmed_stub_rows: int,
    trading_days_behind: Optional[int] = None,
) -> str:
    """Do not penalize a tiny pre-launch stub as material broken history."""
    if trading_days_behind is not None:
        if trading_days_behind > 2:
            return "stale"
    elif freshness_days > 4:
        return "stale"
    if dropped_rows > max_trimmed_stub_rows:
        return "segmented_history"
    return "ok"


def data_vintage_summary(
    index_frame: pd.DataFrame,
    shadow_validation: Optional[dict] = None,
    live_calibration: Optional[dict] = None,
) -> dict:
    """Describe evidence timing separately from history continuity."""
    qualities = index_frame.get(
        "vintage_quality",
        pd.Series("legacy_backfill_unknown", index=index_frame.index),
    ).fillna("legacy_backfill_unknown")
    has_live = index_frame.get(
        "has_live_observation", pd.Series(0, index=index_frame.index)
    ).fillna(0).astype(bool)
    provider_pit = qualities.eq("provider_point_in_time")
    strict_points = has_live | provider_pit | qualities.str.startswith("live_observed")
    point_count = int(len(index_frame))
    strict_count = int(strict_points.sum())
    provider_pit_count = int(provider_pit.sum())
    latest = index_frame.iloc[-1]
    if point_count and provider_pit_count == point_count:
        pit_quality = "strict_provider_point_in_time"
        confidence = "high"
        decision_readiness = "strict_pit_history_available"
    elif (
        strict_count > 0
        and (shadow_validation or {}).get("status") == "validated"
        and bool((live_calibration or {}).get("model_upgrade_allowed"))
    ):
        pit_quality = "live_shadow_validated"
        confidence = "medium"
        decision_readiness = "live_shadow_and_forecast_validated"
    elif strict_count > 0:
        pit_quality = "live_vintage_accumulating_backfilled_history"
        confidence = "low"
        decision_readiness = "research_only_until_live_shadow_validation"
    else:
        pit_quality = "research_backfill_only"
        confidence = "low"
        decision_readiness = "research_only_not_as_known_backtest"
    observed_values = pd.to_datetime(
        index_frame.get("first_observed_at"), errors="coerce", utc=True
    )
    last_live = latest.get("last_live_observed_at")
    latest_observed = (
        last_live if last_live is not None and pd.notna(last_live)
        else latest.get("first_observed_at")
    )
    return {
        "pit_quality": pit_quality,
        "pit_confidence": confidence,
        "decision_readiness": decision_readiness,
        "point_count": point_count,
        "live_or_provider_pit_point_count": strict_count,
        "live_or_provider_pit_coverage_pct": (
            round(100.0 * strict_count / point_count, 4) if point_count else 0.0
        ),
        "provider_pit_point_count": provider_pit_count,
        "latest_vintage_quality": (
            latest.get("latest_live_vintage_quality")
            if pd.notna(latest.get("latest_live_vintage_quality"))
            else latest.get("vintage_quality")
        ),
        "latest_data_vintage_id": (
            latest.get("latest_live_data_vintage_id")
            if pd.notna(latest.get("latest_live_data_vintage_id"))
            else latest.get("data_vintage_id")
        ),
        "latest_observed_at": latest_observed,
        "as_known_history_available_from": (
            None if observed_values.isna().all() else observed_values.min().isoformat()
        ),
        "shadow_validation": shadow_validation or {"status": "not_evaluated"},
        "live_prediction_calibration": live_calibration or {"status": "not_evaluated"},
    }


class IndexValuationService:
    def __init__(self, database_path: str, config: Optional[AnalyticsConfig] = None):
        self.store = SQLiteStore(database_path)
        self.config = config or AnalyticsConfig()

    def update_from_csv(self, input_path: str) -> str:
        return self.store.ingest_csv(input_path)

    @staticmethod
    def _metric_percentiles(current: pd.Series, metric: str) -> dict:
        output = {}
        for suffix, label in [
            ("percentile_5y", "5y"),
            ("percentile_10y", "10y"),
            ("percentile_expanding", "expanding"),
        ]:
            value = current.get(metric + "_" + suffix)
            output[label] = None if pd.isna(value) else float(value * 100.0)
        return output

    def _window_sensitivity(
        self,
        index_frame: pd.DataFrame,
        market_date: pd.Timestamp,
        full_result: dict,
    ) -> dict:
        ten_year_frame = index_frame[
            index_frame["trade_date"] >= market_date - pd.DateOffset(years=10)
        ]
        diagnostic_config = replace(self.config, bootstrap_iterations=0)
        ten_year_result = estimate_time_to_high(
            add_features(ten_year_frame, diagnostic_config),
            "confirmed_high",
            diagnostic_config,
        )
        output = {
            "full_history_status": full_result.get("status"),
            "ten_year_status": ten_year_result.get("status"),
            "ten_year_probability_12m": ten_year_result.get("probabilities", {}).get("252"),
            "ten_year_forward_return_median": ten_year_result.get("forward_return_6m", {}).get("median"),
        }
        if full_result.get("status") != "ok" or ten_year_result.get("status") != "ok":
            output["stability_grade"] = (
                "unavailable" if full_result.get("status") == ten_year_result.get("status") else "low"
            )
            return output
        probability_difference = abs(
            full_result["probabilities"]["252"] - ten_year_result["probabilities"]["252"]
        )
        full_forward = full_result.get("forward_return_6m", {})
        ten_forward = ten_year_result.get("forward_return_6m", {})
        return_difference = None
        if full_forward.get("status") == "ok" and ten_forward.get("status") == "ok":
            return_difference = abs(full_forward["median"] - ten_forward["median"])
        largest_difference = max(
            [value for value in [probability_difference, return_difference] if value is not None]
        )
        output.update(
            {
                "probability_12m_absolute_difference": float(probability_difference),
                "forward_return_absolute_difference": return_difference,
                "stability_grade": (
                    "high" if largest_difference <= 0.10
                    else "medium" if largest_difference <= 0.20
                    else "low"
                ),
            }
        )
        return output

    @staticmethod
    def _predictive_validity(
        confirmed: dict, walk_forward: dict, live_calibration: Optional[dict] = None
    ) -> str:
        if confirmed.get("status") != "ok":
            return "unavailable"
        if walk_forward.get("status") != "ok":
            return "unvalidated"
        skill = walk_forward.get("brier_skill_vs_unconditional")
        if skill is None or skill <= 0:
            return "no_incremental_skill"
        if bool((live_calibration or {}).get("model_upgrade_allowed")):
            return "positive_live_as_known_validation"
        # Positive results still use latest-revised backfilled inputs, so they
        # remain research evidence until an as-known vintage backtest agrees.
        return "positive_pseudo_walk_forward_research_only"

    def _sector_snapshot(
        self, index_frame: pd.DataFrame, market_date: pd.Timestamp,
        freshness_reference: pd.Timestamp,
        pooled_feature_frames: Optional[List[pd.DataFrame]] = None,
        historical_research: bool = False,
        freshness_reference_at: Optional[datetime] = None,
        precomputed_features: Optional[pd.DataFrame] = None,
    ) -> dict:
        features = (
            precomputed_features
            if precomputed_features is not None
            else add_features(index_frame[index_frame["trade_date"] <= market_date], self.config)
        )
        current = features.iloc[-1]
        freshness_days = int((freshness_reference - current["trade_date"]).days)
        behind_sessions = (
            calendar_trading_days_behind(
                current["trade_date"].date(), freshness_reference_at, str(current["market"])
            )
            if freshness_reference_at is not None and not historical_research
            else None
        )
        valuation_score = current.get("valuation_score")
        valuation_score_value = None if pd.isna(valuation_score) else float(valuation_score)
        dropped_disconnected_rows = int(current.get("dropped_disconnected_rows", 0))
        quality_status = history_quality_status(
            freshness_days,
            dropped_disconnected_rows,
            self.config.max_trimmed_stub_rows_without_quality_penalty,
            trading_days_behind=behind_sessions,
        )
        time_to_high = {
            event_type: estimate_time_to_high(features, event_type, self.config)
            for event_type in ["recovery", "confirmed_high"]
        }
        confirmed = time_to_high["confirmed_high"]
        needs_pool = (
            confirmed.get("status") != "ok"
            or confirmed.get("forward_return_6m", {}).get("status") != "ok"
        )
        if needs_pool and pooled_feature_frames:
            confirmed["supplemental_pool"] = estimate_pooled_time_to_high(
                pooled_feature_frames,
                features,
                "confirmed_high",
                self.config,
            )
        window_sensitivity = self._window_sensitivity(
            index_frame[index_frame["trade_date"] <= market_date],
            market_date,
            time_to_high["confirmed_high"],
        )
        walk_forward = walk_forward_validate(
            index_frame[index_frame["trade_date"] <= market_date], self.config
        )
        robust_forecast = robust_forward_forecast(features, self.config)
        current_trend_state = trend_bucket(
            float(current.get("return_20d")),
            float(current.get("return_60d")),
            float(current.get("trend_positive_share_20d")),
        )
        cn_drawdown_regime = assess_cn_drawdown_regime(
            str(current["market"]),
            float(current["drawdown_from_ath"]),
            current_trend_state,
            time_to_high["recovery"],
            self.config,
        )
        available_metrics = [
            metric for metric in ["pe_ttm", "pb_lf", "ps_ttm", "dividend_yield_ttm"]
            if pd.notna(current.get(metric + "_percentile_10y"))
        ]
        shadow_validation = shadow_revision_diagnostics(
            self.store, str(current["index_id"]), self.config
        )
        frozen_predictions = self.store.load_live_predictions(
            str(current["index_id"]), self.config.model_version
        )
        live_calibration = {"status": "historical_research", "model_upgrade_allowed": False} if historical_research else live_prediction_calibration(
            frozen_predictions,
            index_frame[index_frame["trade_date"] <= market_date],
            self.config,
            store=self.store,
        )
        vintage = data_vintage_summary(
            index_frame[index_frame["trade_date"] <= market_date],
            shadow_validation,
            live_calibration,
        )
        snapshot = {
            "index_id": current["index_id"],
            "sector": current["sector"],
            "market": current["market"],
            "trade_date": current["trade_date"].strftime("%Y-%m-%d"),
            "freshness_days": freshness_days,
            "freshness_trading_days": behind_sessions,
            "freshness_method": "exchange_trading_sessions" if behind_sessions is not None else "calendar_days",
            "methodology_id": current["methodology_id"],
            "source": current.get("source"),
            "effective_at": current.get("effective_at"),
            "known_at": vintage.get("latest_observed_at"),
            "economic_revision_first_observed_at": current.get("first_observed_at"),
            "data_vintage": vintage,
            "valuation": {
                "expected_peg": expected_peg(current),
                "historical_peg": historical_peg(index_frame, current["trade_date"]),
                "pe_ttm": current.get("pe_ttm"),
                "pb_lf": current.get("pb_lf"),
                "ps_ttm": current.get("ps_ttm"),
                "dividend_yield_ttm": current.get("dividend_yield_ttm"),
                "earnings_yield": current.get("earnings_yield"),
                "risk_free_10y": current.get("risk_free_10y"),
                "risk_free_as_of_date": current.get("risk_free_as_of_date"),
                "risk_free_source": current.get("risk_free_source"),
                "risk_free_null_reason": current.get("risk_free_null_reason"),
                "erp": current.get("erp"),
                "erp_percentile_5y": current.get("erp_percentile_5y"),
                "erp_percentile_10y": current.get("erp_percentile_10y"),
                "erp_scoring_status": "diagnostic_only_pending_pit_validation",
                "percentiles": {
                    metric: self._metric_percentiles(current, metric)
                    for metric in ["pe_ttm", "pb_lf", "ps_ttm", "dividend_yield_ttm"]
                },
                "valuation_score": valuation_score_value,
                "valuation_label": valuation_label(valuation_score_value),
                "metric_coverage": int(current["valuation_metric_coverage"]),
                "valuation_basis": available_metrics,
                "valuation_as_of_date": current.get("valuation_as_of_date"),
                "observation_frequency": current.get("valuation_observation_frequency"),
                "observation_counts": {
                    metric: {
                        label: int(current.get("%s_observations_%s" % (metric, suffix), 0))
                        for suffix, label in [("5y", "5y"), ("10y", "10y"), ("expanding", "expanding")]
                    }
                    for metric in ["pe_ttm", "pb_lf", "ps_ttm", "dividend_yield_ttm"]
                },
                "confidence_grade": (
                    "high" if int(current["valuation_metric_coverage"]) >= 3
                    else "low" if int(current["valuation_metric_coverage"]) >= 1
                    else "unavailable"
                ),
                "profitable_weight": current.get("profitable_weight"),
                "top10_weight": current.get("top10_weight"),
            },
            "position": {
                "total_return_close": current["total_return_close"],
                "running_high": current["running_high"],
                "drawdown_from_ath": current["drawdown_from_ath"],
                "underwater_days": int(current["underwater_days"]),
                "peak_reference_date": current["peak_reference_date"],
                "ma200_gap": current.get("ma200_gap"),
                "ma60_gap": current.get("ma60_gap"),
                "return_20d": current.get("return_20d"),
                "return_60d": current.get("return_60d"),
                "trend_positive_share_20d": current.get("trend_positive_share_20d"),
                "trend_state": current_trend_state,
                "return_12m": current.get("return_12m"),
                "volatility_60d": current.get("volatility_60d"),
                "return_series_kind": current.get("return_series_kind", "total_return"),
                "series_segment_start": current.get("series_segment_start"),
                "dropped_disconnected_rows": dropped_disconnected_rows,
                "history_continuity_status": (
                    "material_disconnected_history"
                    if quality_status == "segmented_history"
                    else "trimmed_initial_stub"
                    if dropped_disconnected_rows > 0
                    else "continuous"
                ),
            },
            "time_to_high": time_to_high,
            "cn_drawdown_regime": cn_drawdown_regime,
            "model_diagnostics": {
                "window_sensitivity": window_sensitivity,
                "walk_forward": walk_forward,
                "live_shadow_validation": shadow_validation,
                "live_prediction_calibration": live_calibration,
                "predictive_validity": self._predictive_validity(
                    time_to_high["confirmed_high"], walk_forward, live_calibration
                ),
                "pit_quality": vintage["pit_quality"],
                "pit_confidence": vintage["pit_confidence"],
            },
            "robust_forecast_6m": robust_forecast,
            "quality_status": quality_status,
        }
        return json_safe(snapshot)

    def build_reports(
        self,
        as_of_date: Optional[str] = None,
        markets: Optional[Sequence[str]] = None,
        output_directory: Optional[str] = None,
        completed_through: Optional[str] = None,
        index_ids: Optional[Sequence[str]] = None,
    ) -> List[dict]:
        frame = self.store.load_latest(as_of_date=as_of_date or completed_through, markets=markets)
        if index_ids is not None:
            frame = frame[frame['index_id'].isin(index_ids)].copy()
        if frame.empty:
            raise ValueError("no data available; ingest a CSV batch first")
        available = set(frame["index_id"])
        frozen_ids = set(US_INDICES).union(CN_BROAD_INDICES)
        for code in CSI_SECTORS:
            official = "CSI_" + code
            fallback = "CSI_EW_" + code
            if official in available:
                frozen_ids.add(official)
            elif fallback in available:
                frozen_ids.add(fallback)
        if available.intersection(frozen_ids):
            frame = frame[frame["index_id"].isin(frozen_ids)].copy()
        reports: List[dict] = []
        now_cst = datetime.now(ZoneInfo("Asia/Shanghai"))
        freshness_reference = (
            pd.Timestamp(as_of_date).normalize()
            if as_of_date else pd.Timestamp(now_cst.date())
        )
        freshness_reference_at = (
            datetime.combine(pd.Timestamp(as_of_date).date(), dt_time(23, 59), tzinfo=ZoneInfo("Asia/Shanghai"))
            if as_of_date else now_cst
        )
        for market, market_frame in frame.groupby("market", sort=True):
            market_date = market_frame["trade_date"].max()
            grouped_indices = list(market_frame.groupby("index_id", sort=True))
            precomputed_map = {
                index_id: add_features(
                    index_frame[index_frame["trade_date"] <= market_date], self.config
                )
                for index_id, index_frame in grouped_indices
            }
            pooled_feature_frames = [precomputed_map[index_id] for index_id, _ in grouped_indices]
            sectors = [
                self._sector_snapshot(
                    index_frame,
                    market_date,
                    freshness_reference,
                    pooled_feature_frames,
                    historical_research=bool(as_of_date),
                    freshness_reference_at=freshness_reference_at,
                    precomputed_features=precomputed_map[index_id],
                )
                for index_id, index_frame in grouped_indices
            ]
            sectors.sort(
                key=lambda item: (
                    item["valuation"]["valuation_score"] is None,
                    item["valuation"]["valuation_score"] or 0,
                )
            )
            quality_status = (
                "ok"
                if all(
                    item["quality_status"] == "ok"
                    and item["valuation"]["metric_coverage"] >= self.config.min_valuation_metrics
                    for item in sectors
                )
                else "degraded"
            )
            pit_qualities = {
                item["data_vintage"]["pit_quality"] for item in sectors
            }
            if pit_qualities == {"strict_provider_point_in_time"}:
                pit_quality = "strict_provider_point_in_time"
                decision_readiness = "strict_pit_history_available"
            elif pit_qualities.issubset(
                {"strict_provider_point_in_time", "live_shadow_validated"}
            ):
                pit_quality = "live_shadow_validated"
                decision_readiness = "live_shadow_and_forecast_validated"
            elif "live_vintage_accumulating_backfilled_history" in pit_qualities:
                pit_quality = "live_vintage_accumulating_backfilled_history"
                decision_readiness = "research_only_until_live_shadow_validation"
            else:
                pit_quality = "research_backfill_only"
                decision_readiness = "research_only_not_as_known_backtest"
            report = {
                "metadata": {
                    "report_date": market_date.strftime("%Y-%m-%d"),
                    "market": market,
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "prediction_mode": "historical_research" if as_of_date else "live_frozen_v2",
                    "feature_version": self.config.feature_version,
                    "event_definition_version": self.config.event_definition_version,
                    "model_version": self.config.model_version,
                    "build_id": runtime_build_id(),
                    "sector_count": len(sectors),
                    "quality_status": quality_status,
                    "data_vintage_mode": "latest_revision_with_observation_vintage",
                    "pit_quality": pit_quality,
                    "decision_readiness": decision_readiness,
                    "development_phases": {
                        "P2": {
                            "implementation_status": "operational_evidence_accumulating",
                            "components": [
                                "as_known_pit_loader",
                                "total_return_drawdown_episodes",
                                "kaplan_meier_right_censoring",
                                "live_revision_shadow_validation",
                                "readonly_query_api",
                            ],
                            "shadow_statuses": sorted({
                                item.get("model_diagnostics", {})
                                .get("live_shadow_validation", {})
                                .get("status", "unknown")
                                for item in sectors
                            }),
                        },
                        "P3": {
                            "implementation_status": "operational_evidence_accumulating",
                            "components": [
                                "pseudo_walk_forward",
                                "frozen_live_prediction_calibration",
                                "bounded_market_scheduler",
                                "erp_diagnostic",
                            ],
                            "live_calibration_statuses": sorted({
                                item.get("model_diagnostics", {})
                                .get("live_prediction_calibration", {})
                                .get("status", "unknown")
                                for item in sectors
                            }),
                            "erp_available_count": sum(
                                item.get("valuation", {}).get("erp") is not None
                                for item in sectors
                            ),
                            "erp_scoring_status": "diagnostic_only_pending_pit_validation",
                        },
                    },
                },
                "sectors": sectors,
            }
            report = json_safe(report)
            self.store.save_report(report)
            if output_directory:
                report["output_files"] = write_report(report, output_directory)
            reports.append(report)
        return reports
