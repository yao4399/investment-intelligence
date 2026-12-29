from dataclasses import dataclass
import math
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from .config import AnalyticsConfig


def drawdown_bucket(value: float) -> str:
    if value >= -0.05:
        return "0_to_5pct"
    if value >= -0.10:
        return "5_to_10pct"
    if value >= -0.20:
        return "10_to_20pct"
    if value >= -0.30:
        return "20_to_30pct"
    return "over_30pct"


def valuation_bucket(value: float) -> str:
    if pd.isna(value):
        return "unknown"
    return "q%d" % min(5, int(value // 20) + 1)


def underwater_bucket(days: int) -> str:
    if days <= 21:
        return "0_to_1m"
    if days <= 63:
        return "1_to_3m"
    if days <= 126:
        return "3_to_6m"
    if days <= 252:
        return "6_to_12m"
    return "over_12m"


def trend_bucket(return_20d: float, return_60d: float, positive_share_20d: float) -> str:
    """Classify both short-term direction and whether that direction persisted.

    The 20-day share above the 60-day average prevents a one-day bounce or drop
    from being treated as an established trend.
    """
    if not all(np.isfinite(value) for value in (return_20d, return_60d, positive_share_20d)):
        return "unknown"
    if return_20d > 0 and return_60d > 0 and positive_share_20d >= 0.65:
        return "persistent_up"
    if return_20d < 0 and return_60d < 0 and positive_share_20d <= 0.35:
        return "persistent_down"
    if return_20d > 0:
        return "rebound_or_mixed_up"
    return "weakening_or_mixed_down"


def _event_duration(
    values: np.ndarray,
    start: int,
    peak: float,
    event_type: str,
    config: AnalyticsConfig,
) -> Tuple[int, bool]:
    if event_type == "recovery" and values[start] >= peak * (1.0 - 1e-12):
        return 0, True
    threshold = peak if event_type == "recovery" else peak * (1.0 + config.confirmed_high_epsilon)
    first = start if event_type == "recovery" else start + 1
    confirmation = 1 if event_type == "recovery" else config.confirmed_high_days
    for position in range(first, len(values) - confirmation + 1):
        crossed = values[position] >= threshold
        if event_type == "confirmed_high" and config.confirmed_high_epsilon == 0:
            crossed = values[position] > peak
        if not crossed:
            continue
        if event_type == "confirmed_high":
            follow_up = values[position : position + confirmation]
            if not np.all(follow_up >= threshold):
                continue
        return position - start, True
    return len(values) - 1 - start, False


def build_landmarks(feature_frame: pd.DataFrame, event_type: str, config: AnalyticsConfig) -> pd.DataFrame:
    if event_type not in {"recovery", "confirmed_high"}:
        raise ValueError("unsupported event_type: %s" % event_type)
    frame = feature_frame.sort_values("trade_date").reset_index(drop=True)
    if frame.empty:
        return pd.DataFrame()
    monthly_positions = (
        frame.assign(month=frame["trade_date"].dt.to_period("M"))
        .groupby("month", sort=True)
        .tail(1)
        .index
    )
    values = frame["total_return_close"].to_numpy(dtype=float)
    records: List[dict] = []
    for position in monthly_positions:
        row = frame.loc[position]
        duration, observed = _event_duration(
            values, int(position), float(row["running_high"]), event_type, config
        )
        forward_position = int(position) + config.forward_return_horizon
        forward_return = (
            float(values[forward_position] / values[int(position)] - 1.0)
            if forward_position < len(values)
            else np.nan
        )
        episode_id = row["drawdown_episode_id"]
        records.append(
            {
                "landmark_date": row["trade_date"],
                "duration": int(duration),
                "event_observed": bool(observed),
                "forward_return_6m": forward_return,
                "episode_id": episode_id,
                "drawdown_bucket": drawdown_bucket(float(row["drawdown_from_ath"])),
                "valuation_bucket": valuation_bucket(float(row["valuation_score"])),
                "underwater_bucket": underwater_bucket(int(row["underwater_days"])),
                "trend_bucket": trend_bucket(
                    float(row["return_20d"]),
                    float(row["return_60d"]),
                    float(row["trend_positive_share_20d"]),
                ),
            }
        )
    return pd.DataFrame(records)


def _episode_balanced_weights(records: pd.DataFrame) -> np.ndarray:
    """Give every independent drawdown episode the same total influence."""
    if "episode_id" not in records or records["episode_id"].isna().all():
        return np.ones(len(records), dtype=float)
    counts = records.groupby("episode_id")["episode_id"].transform("size").to_numpy(dtype=float)
    return 1.0 / counts


def _weighted_quantile(values: np.ndarray, weights: np.ndarray, probability: float) -> float:
    order = np.argsort(values)
    ordered_values = values[order]
    ordered_weights = weights[order]
    threshold = probability * ordered_weights.sum()
    position = min(int(np.searchsorted(np.cumsum(ordered_weights), threshold, side="left")), len(values) - 1)
    return float(ordered_values[position])


def _forward_return_summary(
    records: pd.DataFrame,
    config: AnalyticsConfig,
    condition_level: str,
) -> dict:
    mature = records.dropna(subset=["forward_return_6m"]).copy()
    episode_count = int(mature["episode_id"].nunique()) if not mature.empty else 0
    exploratory = condition_level == "drawdown_exploratory"
    required_landmarks = (
        config.min_exploratory_landmarks if exploratory else config.min_landmark_observations
    )
    required_episodes = (
        config.min_exploratory_episodes if exploratory else config.min_independent_episodes
    )
    if len(mature) < required_landmarks or episode_count < required_episodes:
        return {
            "status": "insufficient_history",
            "observation_count": int(len(mature)),
            "episode_count": episode_count,
            "horizon_trading_days": config.forward_return_horizon,
        }
    values = mature["forward_return_6m"].to_numpy(dtype=float)
    weights = _episode_balanced_weights(mature)
    total_weight = float(weights.sum())
    output = {
        "status": "ok",
        "median": _weighted_quantile(values, weights, 0.50),
        "p25": _weighted_quantile(values, weights, 0.25),
        "p75": _weighted_quantile(values, weights, 0.75),
        "weighted_mean": float(np.average(values, weights=weights)),
        "positive_probability": float(weights[values > 0].sum() / total_weight),
        "observation_count": int(len(mature)),
        "episode_count": episode_count,
        "horizon_trading_days": config.forward_return_horizon,
        "weighting_method": "equal_episode_weight_monthly_landmarks",
    }
    episode_ids = mature["episode_id"].dropna().unique()
    if len(episode_ids) >= 2 and config.bootstrap_iterations > 0:
        random = np.random.default_rng(config.bootstrap_seed + 126)
        median_samples = []
        positive_samples = []
        for _ in range(config.bootstrap_iterations):
            sampled = random.choice(episode_ids, size=len(episode_ids), replace=True)
            pieces = []
            for draw_number, episode in enumerate(sampled):
                piece = mature[mature["episode_id"] == episode].copy()
                piece["episode_id"] = "forward-bootstrap-%d-%s" % (draw_number, episode)
                pieces.append(piece)
            bootstrap = pd.concat(pieces, ignore_index=True)
            bootstrap_values = bootstrap["forward_return_6m"].to_numpy(dtype=float)
            bootstrap_weights = _episode_balanced_weights(bootstrap)
            median_samples.append(_weighted_quantile(bootstrap_values, bootstrap_weights, 0.50))
            positive_samples.append(
                float(bootstrap_weights[bootstrap_values > 0].sum() / bootstrap_weights.sum())
            )
        output["median_95ci"] = [
            float(np.quantile(median_samples, 0.025)),
            float(np.quantile(median_samples, 0.975)),
        ]
        output["positive_probability_95ci"] = [
            float(np.quantile(positive_samples, 0.025)),
            float(np.quantile(positive_samples, 0.975)),
        ]
    return output


def kaplan_meier(records: pd.DataFrame) -> Tuple[np.ndarray, np.ndarray]:
    if records.empty:
        return np.array([], dtype=int), np.array([], dtype=float)
    durations = records["duration"].to_numpy(dtype=int)
    events = records["event_observed"].to_numpy(dtype=bool)
    weights = _episode_balanced_weights(records)
    event_times = np.sort(np.unique(durations[events]))
    survival = 1.0
    times: List[int] = []
    probabilities: List[float] = []
    for event_time in event_times:
        at_risk = float(weights[durations >= event_time].sum())
        event_count = float(weights[(durations == event_time) & events].sum())
        if at_risk:
            survival *= 1.0 - event_count / at_risk
            times.append(int(event_time))
            probabilities.append(float(survival))
    return np.asarray(times, dtype=int), np.asarray(probabilities, dtype=float)


def _survival_at(times: np.ndarray, survival: np.ndarray, horizon: int) -> float:
    eligible = np.flatnonzero(times <= horizon)
    return 1.0 if len(eligible) == 0 else float(survival[eligible[-1]])


def _event_quantile(times: np.ndarray, survival: np.ndarray, probability: float) -> Optional[int]:
    eligible = np.flatnonzero(survival <= 1.0 - probability)
    return None if len(eligible) == 0 else int(times[eligible[0]])


def _rmst(times: np.ndarray, survival: np.ndarray, limit: int) -> float:
    if limit <= 0:
        return 0.0
    total = 0.0
    previous = 0
    current_survival = 1.0
    for event_time, next_survival in zip(times, survival):
        clipped = min(int(event_time), limit)
        total += max(0, clipped - previous) * current_survival
        previous = clipped
        current_survival = float(next_survival)
        if event_time >= limit:
            break
    if previous < limit:
        total += (limit - previous) * current_survival
    return float(total)


def _summarize(records: pd.DataFrame, config: AnalyticsConfig) -> dict:
    times, survival = kaplan_meier(records)
    probabilities = {
        str(horizon): 1.0 - _survival_at(times, survival, horizon)
        for horizon in config.probability_horizons
    }
    maximum_probability = 0.0 if len(survival) == 0 else 1.0 - float(survival[-1])
    median = _event_quantile(times, survival, 0.50)
    return {
        "probabilities": probabilities,
        "p25_days": _event_quantile(times, survival, 0.25),
        "median_days": median,
        "median_unavailable_reason": (
            None if median is not None else "cumulative_probability_below_50pct"
        ),
        "maximum_observed_probability": maximum_probability,
        "last_observed_event_day": None if len(times) == 0 else int(times[-1]),
        "p75_days": _event_quantile(times, survival, 0.75),
        "rmst_5y_days": _rmst(times, survival, config.max_rmst_days),
    }


def _select_cohort(landmarks: pd.DataFrame, current: pd.Series, config: AnalyticsConfig) -> Tuple[pd.DataFrame, str]:
    conditions = [
        ("drawdown+valuation+underwater+trend", ["drawdown_bucket", "valuation_bucket", "underwater_bucket", "trend_bucket"]),
        ("drawdown+valuation+trend", ["drawdown_bucket", "valuation_bucket", "trend_bucket"]),
        ("drawdown+trend", ["drawdown_bucket", "trend_bucket"]),
        ("drawdown+valuation+underwater", ["drawdown_bucket", "valuation_bucket", "underwater_bucket"]),
        ("drawdown+valuation", ["drawdown_bucket", "valuation_bucket"]),
        ("drawdown", ["drawdown_bucket"]),
    ]
    current_values = {
        "drawdown_bucket": drawdown_bucket(float(current["drawdown_from_ath"])),
        "valuation_bucket": valuation_bucket(float(current["valuation_score"])),
        "underwater_bucket": underwater_bucket(int(current["underwater_days"])),
        "trend_bucket": trend_bucket(
            float(current["return_20d"]),
            float(current["return_60d"]),
            float(current["trend_positive_share_20d"]),
        ),
    }
    fallback = landmarks.iloc[0:0]
    fallback_name = "drawdown"
    for name, fields in conditions:
        cohort = landmarks
        for field in fields:
            cohort = cohort[cohort[field] == current_values[field]]
        episodes = cohort["episode_id"].nunique() if not cohort.empty else 0
        fallback, fallback_name = cohort, name
        if len(cohort) >= config.min_landmark_observations and episodes >= config.min_independent_episodes:
            return cohort, name
    exploratory = landmarks[
        landmarks["drawdown_bucket"] == current_values["drawdown_bucket"]
    ]
    exploratory_episodes = exploratory["episode_id"].nunique() if not exploratory.empty else 0
    if (
        len(exploratory) >= config.min_exploratory_landmarks
        and exploratory_episodes >= config.min_exploratory_episodes
    ):
        return exploratory, "drawdown_exploratory"
    return fallback, fallback_name


def _bootstrap_intervals(records: pd.DataFrame, config: AnalyticsConfig) -> dict:
    episode_ids = records["episode_id"].dropna().unique()
    if len(episode_ids) < 2 or config.bootstrap_iterations <= 0:
        return {}
    random = np.random.default_rng(config.bootstrap_seed)
    probability_samples: Dict[str, List[float]] = {
        str(horizon): [] for horizon in config.probability_horizons
    }
    median_draws: List[float] = []
    for _ in range(config.bootstrap_iterations):
        sampled = random.choice(episode_ids, size=len(episode_ids), replace=True)
        pieces = []
        for draw_number, episode in enumerate(sampled):
            piece = records[records["episode_id"] == episode].copy()
            piece["episode_id"] = "bootstrap-%d-%s" % (draw_number, episode)
            pieces.append(piece)
        bootstrap_records = pd.concat(pieces, ignore_index=True)
        summary = _summarize(bootstrap_records, config)
        for horizon, value in summary["probabilities"].items():
            probability_samples[horizon].append(value)
        # Retain right-censored draws as +inf so the bootstrap CI never discards
        # unresolved trajectories and understates waiting-time uncertainty.
        median_draws.append(
            float(summary["median_days"]) if summary["median_days"] is not None else math.inf
        )
    intervals = {
        horizon: [float(np.quantile(values, 0.025)), float(np.quantile(values, 0.975))]
        for horizon, values in probability_samples.items()
        if values
    }
    output = {"probability_95ci": intervals}
    if median_draws:
        sorted_draws = sorted(median_draws)
        n = len(sorted_draws)
        low = sorted_draws[max(0, min(n - 1, int(math.floor(0.025 * (n - 1)))))]
        high = sorted_draws[max(0, min(n - 1, int(math.ceil(0.975 * (n - 1)))))]
        if math.isfinite(low) and math.isfinite(high):
            output["median_days_95ci"] = [float(low), float(high)]
        elif math.isfinite(low):
            output["median_days_95ci"] = [float(low), None]
            output["median_days_95ci_upper_censored"] = True
        else:
            output["median_days_95ci"] = None
            output["median_days_95ci_upper_censored"] = True
    return output


def _estimate_from_landmarks(
    landmarks: pd.DataFrame,
    current: pd.Series,
    event_type: str,
    config: AnalyticsConfig,
) -> dict:
    if event_type == "recovery" and current["drawdown_from_ath"] >= -1e-12:
        return {
            "event_type": event_type,
            "status": "already_at_high",
            "p25_days": 0,
            "median_days": 0,
            "p75_days": 0,
            "probabilities": {str(h): 1.0 for h in config.probability_horizons},
            "observation_count": 0,
            "episode_count": 0,
            "event_count": 0,
            "censoring_rate": 0.0,
            "condition_level": "not_applicable",
            "confidence_grade": "high",
        }

    cohort, condition_level = _select_cohort(landmarks, current, config)
    unconditional_benchmark = _summarize(landmarks, config) if not landmarks.empty else {}
    episode_count = int(cohort["episode_id"].nunique()) if not cohort.empty else 0
    event_count = int(cohort["event_observed"].sum()) if not cohort.empty else 0
    event_episode_count = int(
        cohort.loc[cohort["event_observed"], "episode_id"].nunique()
    ) if not cohort.empty else 0
    is_exploratory = condition_level == "drawdown_exploratory"
    required_landmarks = (
        config.min_exploratory_landmarks if is_exploratory else config.min_landmark_observations
    )
    required_episodes = (
        config.min_exploratory_episodes if is_exploratory else config.min_independent_episodes
    )
    if len(cohort) < required_landmarks or episode_count < required_episodes:
        return {
            "event_type": event_type,
            "status": "insufficient_history",
            "observation_count": int(len(cohort)),
            "episode_count": episode_count,
            "event_count": event_count,
            "event_episode_count": event_episode_count,
            "condition_level": condition_level,
            "confidence_grade": "unavailable",
            "weighting_method": "equal_episode_weight_monthly_landmarks",
            "unconditional_benchmark": unconditional_benchmark,
            "forward_return_6m": _forward_return_summary(cohort, config, condition_level),
        }

    result = _summarize(cohort, config)
    weights = _episode_balanced_weights(cohort)
    censoring_rate = 1.0 - float(weights[cohort["event_observed"].to_numpy(dtype=bool)].sum() / weights.sum())
    raw_censoring_rate = 1.0 - event_count / len(cohort)
    if episode_count >= 30 and event_episode_count >= 20 and censoring_rate <= 0.40:
        confidence = "high"
    elif episode_count >= 15 and event_episode_count >= 10:
        confidence = "medium"
    else:
        confidence = "low"
    if is_exploratory:
        confidence = "low"
    result.update(
        {
            "event_type": event_type,
            "status": "ok",
            "observation_count": int(len(cohort)),
            "episode_count": episode_count,
            "event_count": event_count,
            "event_episode_count": event_episode_count,
            "censoring_rate": float(censoring_rate),
            "raw_censoring_rate": float(raw_censoring_rate),
            "weighting_method": "equal_episode_weight_monthly_landmarks",
            "effective_sample_size": float(weights.sum() ** 2 / np.square(weights).sum()),
            "condition_level": condition_level,
            "confidence_grade": confidence,
            "unconditional_benchmark": unconditional_benchmark,
        }
    )
    result["forward_return_6m"] = _forward_return_summary(cohort, config, condition_level)
    result.update(_bootstrap_intervals(cohort, config))
    interval = result.get("probability_95ci", {}).get("252")
    if interval:
        width = float(interval[1] - interval[0])
        if width > 0.50:
            result["confidence_grade"] = "low"
        elif width > 0.30 and result["confidence_grade"] == "high":
            result["confidence_grade"] = "medium"
    probability_12m = result.get("probabilities", {}).get("252")
    result["consistency_status"] = (
        "error" if result.get("median_days") is None and probability_12m is not None and probability_12m >= 0.50
        else "ok"
    )
    forward_interval = result.get("forward_return_6m", {}).get("median_95ci")
    if forward_interval and float(forward_interval[1] - forward_interval[0]) > 0.30:
        result["confidence_grade"] = "low"
    return result


def estimate_time_to_high(
    feature_frame: pd.DataFrame,
    event_type: str,
    config: AnalyticsConfig,
) -> dict:
    if feature_frame is None or feature_frame.empty:
        return {
            "status": "insufficient_history",
            "event_type": event_type,
            "confidence_grade": "unavailable",
            "estimation_scope": "own_index_history",
        }
    current = feature_frame.sort_values("trade_date").iloc[-1]
    landmarks = build_landmarks(feature_frame, event_type, config)
    result = _estimate_from_landmarks(landmarks, current, event_type, config)
    result["estimation_scope"] = "own_index_history"
    return result


def estimate_pooled_time_to_high(
    feature_frames: List[pd.DataFrame],
    current_feature_frame: pd.DataFrame,
    event_type: str,
    config: AnalyticsConfig,
) -> dict:
    """Conservative supplemental estimate for an index with sparse own history.

    All indexes in the same market family contribute monthly landmarks, while
    observations from the same calendar year share one cluster.  The result is
    never presented as the target index's own history.
    """
    pieces = []
    for source_number, frame in enumerate(feature_frames):
        if frame.empty:
            continue
        landmarks = build_landmarks(frame, event_type, config)
        if landmarks.empty:
            continue
        landmarks = landmarks.copy()
        landmarks["source_index"] = source_number
        landmarks["episode_id"] = (
            "pooled-market-year-" + landmarks["landmark_date"].dt.year.astype(str)
        )
        pieces.append(landmarks)
    if not pieces or current_feature_frame.empty:
        return {
            "event_type": event_type,
            "status": "insufficient_history",
            "estimation_scope": "pooled_market_year_cluster",
            "confidence_grade": "unavailable",
        }
    pooled = pd.concat(pieces, ignore_index=True)
    current = current_feature_frame.sort_values("trade_date").iloc[-1]
    result = _estimate_from_landmarks(pooled, current, event_type, config)
    result["estimation_scope"] = "pooled_market_year_cluster"
    result["pooled_index_count"] = len(pieces)
    result["pool_cluster_definition"] = "calendar_year_across_market_family"
    if result.get("status") == "ok":
        result["confidence_grade"] = "low"
    return result
