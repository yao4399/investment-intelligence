from typing import Optional
from bisect import bisect_left, insort

import numpy as np
import pandas as pd

from .config import AnalyticsConfig


VALUATION_METRICS = ("pe_ttm", "pb_lf", "ps_ttm", "dividend_yield_ttm")


def historical_percentile(series: pd.Series, window: Optional[int], minimum: int) -> pd.Series:
    """Point-in-time percentile; every row only sees that row and prior rows."""
    values = pd.to_numeric(series, errors="coerce").to_numpy(dtype=float)
    output = np.full(len(series), np.nan, dtype=float)
    for position, current in enumerate(values):
        if not np.isfinite(current):
            continue
        start = 0 if window is None else max(0, position - window + 1)
        clean = values[start : position + 1]
        clean = clean[np.isfinite(clean)]
        if len(clean) < minimum:
            continue
        if len(clean) == 1:
            output[position] = 0.5
            continue
        less = int(np.count_nonzero(clean < current))
        equal = int(np.count_nonzero(clean == current))
        output[position] = (less + (equal - 1.0) / 2.0) / (len(clean) - 1.0)
    return pd.Series(output, index=series.index)


def observation_percentile(
    series: pd.Series,
    observation_ids: pd.Series,
    window: Optional[int],
    minimum: int,
) -> tuple:
    """Percentiles on distinct source observations, then map to daily rows.

    Monthly US PE is carried forward for display, but each month must count once
    rather than once per trading day. Daily CSI observations remain unchanged.
    """
    working = pd.DataFrame(
        {"value": pd.to_numeric(series, errors="coerce"), "observation_id": observation_ids}
    )
    # Update the visible vintage only while walking forward. A later revision
    # must never be mapped back onto an earlier daily feature row.
    visible = {}
    ordered_keys = []
    output, counts = [], []
    for position, (value, observation_id) in enumerate(working.itertuples(index=False, name=None)):
        row_window = window.iloc[position] if isinstance(window, pd.Series) else window
        row_minimum = minimum.iloc[position] if isinstance(minimum, pd.Series) else minimum
        if pd.isna(observation_id) or not np.isfinite(value):
            output.append(np.nan)
            counts.append(0)
            continue
        observation_id = str(observation_id)
        if observation_id not in visible:
            insort(ordered_keys, observation_id)
        visible[observation_id] = value
        keys = ordered_keys
        keys = keys if row_window is None else keys[-int(row_window):]
        clean = np.array([visible[key] for key in keys], dtype=float)
        count = len(clean)
        counts.append(count)
        output.append(
            np.nan if count < row_minimum else 0.5 if count == 1 else
            (np.count_nonzero(clean < value) + (np.count_nonzero(clean == value) - 1) / 2)
            / (count - 1)
        )
    return pd.Series(output, index=series.index), pd.Series(counts, index=series.index)


def add_features(frame: pd.DataFrame, config: AnalyticsConfig) -> pd.DataFrame:
    if frame.empty:
        return frame.copy()
    result = frame.sort_values("trade_date").reset_index(drop=True).copy()
    segment_id = result["trade_date"].diff().dt.days.gt(config.max_calendar_gap_days).cumsum()
    latest_segment = int(segment_id.iloc[-1])
    dropped_disconnected_rows = int((segment_id != latest_segment).sum())
    result = result.loc[segment_id == latest_segment].reset_index(drop=True).copy()
    result["series_segment_id"] = latest_segment
    result["series_segment_start"] = result["trade_date"].iloc[0]
    result["dropped_disconnected_rows"] = dropped_disconnected_rows

    observation_ids = result.get("valuation_as_of_date", result["trade_date"])
    observation_ids = observation_ids.fillna(result["trade_date"].dt.strftime("%Y-%m-%d"))
    seen_dates, ordered_dates, sorted_gaps, monthly_flags = set(), [], [], []
    parsed_dates = pd.to_datetime(observation_ids, errors="coerce")
    for date in parsed_dates:
        if pd.notna(date) and date not in seen_dates:
            seen_dates.add(date)
            day = date.toordinal()
            insertion = bisect_left(ordered_dates, day)
            if 0 < insertion < len(ordered_dates):
                sorted_gaps.remove(ordered_dates[insertion] - ordered_dates[insertion - 1])
            if insertion > 0:
                insort(sorted_gaps, day - ordered_dates[insertion - 1])
            if insertion < len(ordered_dates):
                insort(sorted_gaps, ordered_dates[insertion] - day)
            ordered_dates.insert(insertion, day)
        n = len(sorted_gaps)
        median = (sorted_gaps[n // 2] + sorted_gaps[(n - 1) // 2]) / 2 if n else 0
        monthly_flags.append(median >= 20)
    monthly_valuation = pd.Series(monthly_flags, index=result.index)
    result["valuation_observation_frequency"] = np.where(monthly_valuation, "monthly", "daily")
    expanding_minimum = pd.Series(np.where(monthly_valuation, 36, config.min_percentile_observations), index=result.index)
    for metric in VALUATION_METRICS:
        percentile, count = observation_percentile(
            result[metric], observation_ids, None, expanding_minimum
        )
        result[metric + "_percentile_expanding"] = percentile
        result[metric + "_observations_expanding"] = count
        for years in config.percentile_years:
            window = pd.Series(np.where(monthly_valuation, years * 12, years * 252), index=result.index)
            minimum = pd.Series(np.where(monthly_valuation, max(36, years * 6), config.min_percentile_observations), index=result.index)
            percentile, count = observation_percentile(
                result[metric], observation_ids, window, minimum
            )
            result["%s_percentile_%sy" % (metric, years)] = percentile
            result["%s_observations_%sy" % (metric, years)] = count

    score_components = pd.DataFrame(index=result.index)
    score_components["pe"] = result["pe_ttm_percentile_10y"]
    score_components["pb"] = result["pb_lf_percentile_10y"]
    score_components["ps"] = result["ps_ttm_percentile_10y"]
    score_components["dividend"] = 1.0 - result["dividend_yield_ttm_percentile_10y"]
    result["valuation_metric_coverage"] = score_components.notna().sum(axis=1)
    result["valuation_score"] = score_components.median(axis=1, skipna=True) * 100.0
    result.loc[
        result["valuation_metric_coverage"] < config.min_valuation_metrics,
        "valuation_score",
    ] = np.nan
    result["earnings_yield"] = np.where(
        pd.to_numeric(result["pe_ttm"], errors="coerce") > 0,
        1.0 / pd.to_numeric(result["pe_ttm"], errors="coerce"),
        np.nan,
    )
    risk_free = pd.to_numeric(
        result.get("risk_free_10y", pd.Series(np.nan, index=result.index)),
        errors="coerce",
    )
    result["erp"] = result["earnings_yield"] - risk_free
    rf_ids = result.get("risk_free_as_of_date", result["trade_date"])
    rf_ids = rf_ids.fillna(result["trade_date"].dt.strftime("%Y-%m-%d"))
    erp_ids = pd.Series(
        np.where(monthly_valuation, observation_ids, rf_ids),
        index=result.index,
    )
    for years in config.percentile_years:
        erp_window = pd.Series(np.where(monthly_valuation, years * 12, years * 252), index=result.index)
        erp_minimum = pd.Series(
            np.where(monthly_valuation, max(36, years * 6), config.min_percentile_observations),
            index=result.index,
        )
        percentile, count = observation_percentile(
            result["erp"], erp_ids, erp_window, erp_minimum
        )
        result["erp_percentile_%sy" % years] = percentile
        result["erp_observations_%sy" % years] = count

    tr = result["total_return_close"].astype(float)
    running_peak = tr.cummax()
    result["running_high"] = running_peak
    result["drawdown_from_ath"] = tr / running_peak - 1.0
    is_high = tr >= running_peak * (1.0 - 1e-12)
    last_high_position = 0
    underwater = []
    peak_dates = []
    for position, high in enumerate(is_high):
        if high:
            last_high_position = position
        underwater.append(position - last_high_position)
        peak_dates.append(result.loc[last_high_position, "trade_date"].strftime("%Y-%m-%d"))
    result["underwater_days"] = underwater
    result["peak_reference_date"] = peak_dates
    active_episode = None
    episode_ids = []
    for position, drawdown in enumerate(result["drawdown_from_ath"]):
        if active_episode is None and drawdown <= config.episode_start_drawdown:
            active_episode = "drawdown-%s" % result.loc[position, "peak_reference_date"]
        if active_episode is not None and drawdown >= -1e-12:
            active_episode = None
        episode_ids.append(
            active_episode
            if active_episode is not None
            else "near-high-%s" % result.loc[position, "trade_date"].year
        )
    result["drawdown_episode_id"] = episode_ids
    result["ma200_gap"] = tr / tr.rolling(200, min_periods=100).mean() - 1.0
    ma60 = tr.rolling(60, min_periods=40).mean()
    result["ma60_gap"] = tr / ma60 - 1.0
    result["return_20d"] = tr.pct_change(20)
    result["return_60d"] = tr.pct_change(60)
    above_ma60 = (tr > ma60).astype(float).where(ma60.notna())
    result["trend_positive_share_20d"] = above_ma60.rolling(20, min_periods=10).mean()
    result["return_12m"] = tr.pct_change(252)
    result["volatility_60d"] = tr.pct_change().rolling(60, min_periods=40).std() * np.sqrt(252)
    return result


def valuation_label(score: float) -> str:
    if pd.isna(score):
        return "数据不足"
    if score < 20:
        return "极低"
    if score < 40:
        return "偏低"
    if score < 60:
        return "中性"
    if score < 80:
        return "偏高"
    return "极高"
