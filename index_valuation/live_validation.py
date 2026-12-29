"""Validation on observations and predictions frozen during real operation.

Backfilled history remains useful research evidence, but it cannot answer how
the system behaved with information genuinely available at the time.  These
diagnostics therefore use only live receipts and immutable daily predictions.
"""

from __future__ import annotations

from typing import Optional

import numpy as np
import pandas as pd

from .config import AnalyticsConfig


def _relative_change(first: pd.Series, latest: pd.Series) -> pd.Series:
    first_values = pd.to_numeric(first, errors="coerce")
    latest_values = pd.to_numeric(latest, errors="coerce")
    denominator = first_values.abs().clip(lower=1e-12)
    return (latest_values - first_values).abs() / denominator


def shadow_revision_diagnostics(store, index_id: str, config: AnalyticsConfig) -> dict:
    """Compare first live-observed values with the latest known revisions."""
    query = """
        WITH first_receipt AS (
            SELECT *, ROW_NUMBER() OVER (
                PARTITION BY index_id, trade_date ORDER BY observed_at, batch_id
            ) AS receipt_rank
            FROM live_observation_receipt
            WHERE index_id = ?
        ),
        latest_revision AS (
            SELECT *, ROW_NUMBER() OVER (
                PARTITION BY index_id, trade_date
                ORDER BY revision_no DESC, ingested_at DESC
            ) AS revision_rank
            FROM daily_metric_revision
            WHERE index_id = ?
        )
        SELECT r.trade_date, r.observed_at, r.vintage_quality,
               first.close AS first_close,
               first.total_return_close AS first_total_return_close,
               first.pe_ttm AS first_pe_ttm,
               first.pb_lf AS first_pb_lf,
               first.methodology_id AS first_methodology_id,
               first.source AS first_source,
               latest.close AS latest_close,
               latest.total_return_close AS latest_total_return_close,
               latest.pe_ttm AS latest_pe_ttm,
               latest.pb_lf AS latest_pb_lf,
               latest.methodology_id AS latest_methodology_id,
               latest.source AS latest_source
        FROM first_receipt r
        JOIN daily_metric_revision first
          ON first.index_id = r.index_id
         AND first.trade_date = r.trade_date
         AND first.revision_no = r.revision_no
        JOIN latest_revision latest
          ON latest.index_id = r.index_id
         AND latest.trade_date = r.trade_date
         AND latest.revision_rank = 1
        WHERE r.receipt_rank = 1
        ORDER BY r.trade_date
    """
    with store.session() as connection:
        frame = pd.read_sql_query(query, connection, params=[index_id, index_id])
    if frame.empty:
        return {
            "status": "no_live_observations",
            "trade_date_count": 0,
            "required_trade_dates": config.shadow_min_trade_dates,
            "validation_scope": "first_live_observation_vs_latest_revision",
        }

    price_change = np.maximum(
        _relative_change(frame["first_close"], frame["latest_close"]),
        _relative_change(
            frame["first_total_return_close"], frame["latest_total_return_close"]
        ),
    )
    valuation_change = np.maximum(
        _relative_change(frame["first_pe_ttm"], frame["latest_pe_ttm"]).fillna(0),
        _relative_change(frame["first_pb_lf"], frame["latest_pb_lf"]).fillna(0),
    )
    price_revision_rate = float((price_change > 1e-4).mean())
    valuation_revision_rate = float((valuation_change > 1e-3).mean())
    methodology_change_count = int(
        (frame["first_methodology_id"] != frame["latest_methodology_id"]).sum()
    )
    source_change_count = int((frame["first_source"] != frame["latest_source"]).sum())
    fresh_share = float(frame["vintage_quality"].eq("live_observed").mean())
    trade_dates = pd.to_datetime(frame["trade_date"])
    month_count = int(trade_dates.dt.to_period("M").nunique())

    reasons = []
    if len(frame) < config.shadow_min_trade_dates:
        reasons.append("live_trade_dates_below_threshold")
    if month_count < config.shadow_min_calendar_months:
        reasons.append("calendar_months_below_threshold")
    if fresh_share < config.shadow_min_fresh_observation_share:
        reasons.append("fresh_observation_share_below_threshold")
    if price_revision_rate > config.shadow_max_price_revision_rate:
        reasons.append("price_revision_rate_above_threshold")
    if valuation_revision_rate > config.shadow_max_valuation_revision_rate:
        reasons.append("valuation_revision_rate_above_threshold")
    if methodology_change_count:
        reasons.append("methodology_changed_during_shadow_period")

    enough_history = (
        len(frame) >= config.shadow_min_trade_dates
        and month_count >= config.shadow_min_calendar_months
    )
    failed_quality = any(
        reason
        in {
            "fresh_observation_share_below_threshold",
            "price_revision_rate_above_threshold",
            "valuation_revision_rate_above_threshold",
            "methodology_changed_during_shadow_period",
        }
        for reason in reasons
    )
    status = (
        "failed_quality_gate"
        if enough_history and failed_quality
        else "validated"
        if enough_history and not reasons
        else "accumulating"
    )
    return {
        "status": status,
        "validation_scope": "first_live_observation_vs_latest_revision",
        "trade_date_count": int(len(frame)),
        "calendar_month_count": month_count,
        "first_trade_date": trade_dates.min().strftime("%Y-%m-%d"),
        "last_trade_date": trade_dates.max().strftime("%Y-%m-%d"),
        "required_trade_dates": config.shadow_min_trade_dates,
        "required_calendar_months": config.shadow_min_calendar_months,
        "fresh_observation_share": fresh_share,
        "price_material_revision_rate": price_revision_rate,
        "valuation_material_revision_rate": valuation_revision_rate,
        "methodology_change_count": methodology_change_count,
        "source_change_count": source_change_count,
        "failed_gates": reasons,
    }


def _brier_skill(prediction: np.ndarray, baseline: np.ndarray, outcome: np.ndarray) -> Optional[float]:
    valid = np.isfinite(prediction) & np.isfinite(baseline) & np.isfinite(outcome)
    if not valid.any():
        return None
    model_loss = float(np.mean(np.square(prediction[valid] - outcome[valid])))
    baseline_loss = float(np.mean(np.square(baseline[valid] - outcome[valid])))
    return None if baseline_loss <= 1e-12 else float(1.0 - model_loss / baseline_loss)


def _pinball(actual: np.ndarray, predicted: np.ndarray, quantile: float) -> Optional[float]:
    valid = np.isfinite(actual) & np.isfinite(predicted)
    if not valid.any():
        return None
    residual = actual[valid] - predicted[valid]
    return float(np.mean(np.maximum(quantile * residual, (quantile - 1.0) * residual)))


def live_prediction_calibration(
    predictions: pd.DataFrame,
    latest_history: pd.DataFrame,
    config: AnalyticsConfig,
    store=None,
) -> dict:
    """Version 2: prospective origins, frozen outcomes and paired disjoint tests."""
    import hashlib
    import json
    from dataclasses import asdict
    from .storage import stable_source_name

    output = {
        "status": "accumulating", "validation_mode": "frozen_live_v2_non_overlapping",
        "model_upgrade_allowed": False, "frozen_prediction_count": len(predictions),
        "excluded_prediction_count": 0, "isolated_outcome_count": 0,
        "required_non_overlapping_origins": config.live_calibration_min_non_overlapping_origins,
        "required_mature_6m_origins": config.live_calibration_min_mature_6m_origins,
    }
    if predictions.empty or latest_history.empty:
        output["status"] = "no_frozen_predictions" if predictions.empty else "no_history"
        return output
    history = latest_history.sort_values("trade_date").reset_index(drop=True).copy()
    dates = pd.to_datetime(history["trade_date"]).dt.tz_localize(None).dt.normalize()
    values = pd.to_numeric(history["total_return_close"], errors="coerce").to_numpy(float)
    eligible = []
    for _, prediction in predictions.iterrows():
        try:
            payload = json.loads(prediction.get("payload_json", "{}"))
            generated = pd.Timestamp(prediction.get("generated_at"))
            if payload.get("prediction_mode") != "live_frozen_v2" or generated.tzinfo is None:
                raise ValueError("unproven_generation")
            if prediction.get("vintage_quality") not in {
                "live_vintage_accumulating_backfilled_history", "live_shadow_validated",
                "strict_provider_point_in_time",
            }:
                raise ValueError("research_vintage")
            local_day = generated.tz_convert(
                "America/New_York" if prediction.get("market") == "US" else "Asia/Shanghai"
            ).tz_localize(None).normalize()
            report_day = pd.Timestamp(prediction["report_date"]).normalize()
            if report_day > local_day or (local_day - report_day).days > 7:
                raise ValueError("historical_or_invalid_origin")
            later = np.flatnonzero((dates > local_day).to_numpy())
            if not len(later):
                continue
            position = int(later[0])
            row = prediction.to_dict()
            row.update(position=position, origin_date=dates.iloc[position], payload=payload)
            eligible.append(row)
        except (ValueError, TypeError, KeyError):
            output["excluded_prediction_count"] += 1
    if not eligible:
        output["status"] = "no_eligible_origins"
        return output
    monthly = pd.DataFrame(eligible).sort_values(["origin_date", "generated_at"])
    monthly = monthly.assign(month=monthly["origin_date"].dt.to_period("M")).groupby("month").tail(1)
    records = []
    for _, prediction in monthly.iterrows():
        position = int(prediction["position"])
        record = prediction.to_dict()
        identity = {key: str(prediction.get(key)) for key in (
            "report_date", "index_id", "feature_version", "event_definition_version", "model_version", "generated_at"
        )}
        for label, horizon in (("6m", max(126, config.forward_return_horizon)), ("12m", 252)):
            end = position + horizon + config.confirmed_high_days - 1
            key = hashlib.sha256(json.dumps([identity, asdict(config), label], sort_keys=True).encode()).hexdigest()
            outcome = store.freeze_outcome(key) if store else None
            if outcome is None and end < len(history):
                reference = np.flatnonzero((dates == pd.Timestamp(prediction["report_date"])).to_numpy())
                if not len(reference):
                    continue
                reference = int(reference[0])
                source_frame = history.iloc[reference:end + 1]
                payload = prediction["payload"]
                provenance = {
                    "source": payload.get("source"), "methodology_id": payload.get("methodology_id"),
                    "return_series_kind": payload.get("position", {}).get("return_series_kind"),
                }
                compatible = True
                for column, expected in provenance.items():
                    if not expected or column not in source_frame:
                        compatible = False
                        break
                    observed = source_frame[column]
                    if column == "source":
                        observed = observed.map(stable_source_name)
                        expected = stable_source_name(expected)
                    if not observed.eq(expected).all():
                        compatible = False
                        break
                path = values[position:end + 1]
                if (not compatible or not np.isfinite(path).all() or np.min(path) <= 0
                        or not np.isfinite(values[reference]) or values[reference] <= 0):
                    output["isolated_outcome_count"] += 1
                    continue
                frozen_close = float(prediction["total_return_close"])
                frozen_high = float(prediction["running_high"])
                if not np.isfinite(frozen_close) or frozen_close <= 0 or not np.isfinite(frozen_high):
                    output["isolated_outcome_count"] += 1
                    continue
                # Both future values and the old-high threshold now share the
                # outcome vintage's scale, even after uniform rebasing.
                threshold = values[reference] * frozen_high / frozen_close * (1 + config.confirmed_high_epsilon)
                above = path[1:] >= threshold
                confirmed = any(np.all(above[i:i + config.confirmed_high_days])
                                for i in range(horizon))
                outcome = {
                    "version": "outcome-v2", "origin_date": str(dates.iloc[position].date()),
                    "end_date": str(dates.iloc[end].date()), "provenance": provenance,
                    "path": [{"trade_date": str(dates.iloc[i].date()), "total_return_close": float(values[i]),
                              "revision_no": str(history.iloc[i].get("revision_no", "unknown")),
                              "data_vintage_id": str(history.iloc[i].get("data_vintage_id", "unknown"))}
                             for i in range(reference, end + 1)],
                    "actual_confirmed_high_" + label: float(confirmed),
                }
                if label == "6m":
                    entry_path = path[:config.forward_return_horizon + 1]
                    adverse = float(np.min(entry_path / path[0] - 1))
                    outcome.update(actual_return_6m=float(entry_path[-1] / path[0] - 1),
                                   actual_entry_adverse_6m=adverse,
                                   actual_severe_6m=float(adverse <= config.forecast_severe_drawdown_threshold),
                                   actual_positive_6m=float(entry_path[-1] > path[0]))
                if store:
                    outcome = store.freeze_outcome(key, outcome)
            if outcome:
                # A historical report cannot see an outcome beyond its cutoff.
                if pd.Timestamp(outcome["end_date"]) <= dates.iloc[-1]:
                    record.update({key: value for key, value in outcome.items() if key.startswith("actual_")})
                    record["end_date_" + label] = pd.Timestamp(outcome["end_date"])
        records.append(record)
    evaluated = pd.DataFrame(records)
    targets = {
        "forward_return_mae_skill": ("expected_return_6m", "baseline_return_6m", "actual_return_6m", "mae"),
        "positive_return_brier_skill": ("positive_probability_6m", "baseline_positive_probability_6m", "actual_positive_6m", "brier"),
        "severe_drawdown_brier_skill": ("severe_drawdown_probability_6m", "baseline_severe_drawdown_probability_6m", "actual_severe_6m", "brier"),
        "entry_adverse_p10_pinball_skill": ("entry_adverse_p10_6m", "baseline_entry_adverse_p10_6m", "actual_entry_adverse_6m", "pinball"),
        "confirmed_high_6m_brier_skill": ("probability_high_6m", "baseline_probability_high_6m", "actual_confirmed_high_6m", "brier"),
        "confirmed_high_12m_brier_skill": ("probability_high_12m", "baseline_probability_high_12m", "actual_confirmed_high_12m", "brier"),
    }
    valid_all = pd.Series(True, index=evaluated.index)
    counts = {}
    for name, (model, baseline, actual, loss) in targets.items():
        for column in (model, baseline, actual):
            evaluated[column] = pd.to_numeric(evaluated.get(column, np.nan), errors="coerce")
        valid = np.isfinite(evaluated[[model, baseline, actual]]).all(axis=1)
        if loss == "brier":
            valid &= evaluated[model].between(0, 1) & evaluated[baseline].between(0, 1)
        counts[name] = int(valid.sum())
        valid_all &= valid
    complete = evaluated.loc[valid_all].sort_values("origin_date")
    selected = []
    last_end = pd.Timestamp.min
    for idx, row in complete.iterrows():
        if row["origin_date"] > last_end:
            selected.append(idx)
            last_end = max(row["end_date_6m"], row["end_date_12m"])
    disjoint = complete.loc[selected]

    def metrics(frame):
        result = {}
        for name, (model, baseline, actual, loss) in targets.items():
            if frame.empty:
                result[name] = None
                continue
            m, b, a = (frame[column].to_numpy(float) for column in (model, baseline, actual))
            if loss == "mae":
                ml, bl = float(np.abs(m - a).mean()), float(np.abs(b - a).mean())
                result.update(forward_return_mae=ml, forward_return_baseline_mae=bl)
            elif loss == "brier":
                ml, bl = float(((m - a) ** 2).mean()), float(((b - a) ** 2).mean())
            else:
                ml, bl = _pinball(a, m, .1), _pinball(a, b, .1)
            result[name] = float(1 - ml / bl) if bl > 1e-12 else None
        return result

    split = len(disjoint) // 2
    early, late = disjoint.iloc[:split], disjoint.iloc[split:]
    windows = {"early": {"count": len(early), **metrics(early)},
               "late": {"count": len(late), **metrics(late)}}
    output.update(metrics(disjoint))
    output.update(monthly_origin_count=len(evaluated), mature_6m_origin_count=int(evaluated["actual_return_6m"].notna().sum()),
                  mature_12m_origin_count=int(evaluated["actual_confirmed_high_12m"].notna().sum()),
                  common_valid_origin_count=len(complete), target_valid_counts=counts,
                  non_overlapping_6m_origin_count=len(disjoint), non_overlapping_origin_count=len(disjoint),
                  selected_origins=[str(value.date()) for value in disjoint["origin_date"]],
                  subwindow_validation=windows)
    failures = []
    if len(complete) < config.live_calibration_min_mature_6m_origins:
        failures.append("insufficient_common_valid_origins")
    if len(disjoint) < config.live_calibration_min_non_overlapping_origins:
        failures.append("insufficient_non_overlapping_origins")
    for window_name, window in [("full", output), *windows.items()]:
        if window_name != "full" and window["count"] < config.live_calibration_min_subwindow_origins:
            failures.append(window_name + "_insufficient_origins")
        for name in targets:
            value = window.get(name)
            if value is None or not np.isfinite(value) or value <= 0:
                failures.append(window_name + "_" + name)
    output["failed_gates"] = failures
    output["model_upgrade_allowed"] = not failures
    output["status"] = "validated" if not failures else "baseline_required" if len(complete) >= config.live_calibration_min_mature_6m_origins else "accumulating"
    return output
