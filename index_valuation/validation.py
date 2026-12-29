from dataclasses import replace
from typing import List

import numpy as np
import pandas as pd

from .config import AnalyticsConfig
from .features import add_features
from .survival import _event_duration, estimate_time_to_high


def _calibration_bins(predictions: np.ndarray, outcomes: np.ndarray) -> List[dict]:
    output = []
    edges = [0.0, 0.25, 0.50, 0.75, 1.0000001]
    for lower, upper in zip(edges[:-1], edges[1:]):
        mask = (predictions >= lower) & (predictions < upper)
        if not mask.any():
            continue
        output.append(
            {
                "lower": lower,
                "upper": min(upper, 1.0),
                "count": int(mask.sum()),
                "mean_prediction": float(predictions[mask].mean()),
                "observed_frequency": float(outcomes[mask].mean()),
            }
        )
    return output


def walk_forward_validate(index_frame: pd.DataFrame, config: AnalyticsConfig) -> dict:
    """Pseudo walk-forward validation on the latest revised historical vintage.

    Features and model fitting at each cutoff only use rows through that cutoff.
    Because public historical inputs are backfilled, this measures model stability
    and calibration, not a fully point-in-time investable backtest.
    """
    if index_frame is None or index_frame.empty:
        return {
            "status": "insufficient_history",
            "validation_mode": "pseudo_walk_forward_latest_revised_backfill",
            "prediction_count": 0,
        }
    frame = index_frame.sort_values("trade_date").reset_index(drop=True)
    segment_id = frame["trade_date"].diff().dt.days.gt(config.max_calendar_gap_days).cumsum()
    frame = frame.loc[segment_id == segment_id.iloc[-1]].reset_index(drop=True)
    minimum_training_rows = 5 * 252
    maximum_start = len(frame) - max(252, config.forward_return_horizon) - 2
    if maximum_start <= minimum_training_rows:
        return {
            "status": "insufficient_history",
            "validation_mode": "pseudo_walk_forward_latest_revised_backfill",
            "prediction_count": 0,
        }
    month_ends = (
        frame.assign(month=frame["trade_date"].dt.to_period("M"))
        .groupby("month", sort=True)
        .tail(1)
        .index.to_numpy(dtype=int)
    )
    candidates = month_ends[
        (month_ends >= minimum_training_rows) & (month_ends <= maximum_start)
    ]
    # Enforce non-overlapping 252-trading-day evaluation horizons so consecutive
    # 12-month event outcomes are not double-counted as independent OOS samples.
    non_overlapping: List[int] = []
    last_pos = -10**9
    for pos in candidates:
        if int(pos) - last_pos >= 252:
            non_overlapping.append(int(pos))
            last_pos = int(pos)
    candidates = np.array(non_overlapping, dtype=int)
    if len(candidates) > config.walk_forward_points:
        candidate_positions = np.unique(
            np.linspace(0, len(candidates) - 1, config.walk_forward_points).round().astype(int)
        )
        candidates = candidates[candidate_positions]

    diagnostic_config = replace(config, bootstrap_iterations=0, walk_forward_points=0)
    predictions = []
    baselines = []
    outcomes = []
    return_predictions = []
    return_outcomes = []
    full_values = frame["total_return_close"].to_numpy(dtype=float)
    for position in candidates:
        training = frame.iloc[: int(position) + 1]
        features = add_features(training, diagnostic_config)
        if len(features) < minimum_training_rows:
            continue
        result = estimate_time_to_high(features, "confirmed_high", diagnostic_config)
        probability = result.get("probabilities", {}).get("252")
        baseline = result.get("unconditional_benchmark", {}).get("probabilities", {}).get("252")
        if result.get("status") != "ok" or probability is None or baseline is None:
            continue
        peak = float(np.max(full_values[: int(position) + 1]))
        duration, observed = _event_duration(
            full_values, int(position), peak, "confirmed_high", diagnostic_config
        )
        outcome = float(bool(observed and duration <= 252))
        predictions.append(float(probability))
        baselines.append(float(baseline))
        outcomes.append(outcome)

        forward = result.get("forward_return_6m", {})
        forward_position = int(position) + config.forward_return_horizon
        if forward.get("status") == "ok" and forward_position < len(full_values):
            return_predictions.append(float(forward["median"]))
            return_outcomes.append(
                float(full_values[forward_position] / full_values[int(position)] - 1.0)
            )

    if len(predictions) < 6:
        return {
            "status": "insufficient_predictions",
            "validation_mode": "pseudo_walk_forward_latest_revised_backfill",
            "prediction_count": len(predictions),
        }
    prediction_array = np.asarray(predictions)
    baseline_array = np.asarray(baselines)
    outcome_array = np.asarray(outcomes)
    brier = float(np.mean(np.square(prediction_array - outcome_array)))
    baseline_brier = float(np.mean(np.square(baseline_array - outcome_array)))
    output = {
        "status": "ok",
        "validation_mode": "pseudo_walk_forward_latest_revised_backfill",
        "prediction_count": len(predictions),
        "brier_score": brier,
        "unconditional_brier_score": baseline_brier,
        "brier_skill_vs_unconditional": (
            None if baseline_brier <= 1e-12 else float(1.0 - brier / baseline_brier)
        ),
        "calibration_bins": _calibration_bins(prediction_array, outcome_array),
    }
    if return_predictions:
        predicted = np.asarray(return_predictions)
        actual = np.asarray(return_outcomes)
        output.update(
            {
                "forward_return_prediction_count": len(predicted),
                "forward_return_mae": float(np.mean(np.abs(predicted - actual))),
                "forward_return_direction_accuracy": float(
                    np.mean((predicted >= 0) == (actual >= 0))
                ),
            }
        )
    return output
