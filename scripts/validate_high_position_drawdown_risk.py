#!/usr/bin/env python3
"""Validate whether fragile high-position states predict six-month path risk.

This is deliberately a diagnostic, not a fitted production model.  Thresholds
are fixed before looking at results and six-month origins are sampled only in
January and July.  Cross-correlated indexes are also collapsed to one market
observation per calendar origin so the report does not pretend that every
industry index is independent evidence.
"""

import argparse
import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from index_valuation.config import AnalyticsConfig
from index_valuation.features import add_features, historical_percentile


HORIZON = 126
NEAR_HIGH_THRESHOLD = -0.05
EXPENSIVE_PERCENTILE = 70.0
ELEVATED_VOL_PERCENTILE = 0.70
SEVERE_DRAWDOWN = -0.10
DEEP_DRAWDOWN = -0.15


def _six_month_samples(raw: pd.DataFrame) -> pd.DataFrame:
    records = []
    for index_id, group in raw.groupby("index_id"):
        features = add_features(
            group.sort_values("trade_date"), AnalyticsConfig()
        ).reset_index(drop=True)
        features["volatility_percentile_expanding"] = historical_percentile(
            features["volatility_60d"], None, 252
        )
        month_ends = (
            features.assign(month=features["trade_date"].dt.to_period("M"))
            .groupby("month", sort=True)
            .tail(1)
        )
        # January/July outcomes do not overlap at a 126-trading-day horizon.
        month_ends = month_ends[month_ends["trade_date"].dt.month.isin([1, 7])]
        values = features["total_return_close"].to_numpy(dtype=float)
        for position, row in month_ends.iterrows():
            end = int(position) + HORIZON
            required = [
                "valuation_score",
                "drawdown_from_ath",
                "return_20d",
                "return_60d",
                "trend_positive_share_20d",
                "volatility_percentile_expanding",
            ]
            if end >= len(features) or any(pd.isna(row[name]) for name in required):
                continue
            future = values[int(position) : end + 1]
            entry = float(values[int(position)])
            running_peak = np.maximum.accumulate(future)
            entry_adverse = float(np.min(future / entry - 1.0))
            peak_to_trough = float(np.min(future / running_peak - 1.0))
            near_high = float(row["drawdown_from_ath"]) >= NEAR_HIGH_THRESHOLD
            expensive = float(row["valuation_score"]) >= EXPENSIVE_PERCENTILE
            trend_weak = not (
                float(row["return_20d"]) > 0
                and float(row["return_60d"]) > 0
                and float(row["trend_positive_share_20d"]) >= 0.60
            )
            vol_elevated = (
                float(row["volatility_percentile_expanding"])
                >= ELEVATED_VOL_PERCENTILE
            )
            records.append(
                {
                    "market": str(row["market"]),
                    "index_id": str(index_id),
                    "origin_month": str(row["trade_date"].to_period("M")),
                    "origin_date": row["trade_date"].strftime("%Y-%m-%d"),
                    "valuation_score": float(row["valuation_score"]),
                    "drawdown_from_ath": float(row["drawdown_from_ath"]),
                    "near_high": bool(near_high),
                    "expensive": bool(expensive),
                    "trend_weak": bool(trend_weak),
                    "vol_elevated": bool(vol_elevated),
                    "high_fragility": bool(
                        near_high and expensive and (trend_weak or vol_elevated)
                    ),
                    "forward_return_6m": float(future[-1] / entry - 1.0),
                    "entry_adverse_6m": entry_adverse,
                    "peak_to_trough_6m": peak_to_trough,
                    "severe_entry_drawdown": bool(entry_adverse <= SEVERE_DRAWDOWN),
                    "deep_entry_drawdown": bool(entry_adverse <= DEEP_DRAWDOWN),
                }
            )
    return pd.DataFrame(records)


def _safe_quantile(values: pd.Series, quantile: float):
    return None if values.empty else round(float(values.quantile(quantile)), 6)


def _state_summary(frame: pd.DataFrame, mask: pd.Series) -> dict:
    selected = frame[mask].copy()
    if selected.empty:
        return {"index_origin_count": 0, "independent_calendar_origins": 0}
    calendar = selected.groupby("origin_month", as_index=False).agg(
        forward_return_6m=("forward_return_6m", "median"),
        entry_adverse_6m=("entry_adverse_6m", "median"),
        peak_to_trough_6m=("peak_to_trough_6m", "median"),
        severe_entry_drawdown=("severe_entry_drawdown", "mean"),
        deep_entry_drawdown=("deep_entry_drawdown", "mean"),
    )
    midpoint = len(calendar) // 2
    subperiods = []
    for section in (calendar.iloc[:midpoint], calendar.iloc[midpoint:]):
        subperiods.append(
            {
                "origin_count": int(len(section)),
                "severe_drawdown_rate": (
                    None
                    if section.empty
                    else round(float(section["severe_entry_drawdown"].mean()), 6)
                ),
                "median_entry_adverse_6m": (
                    None
                    if section.empty
                    else round(float(section["entry_adverse_6m"].median()), 6)
                ),
            }
        )
    return {
        "index_origin_count": int(len(selected)),
        "independent_calendar_origins": int(len(calendar)),
        "first_origin": str(calendar["origin_month"].min()),
        "last_origin": str(calendar["origin_month"].max()),
        "median_forward_return_6m": _safe_quantile(calendar["forward_return_6m"], 0.50),
        "p25_forward_return_6m": _safe_quantile(calendar["forward_return_6m"], 0.25),
        "median_entry_adverse_6m": _safe_quantile(calendar["entry_adverse_6m"], 0.50),
        "p10_entry_adverse_6m": _safe_quantile(calendar["entry_adverse_6m"], 0.10),
        "median_peak_to_trough_6m": _safe_quantile(calendar["peak_to_trough_6m"], 0.50),
        "severe_drawdown_rate": round(float(calendar["severe_entry_drawdown"].mean()), 6),
        "deep_drawdown_rate": round(float(calendar["deep_entry_drawdown"].mean()), 6),
        "subperiods": subperiods,
    }


def _compare(frame: pd.DataFrame, column: str) -> dict:
    exposed = _state_summary(frame, frame[column])
    other = _state_summary(frame, ~frame[column])
    severe_uplift = None
    p10_difference = None
    if exposed.get("severe_drawdown_rate") is not None and other.get("severe_drawdown_rate") is not None:
        severe_uplift = round(
            exposed["severe_drawdown_rate"] - other["severe_drawdown_rate"], 6
        )
    if exposed.get("p10_entry_adverse_6m") is not None and other.get("p10_entry_adverse_6m") is not None:
        p10_difference = round(
            exposed["p10_entry_adverse_6m"] - other["p10_entry_adverse_6m"], 6
        )
    stable = False
    if exposed.get("independent_calendar_origins", 0) >= 16 and other.get("independent_calendar_origins", 0) >= 16:
        pairs = zip(exposed.get("subperiods", []), other.get("subperiods", []))
        directions = []
        for left, right in pairs:
            if left["origin_count"] < 6 or right["origin_count"] < 6:
                directions.append(False)
            else:
                directions.append(
                    left["severe_drawdown_rate"] >= right["severe_drawdown_rate"]
                    and left["median_entry_adverse_6m"] <= right["median_entry_adverse_6m"]
                )
        stable = bool(all(directions))
    return {
        "exposed": exposed,
        "other": other,
        "severe_drawdown_probability_uplift": severe_uplift,
        "p10_entry_adverse_difference": p10_difference,
        "direction_stable_in_both_subperiods": stable,
    }


def run(input_path: str) -> dict:
    raw = pd.read_csv(input_path, low_memory=False)
    raw["trade_date"] = pd.to_datetime(raw["trade_date"])
    samples = _six_month_samples(raw)
    markets = {}
    for market, group in samples.groupby("market"):
        comparisons = {
            state: _compare(group.reset_index(drop=True), state)
            for state in [
                "near_high",
                "expensive",
                "trend_weak",
                "vol_elevated",
                "high_fragility",
            ]
        }
        fragile = comparisons["high_fragility"]
        include = bool(
            fragile["direction_stable_in_both_subperiods"]
            and (fragile["severe_drawdown_probability_uplift"] or 0.0) >= 0.05
            and (fragile["p10_entry_adverse_difference"] or 0.0) <= -0.02
        )
        markets[market] = {
            "comparisons": comparisons,
            "decision": {
                "validated_for_production_penalty": include,
                "minimum_gate": (
                    "at least 16 independent calendar origins per side; worse severe-drawdown "
                    "probability and median adverse excursion in both subperiods; at least +5pp "
                    "severe-risk uplift and -2pp worse p10 adverse excursion"
                ),
            },
        }
    return {
        "status": "validated_with_caveats",
        "hypothesis": (
            "Being near a historical high is not itself a risk signal; a near-high and expensive "
            "state becomes fragile when trend is unconfirmed or volatility is elevated."
        ),
        "targets": {
            "terminal_return": "total-return change over the next 126 trading days",
            "entry_adverse": "minimum total-return wealth relative to entry over 126 trading days",
            "peak_to_trough": "worst peak-to-trough total-return drawdown inside the same horizon",
            "severe_event": "entry adverse excursion at or below -10%",
        },
        "pre_registered_state": {
            "near_high": "drawdown_from_ath >= -5%",
            "expensive": "PIT 10-year valuation_score >= 70",
            "trend_weak": "not(return20>0 and return60>0 and 20-day trend persistence>=60%)",
            "vol_elevated": "PIT expanding percentile of 60-day volatility >= 70%",
            "high_fragility": "near_high and expensive and (trend_weak or vol_elevated)",
        },
        "sampling": {
            "origin_months": [1, 7],
            "horizon_trading_days": HORIZON,
            "cross_index_dependence": "collapse to one median/mean observation per market calendar origin",
            "latest_revised_history_warning": True,
        },
        "data_range": {
            "start": raw["trade_date"].min().strftime("%Y-%m-%d"),
            "end": raw["trade_date"].max().strftime("%Y-%m-%d"),
            "sample_count": int(len(samples)),
        },
        "markets": markets,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--input", default="data/index_valuation/normalized_latest.csv"
    )
    parser.add_argument("--output")
    args = parser.parse_args()
    result = run(args.input)
    payload = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
    if args.output:
        path = Path(args.output)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(payload + "\n", encoding="utf-8")
    print(payload)


if __name__ == "__main__":
    main()
