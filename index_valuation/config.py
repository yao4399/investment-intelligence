from dataclasses import dataclass
from typing import Tuple


@dataclass(frozen=True)
class AnalyticsConfig:
    """Versioned calculation parameters.

    Changing a field that affects results should also change the corresponding
    version string so historical reports remain auditable.
    """

    feature_version: str = "valuation-trend-cn-drawdown-vintage-erp-v10"
    event_definition_version: str = "confirmed-high-v2"
    model_version: str = "km-v7-plus-frozen-live-calibration-v2"
    percentile_years: Tuple[int, ...] = (5, 10)
    min_percentile_observations: int = 252
    min_valuation_metrics: int = 1
    confirmed_high_epsilon: float = 0.005
    confirmed_high_days: int = 2
    min_landmark_observations: int = 30
    min_independent_episodes: int = 8
    min_exploratory_landmarks: int = 12
    min_exploratory_episodes: int = 3
    bootstrap_iterations: int = 500
    bootstrap_seed: int = 20260809
    probability_horizons: Tuple[int, ...] = (63, 126, 252, 504, 756)
    forward_return_horizon: int = 126
    max_rmst_days: int = 1260
    max_calendar_gap_days: int = 30
    max_trimmed_stub_rows_without_quality_penalty: int = 10
    episode_start_drawdown: float = -0.05
    walk_forward_points: int = 12
    forecast_min_features: int = 5
    forecast_min_training_samples: int = 60
    forecast_min_neighbors: int = 18
    forecast_max_neighbors: int = 48
    forecast_prior_strength: float = 12.0
    forecast_ridge_penalty: float = 10.0
    forecast_min_oos_predictions: int = 16
    forecast_min_mae_improvement: float = 0.05
    forecast_severe_drawdown_threshold: float = -0.10
    forecast_min_path_samples: int = 24
    forecast_min_path_episodes: int = 6
    cn_medium_drawdown_threshold: float = -0.15
    cn_deep_drawdown_threshold: float = -0.20
    cn_extreme_drawdown_threshold: float = -0.30
    shadow_min_trade_dates: int = 126
    shadow_min_calendar_months: int = 6
    shadow_min_fresh_observation_share: float = 0.80
    shadow_max_price_revision_rate: float = 0.01
    shadow_max_valuation_revision_rate: float = 0.05
    live_calibration_min_mature_6m_origins: int = 24
    live_calibration_min_non_overlapping_origins: int = 6
    live_calibration_min_subwindow_origins: int = 3
