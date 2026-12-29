from dataclasses import replace
from typing import Dict, List, Tuple

import numpy as np
import pandas as pd

from .config import AnalyticsConfig
from .survival import _weighted_quantile, estimate_time_to_high


FORECAST_FEATURES = (
    "valuation_score",
    "drawdown_from_ath",
    "underwater_days",
    "return_20d",
    "return_60d",
    "return_12m",
    "volatility_60d",
    "ma200_gap",
)


def _episode_weights(episodes: pd.Series) -> np.ndarray:
    counts = episodes.groupby(episodes).transform("size").to_numpy(dtype=float)
    return 1.0 / np.maximum(counts, 1.0)


def _monthly_samples(features: pd.DataFrame, horizon: int) -> pd.DataFrame:
    frame = features.sort_values("trade_date").reset_index(drop=True)
    positions = (
        frame.assign(month=frame["trade_date"].dt.to_period("M"))
        .groupby("month", sort=True)
        .tail(1)
        .index.to_numpy(dtype=int)
    )
    values = frame["total_return_close"].to_numpy(dtype=float)
    rows: List[dict] = []
    for position in positions:
        end_position = int(position) + horizon
        row = frame.iloc[int(position)]
        record = {
            "position": int(position),
            "end_position": end_position,
            "date": row["trade_date"],
            "episode_id": row["drawdown_episode_id"],
            "target": (
                float(values[end_position] / values[int(position)] - 1.0)
                if end_position < len(frame)
                else np.nan
            ),
            "entry_adverse": (
                float(np.min(values[int(position) : end_position + 1] / values[int(position)] - 1.0))
                if end_position < len(frame)
                else np.nan
            ),
            "peak_to_trough": (
                float(
                    np.min(
                        values[int(position) : end_position + 1]
                        / np.maximum.accumulate(values[int(position) : end_position + 1])
                        - 1.0
                    )
                )
                if end_position < len(frame)
                else np.nan
            ),
        }
        for name in FORECAST_FEATURES:
            value = row.get(name)
            if name == "underwater_days" and pd.notna(value):
                value = np.log1p(float(value))
            record[name] = value
        rows.append(record)
    return pd.DataFrame(rows)


def _historical_path_risk(samples: pd.DataFrame, config: AnalyticsConfig) -> dict:
    """Return an explicit own-history fallback even when OOS models are sparse."""
    clean = samples.dropna(
        subset=["entry_adverse", "peak_to_trough", "episode_id"]
    ).copy()
    episode_count = int(clean["episode_id"].nunique()) if not clean.empty else 0
    if (
        len(clean) < config.forecast_min_path_samples
        or episode_count < config.forecast_min_path_episodes
    ):
        return {
            "status": "insufficient_history",
            "training_samples": int(len(clean)),
            "training_episodes": episode_count,
        }
    weights = _episode_weights(clean["episode_id"])
    weights /= weights.sum()
    adverse = clean["entry_adverse"].to_numpy(dtype=float)
    peak_to_trough = clean["peak_to_trough"].to_numpy(dtype=float)
    severe = adverse <= config.forecast_severe_drawdown_threshold
    return {
        "status": "ok",
        "horizon_trading_days": config.forward_return_horizon,
        "definition": "minimum total-return wealth relative to entry within horizon",
        "severe_drawdown_threshold": config.forecast_severe_drawdown_threshold,
        "severe_drawdown_probability": float(weights[severe].sum()),
        "entry_adverse_p10": float(_weighted_quantile(adverse, weights, 0.10)),
        "peak_to_trough_p10": float(
            _weighted_quantile(peak_to_trough, weights, 0.10)
        ),
        "probability_model": "historical_baseline",
        "quantile_model": "historical_baseline",
        "probability_model_accepted": False,
        "quantile_model_accepted": False,
        "training_samples": int(len(clean)),
        "training_episodes": episode_count,
        "fallback_reason": "conditional_oos_model_unavailable_or_not_accepted",
    }


def _usable_features(train: pd.DataFrame, current: pd.Series) -> List[str]:
    output = []
    for name in FORECAST_FEATURES:
        if pd.isna(current.get(name)):
            continue
        if train[name].notna().mean() >= 0.80 and train[name].nunique(dropna=True) >= 5:
            output.append(name)
    return output


def _prepare_matrix(
    train: pd.DataFrame, current: pd.Series, names: List[str]
) -> Tuple[pd.DataFrame, np.ndarray, np.ndarray, np.ndarray]:
    clean = train.dropna(subset=names + ["target"]).copy()
    matrix = clean[names].to_numpy(dtype=float)
    point = current[names].to_numpy(dtype=float)
    center = np.nanmedian(matrix, axis=0)
    q25 = np.nanquantile(matrix, 0.25, axis=0)
    q75 = np.nanquantile(matrix, 0.75, axis=0)
    scale = (q75 - q25) / 1.349
    fallback = np.nanstd(matrix, axis=0, ddof=1)
    scale = np.where(scale > 1e-8, scale, fallback)
    scale = np.where(scale > 1e-8, scale, 1.0)
    standardized = np.clip((matrix - center) / scale, -4.0, 4.0)
    standardized_point = np.clip((point - center) / scale, -4.0, 4.0)
    return clean, standardized, standardized_point, scale


def _predict_candidates(
    train: pd.DataFrame, current: pd.Series, config: AnalyticsConfig
) -> dict:
    names = _usable_features(train, current)
    if len(names) < config.forecast_min_features:
        return {"status": "insufficient_features", "feature_names": names}
    clean, matrix, point, _ = _prepare_matrix(train, current, names)
    if len(clean) < config.forecast_min_training_samples:
        return {"status": "insufficient_history", "training_samples": len(clean)}
    targets = clean["target"].to_numpy(dtype=float)
    base_weights = _episode_weights(clean["episode_id"])
    base_weights /= base_weights.sum()
    baseline = _weighted_quantile(targets, base_weights, 0.50)
    baseline_positive = float(base_weights[targets > 0].sum())
    adverse = clean["entry_adverse"].to_numpy(dtype=float)
    peak_to_trough = clean["peak_to_trough"].to_numpy(dtype=float)
    severe = adverse <= config.forecast_severe_drawdown_threshold
    baseline_severe = float(base_weights[severe].sum())
    baseline_adverse_p10 = _weighted_quantile(adverse, base_weights, 0.10)
    baseline_peak_to_trough_p10 = _weighted_quantile(
        peak_to_trough, base_weights, 0.10
    )

    # Ridge is deliberately fixed rather than tuned on this short history.
    design = np.column_stack([np.ones(len(matrix)), matrix])
    penalty = np.eye(design.shape[1]) * config.forecast_ridge_penalty
    penalty[0, 0] = 0.0
    weighted_design = design * np.sqrt(base_weights)[:, None]
    weighted_target = targets * np.sqrt(base_weights)
    # einsum avoids spurious floating-point warnings emitted by some Accelerate
    # builds for otherwise finite small matrix multiplications.
    gram = np.einsum("ni,nj->ij", weighted_design, weighted_design)
    rhs = np.einsum("ni,n->i", weighted_design, weighted_target)
    coefficients = np.linalg.pinv(gram + penalty) @ rhs
    if not np.isfinite(coefficients).all():
        return {"status": "numerical_failure"}
    ridge = float(np.r_[1.0, point] @ coefficients)

    distances = np.sqrt(np.mean(np.square(matrix - point), axis=1))
    neighbor_count = min(
        len(clean),
        max(config.forecast_min_neighbors, int(np.sqrt(len(clean)) * 2)),
        config.forecast_max_neighbors,
    )
    selected = np.argsort(distances)[:neighbor_count]
    selected_distances = distances[selected]
    bandwidth = max(float(np.median(selected_distances)), 0.25)
    local_weights = base_weights[selected] * np.exp(-selected_distances / bandwidth)
    local_weights /= local_weights.sum()
    local_targets = targets[selected]
    local_adverse = adverse[selected]
    local_peak_to_trough = peak_to_trough[selected]
    local_severe = severe[selected]
    effective_n = float(1.0 / np.square(local_weights).sum())
    shrinkage = effective_n / (effective_n + config.forecast_prior_strength)
    local_median = _weighted_quantile(local_targets, local_weights, 0.50)
    local_p25 = _weighted_quantile(local_targets, local_weights, 0.25)
    local_p75 = _weighted_quantile(local_targets, local_weights, 0.75)
    analog = float(shrinkage * local_median + (1.0 - shrinkage) * baseline)
    analog_positive = float(
        shrinkage * local_weights[local_targets > 0].sum()
        + (1.0 - shrinkage) * baseline_positive
    )
    analog_severe = float(
        shrinkage * local_weights[local_severe].sum()
        + (1.0 - shrinkage) * baseline_severe
    )
    local_adverse_p10 = _weighted_quantile(local_adverse, local_weights, 0.10)
    local_peak_to_trough_p10 = _weighted_quantile(
        local_peak_to_trough, local_weights, 0.10
    )
    analog_adverse_p10 = float(
        shrinkage * local_adverse_p10
        + (1.0 - shrinkage) * baseline_adverse_p10
    )
    analog_peak_to_trough_p10 = float(
        shrinkage * local_peak_to_trough_p10
        + (1.0 - shrinkage) * baseline_peak_to_trough_p10
    )
    ensemble = float((ridge + analog) / 2.0)
    lower_clip = _weighted_quantile(targets, base_weights, 0.10)
    upper_clip = _weighted_quantile(targets, base_weights, 0.90)
    baseline_p25 = _weighted_quantile(targets, base_weights, 0.25)
    baseline_p75 = _weighted_quantile(targets, base_weights, 0.75)
    shrunk_p25 = float(np.clip(shrinkage * local_p25 + (1.0 - shrinkage) * baseline_p25, lower_clip, upper_clip))
    shrunk_p75 = float(np.clip(shrinkage * local_p75 + (1.0 - shrinkage) * baseline_p75, lower_clip, upper_clip))
    if shrunk_p25 > shrunk_p75:
        shrunk_p25, shrunk_p75 = shrunk_p75, shrunk_p25
    candidates = {
        "historical_median": float(baseline),
        "ridge": float(np.clip(ridge, lower_clip, upper_clip)),
        "continuous_analog": float(np.clip(analog, lower_clip, upper_clip)),
        "ridge_analog_ensemble": float(np.clip(ensemble, lower_clip, upper_clip)),
    }
    return {
        "status": "ok",
        "candidates": candidates,
        "positive_probability": analog_positive,
        "baseline_positive_probability": baseline_positive,
        "severe_drawdown_probability": analog_severe,
        "baseline_severe_drawdown_probability": baseline_severe,
        "entry_adverse_p10": analog_adverse_p10,
        "baseline_entry_adverse_p10": float(baseline_adverse_p10),
        "peak_to_trough_p10": analog_peak_to_trough_p10,
        "baseline_peak_to_trough_p10": float(baseline_peak_to_trough_p10),
        "analog_p25": shrunk_p25,
        "analog_p75": shrunk_p75,
        "effective_neighbor_count": effective_n,
        "neighbor_count": int(neighbor_count),
        "training_samples": int(len(clean)),
        "training_episodes": int(clean["episode_id"].nunique()),
        "feature_names": names,
        "shrinkage_to_local": float(shrinkage),
    }


def robust_forward_forecast(features: pd.DataFrame, config: AnalyticsConfig) -> Dict:
    """Six-month champion/challenger forecast with genuinely prior-only OOS tests."""
    if features is None or features.empty:
        return {
            "status": "insufficient_history",
            "path_risk": {"status": "insufficient_history"},
        }
    frame = features.sort_values("trade_date").reset_index(drop=True)
    samples = _monthly_samples(frame, config.forward_return_horizon)
    mature = samples.dropna(subset=["target"]).copy()
    historical_path_risk = _historical_path_risk(mature, config)
    if len(frame) < 6 * 252 or len(mature) < config.forecast_min_training_samples:
        return {
            "status": "insufficient_history",
            "path_risk": historical_path_risk,
        }

    # Semiannual OOS origins avoid counting overlapping six-month outcomes as
    # independent evidence. Training outcomes must have matured before each origin.
    origins = samples[samples["position"] >= 5 * 252]
    selected_origins = []
    last_position = -10**9
    for _, origin in origins.iterrows():
        if origin["position"] + config.forward_return_horizon >= len(frame):
            continue
        if int(origin["position"]) - last_position < config.forward_return_horizon:
            continue
        selected_origins.append(origin)
        last_position = int(origin["position"])

    records = []
    values = frame["total_return_close"].to_numpy(dtype=float)
    diagnostic_config = replace(
        config, bootstrap_iterations=0, walk_forward_points=0
    )
    for origin in selected_origins:
        position = int(origin["position"])
        training = mature[mature["end_position"] <= position]
        prediction = _predict_candidates(training, origin, config)
        if prediction.get("status") != "ok":
            continue
        actual = float(values[position + config.forward_return_horizon] / values[position] - 1.0)
        record = {"actual": actual}
        record.update(prediction["candidates"])
        record["positive_probability"] = prediction["positive_probability"]
        record["baseline_positive_probability"] = prediction["baseline_positive_probability"]
        record["actual_entry_adverse"] = float(origin["entry_adverse"])
        record["actual_peak_to_trough"] = float(origin["peak_to_trough"])
        record["actual_severe_drawdown"] = float(
            origin["entry_adverse"] <= config.forecast_severe_drawdown_threshold
        )
        record["severe_drawdown_probability"] = prediction[
            "severe_drawdown_probability"
        ]
        record["baseline_severe_drawdown_probability"] = prediction[
            "baseline_severe_drawdown_probability"
        ]
        record["entry_adverse_p10"] = prediction["entry_adverse_p10"]
        record["baseline_entry_adverse_p10"] = prediction[
            "baseline_entry_adverse_p10"
        ]
        record["peak_to_trough_p10"] = prediction["peak_to_trough_p10"]
        record["baseline_peak_to_trough_p10"] = prediction[
            "baseline_peak_to_trough_p10"
        ]
        legacy = estimate_time_to_high(
            frame.iloc[: position + 1], "confirmed_high", diagnostic_config
        ).get("forward_return_6m", {})
        record["legacy_bucket"] = (
            float(legacy["median"])
            if legacy.get("status") == "ok" and legacy.get("median") is not None
            else np.nan
        )
        records.append(record)
    if len(records) < config.forecast_min_oos_predictions:
        return {
            "status": "insufficient_oos_predictions",
            "oos_prediction_count": len(records),
            "path_risk": historical_path_risk,
        }
    validation_all = pd.DataFrame(records)
    legacy_count = int(validation_all["legacy_bucket"].notna().sum())
    if legacy_count >= config.forecast_min_oos_predictions:
        validation = validation_all.dropna(subset=["legacy_bucket"]).reset_index(drop=True)
    else:
        validation = validation_all
    actual = validation["actual"].to_numpy(dtype=float)
    model_names = ["historical_median", "ridge", "continuous_analog", "ridge_analog_ensemble"]
    if legacy_count >= config.forecast_min_oos_predictions:
        model_names.append("legacy_bucket")
    metrics = {}
    baseline_errors = actual - validation["historical_median"].to_numpy(dtype=float)
    baseline_mae = float(np.mean(np.abs(baseline_errors)))
    baseline_mse = float(np.mean(np.square(baseline_errors)))
    for name in model_names:
        predicted = validation[name].to_numpy(dtype=float)
        errors = actual - predicted
        metrics[name] = {
            "mae": float(np.mean(np.abs(errors))),
            "rmse": float(np.sqrt(np.mean(np.square(errors)))),
            "direction_accuracy": float(np.mean((predicted >= 0) == (actual >= 0))),
            "oos_r2_vs_historical_median": (
                None if baseline_mse <= 1e-12 else float(1.0 - np.mean(np.square(errors)) / baseline_mse)
            ),
        }
    challengers = [name for name in model_names if name != "historical_median"]
    winner = min(challengers, key=lambda name: metrics[name]["mae"])
    improvement = 1.0 - metrics[winner]["mae"] / baseline_mae if baseline_mae > 1e-12 else 0.0
    midpoint = len(validation) // 2
    subperiod_improvements = []
    for section in (validation.iloc[:midpoint], validation.iloc[midpoint:]):
        section_actual = section["actual"].to_numpy(dtype=float)
        section_baseline = section["historical_median"].to_numpy(dtype=float)
        section_winner = section[winner].to_numpy(dtype=float)
        baseline_section_mae = float(np.mean(np.abs(section_actual - section_baseline)))
        winner_section_mae = float(np.mean(np.abs(section_actual - section_winner)))
        subperiod_improvements.append(
            0.0
            if baseline_section_mae <= 1e-12
            else float(1.0 - winner_section_mae / baseline_section_mae)
        )
    accepted = (
        improvement >= config.forecast_min_mae_improvement
        and (metrics[winner]["oos_r2_vs_historical_median"] or 0.0) > 0
        and metrics[winner]["direction_accuracy"]
        >= metrics["historical_median"]["direction_accuracy"]
        and min(subperiod_improvements) > 0
    )
    champion = winner if accepted else "historical_median"

    current = samples.iloc[-1].copy()
    final_prediction = _predict_candidates(mature, current, config)
    if final_prediction.get("status") != "ok":
        return {
            "status": "current_prediction_unavailable",
            "validation": metrics,
            "path_risk": historical_path_risk,
        }
    current_candidates = dict(final_prediction["candidates"])
    current_legacy = estimate_time_to_high(
        frame, "confirmed_high", diagnostic_config
    ).get("forward_return_6m", {})
    if current_legacy.get("status") == "ok" and current_legacy.get("median") is not None:
        current_candidates["legacy_bucket"] = float(current_legacy["median"])
    if champion not in current_candidates:
        champion = "historical_median"
        accepted = False
    point = float(current_candidates[champion])
    residuals = actual - validation[champion].to_numpy(dtype=float)
    probability = validation["positive_probability"].to_numpy(dtype=float)
    baseline_probability = validation["baseline_positive_probability"].to_numpy(dtype=float)
    outcomes = (actual > 0).astype(float)
    brier = float(np.mean(np.square(probability - outcomes)))
    baseline_brier = float(np.mean(np.square(baseline_probability - outcomes)))
    probability_skill = None if baseline_brier <= 1e-12 else float(1.0 - brier / baseline_brier)
    half_prob = len(outcomes) // 2
    prob_subperiod_skills: List[float] = []
    if half_prob >= 4:
        for sl in (slice(0, half_prob), slice(half_prob, len(outcomes))):
            sub_base = float(np.mean(np.square(baseline_probability[sl] - outcomes[sl])))
            sub_mod = float(np.mean(np.square(probability[sl] - outcomes[sl])))
            if sub_base > 1e-12:
                prob_subperiod_skills.append(float(1.0 - sub_mod / sub_base))
    probability_model_accepted = bool(
        probability_skill is not None
        and probability_skill > 0
        and len(prob_subperiod_skills) == 2
        and min(prob_subperiod_skills) > 0
    )
    current_probability = (
        final_prediction["positive_probability"]
        if probability_model_accepted
        else final_prediction["baseline_positive_probability"]
    )
    severe_outcomes = validation["actual_severe_drawdown"].to_numpy(dtype=float)
    severe_probability = validation["severe_drawdown_probability"].to_numpy(dtype=float)
    severe_baseline_probability = validation[
        "baseline_severe_drawdown_probability"
    ].to_numpy(dtype=float)
    severe_brier = float(np.mean(np.square(severe_probability - severe_outcomes)))
    severe_baseline_brier = float(
        np.mean(np.square(severe_baseline_probability - severe_outcomes))
    )
    severe_brier_skill = (
        None
        if severe_baseline_brier <= 1e-12
        else float(1.0 - severe_brier / severe_baseline_brier)
    )

    def pinball(actual_values: np.ndarray, predicted_values: np.ndarray, quantile: float) -> float:
        residual = actual_values - predicted_values
        return float(np.mean(np.maximum(quantile * residual, (quantile - 1.0) * residual)))

    actual_adverse = validation["actual_entry_adverse"].to_numpy(dtype=float)
    analog_adverse_p10 = validation["entry_adverse_p10"].to_numpy(dtype=float)
    baseline_adverse_p10 = validation["baseline_entry_adverse_p10"].to_numpy(dtype=float)
    adverse_pinball = pinball(actual_adverse, analog_adverse_p10, 0.10)
    adverse_baseline_pinball = pinball(actual_adverse, baseline_adverse_p10, 0.10)
    adverse_pinball_skill = (
        None
        if adverse_baseline_pinball <= 1e-12
        else float(1.0 - adverse_pinball / adverse_baseline_pinball)
    )
    severe_subperiod_improvements = []
    adverse_subperiod_improvements = []
    for section in (validation.iloc[:midpoint], validation.iloc[midpoint:]):
        section_outcome = section["actual_severe_drawdown"].to_numpy(dtype=float)
        model_brier = float(
            np.mean(
                np.square(
                    section["severe_drawdown_probability"].to_numpy(dtype=float)
                    - section_outcome
                )
            )
        )
        base_brier = float(
            np.mean(
                np.square(
                    section["baseline_severe_drawdown_probability"].to_numpy(dtype=float)
                    - section_outcome
                )
            )
        )
        severe_subperiod_improvements.append(
            0.0 if base_brier <= 1e-12 else float(1.0 - model_brier / base_brier)
        )
        section_actual = section["actual_entry_adverse"].to_numpy(dtype=float)
        model_loss = pinball(
            section_actual, section["entry_adverse_p10"].to_numpy(dtype=float), 0.10
        )
        base_loss = pinball(
            section_actual,
            section["baseline_entry_adverse_p10"].to_numpy(dtype=float),
            0.10,
        )
        adverse_subperiod_improvements.append(
            0.0 if base_loss <= 1e-12 else float(1.0 - model_loss / base_loss)
        )
    severe_model_accepted = bool(
        severe_brier_skill is not None
        and severe_brier_skill > 0
        and min(severe_subperiod_improvements) > 0
    )
    adverse_quantile_model_accepted = bool(
        adverse_pinball_skill is not None
        and adverse_pinball_skill > 0
        and min(adverse_subperiod_improvements) > 0
    )
    current_severe_probability = (
        final_prediction["severe_drawdown_probability"]
        if severe_model_accepted
        else final_prediction["baseline_severe_drawdown_probability"]
    )
    current_adverse_p10 = (
        final_prediction["entry_adverse_p10"]
        if adverse_quantile_model_accepted
        else final_prediction["baseline_entry_adverse_p10"]
    )
    current_peak_to_trough_p10 = (
        final_prediction["peak_to_trough_p10"]
        if adverse_quantile_model_accepted
        else final_prediction["baseline_peak_to_trough_p10"]
    )
    # Signed residuals retain asymmetric downside/upside errors.  The previous
    # absolute-residual interval forced symmetry and could hide a heavier left tail.
    interval_80 = [
        float(point + np.quantile(residuals, 0.10)),
        float(point + np.quantile(residuals, 0.90)),
    ]
    interval_95 = [
        float(point + np.quantile(residuals, 0.025)),
        float(point + np.quantile(residuals, 0.975)),
    ]
    return {
        "status": "ok",
        "horizon_trading_days": config.forward_return_horizon,
        "champion_model": champion,
        "challenger_winner": winner,
        "challenger_accepted": bool(accepted),
        "challenger_mae_improvement": float(improvement),
        "challenger_subperiod_mae_improvements": subperiod_improvements,
        "expected_return": point,
        "baseline_expected_return": float(current_candidates["historical_median"]),
        "positive_probability": float(current_probability),
        "baseline_positive_probability": float(final_prediction["baseline_positive_probability"]),
        "prediction_interval_80": interval_80,
        "prediction_interval_95": interval_95,
        "prediction_interval_method": "signed_non_overlapping_oos_residual_quantiles",
        "analog_p25": final_prediction["analog_p25"],
        "analog_p75": final_prediction["analog_p75"],
        "effective_neighbor_count": final_prediction["effective_neighbor_count"],
        "training_samples": final_prediction["training_samples"],
        "training_episodes": final_prediction["training_episodes"],
        "feature_names": final_prediction["feature_names"],
        "oos_prediction_count": int(len(validation)),
        "legacy_bucket_oos_prediction_count": legacy_count,
        "oos_non_overlapping": True,
        "candidate_model_count": len(challengers),
        "metrics": metrics,
        "probability_brier_score": brier,
        "probability_baseline_brier_score": baseline_brier,
        "probability_brier_skill": probability_skill,
        "path_risk": {
            "status": "ok",
            "horizon_trading_days": config.forward_return_horizon,
            "definition": "minimum total-return wealth relative to entry within horizon",
            "severe_drawdown_threshold": config.forecast_severe_drawdown_threshold,
            "severe_drawdown_probability": float(current_severe_probability),
            "baseline_severe_drawdown_probability": float(
                final_prediction["baseline_severe_drawdown_probability"]
            ),
            "entry_adverse_p10": float(current_adverse_p10),
            "baseline_entry_adverse_p10": float(
                final_prediction["baseline_entry_adverse_p10"]
            ),
            "peak_to_trough_p10": float(current_peak_to_trough_p10),
            "probability_model": (
                "continuous_analog" if severe_model_accepted else "historical_baseline"
            ),
            "quantile_model": (
                "continuous_analog"
                if adverse_quantile_model_accepted
                else "historical_baseline"
            ),
            "probability_model_accepted": severe_model_accepted,
            "quantile_model_accepted": adverse_quantile_model_accepted,
            "probability_brier_score": severe_brier,
            "probability_baseline_brier_score": severe_baseline_brier,
            "probability_brier_skill": severe_brier_skill,
            "probability_subperiod_improvements": severe_subperiod_improvements,
            "quantile_pinball_loss": adverse_pinball,
            "quantile_baseline_pinball_loss": adverse_baseline_pinball,
            "quantile_pinball_skill": adverse_pinball_skill,
            "quantile_subperiod_improvements": adverse_subperiod_improvements,
            "training_samples": final_prediction["training_samples"],
            "training_episodes": final_prediction["training_episodes"],
        },
        "data_vintage_warning": "latest_revised_backfill_not_true_point_in_time",
    }
