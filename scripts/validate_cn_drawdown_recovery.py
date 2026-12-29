#!/usr/bin/env python3
"""Reproduce the A-share medium-cycle recovery validation.

The unit is a first threshold crossing inside a material drawdown episode, not
every trading day.  Unrecovered episodes are right-censored in Kaplan-Meier.
Six-month entry returns are reported separately from old-high recovery.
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
from index_valuation.features import add_features
from index_valuation.survival import trend_bucket


HORIZONS = (63, 126, 252, 504)
THRESHOLDS = (-0.10, -0.15, -0.20, -0.30)


def threshold_episodes(frame: pd.DataFrame, threshold: float) -> list[dict]:
    features = add_features(frame.sort_values("trade_date"), AnalyticsConfig()).reset_index(drop=True)
    values = features["total_return_close"].to_numpy(dtype=float)
    highs = np.maximum.accumulate(values)
    drawdowns = values / highs - 1.0
    records = []
    inside_episode = False
    for position, drawdown in enumerate(drawdowns):
        if drawdown <= threshold and not inside_episode:
            peak = highs[position]
            recovery_position = next(
                (future for future in range(position + 1, len(values)) if values[future] >= peak),
                None,
            )
            records.append(
                {
                    "index_id": str(features.loc[position, "index_id"]),
                    "crossing_date": features.loc[position, "trade_date"],
                    "duration": (
                        recovery_position - position
                        if recovery_position is not None
                        else len(values) - 1 - position
                    ),
                    "event_observed": recovery_position is not None,
                    "forward_return_6m": (
                        float(values[position + 126] / values[position] - 1.0)
                        if position + 126 < len(values)
                        else np.nan
                    ),
                    "trend_state": trend_bucket(
                        float(features.loc[position, "return_20d"]),
                        float(features.loc[position, "return_60d"]),
                        float(features.loc[position, "trend_positive_share_20d"]),
                    ),
                }
            )
            inside_episode = True
        # A fresh threshold crossing is counted only after the prior material
        # drawdown has mostly repaired.  This avoids hundreds of correlated days.
        if drawdown > -0.05:
            inside_episode = False
    return records


def km_probability(records: pd.DataFrame, horizon: int) -> float:
    survival = 1.0
    for event_time in sorted(records.loc[records["event_observed"], "duration"].unique()):
        if event_time > horizon:
            break
        at_risk = int((records["duration"] >= event_time).sum())
        events = int(
            ((records["duration"] == event_time) & records["event_observed"]).sum()
        )
        if at_risk:
            survival *= 1.0 - events / at_risk
    return 1.0 - survival


def summarize(records: list[dict]) -> dict:
    frame = pd.DataFrame(records)
    mature = frame.dropna(subset=["forward_return_6m"])
    return {
        "episode_count": int(len(frame)),
        "recovered_episode_count": int(frame["event_observed"].sum()),
        "right_censored_count": int((~frame["event_observed"]).sum()),
        "recovery_probability": {
            str(horizon): round(km_probability(frame, horizon), 6)
            for horizon in HORIZONS
        },
        "entry_return_6m": {
            "mature_episode_count": int(len(mature)),
            "median": None if mature.empty else round(float(mature["forward_return_6m"].median()), 6),
            "p25": None if mature.empty else round(float(mature["forward_return_6m"].quantile(0.25)), 6),
            "positive_probability": None if mature.empty else round(float((mature["forward_return_6m"] > 0).mean()), 6),
        },
    }


def calendar_trend_check(raw: pd.DataFrame) -> dict:
    records = []
    cn = raw[raw["market"].isin(["CN", "CN_BROAD"])]
    for _, frame in cn.groupby("index_id"):
        features = add_features(frame.sort_values("trade_date"), AnalyticsConfig()).reset_index(drop=True)
        values = features["total_return_close"].to_numpy(dtype=float)
        month_ends = features.assign(month=features["trade_date"].dt.to_period("M")).groupby("month").tail(1)
        for position, row in month_ends.iterrows():
            if position + 126 >= len(features) or float(row["drawdown_from_ath"]) > -0.15:
                continue
            records.append(
                {
                    "month": row["trade_date"].to_period("M"),
                    "trend_state": trend_bucket(
                        float(row["return_20d"]),
                        float(row["return_60d"]),
                        float(row["trend_positive_share_20d"]),
                    ),
                    "forward_return_6m": float(values[position + 126] / values[position] - 1.0),
                }
            )
    frame = pd.DataFrame(records)
    output = {}
    for trend, group in frame.groupby("trend_state"):
        # Collapse correlated indices to one cross-sectional median per month,
        # then retain January/July origins so 126-day outcomes do not overlap.
        monthly = group.groupby("month")["forward_return_6m"].median().reset_index()
        nonoverlap = monthly[monthly["month"].dt.month.isin([1, 7])]
        output[trend] = {
            "nonoverlapping_calendar_origins": int(len(nonoverlap)),
            "median_return_6m": (
                None if nonoverlap.empty else round(float(nonoverlap["forward_return_6m"].median()), 6)
            ),
            "p25_return_6m": (
                None if nonoverlap.empty else round(float(nonoverlap["forward_return_6m"].quantile(0.25)), 6)
            ),
            "positive_probability": (
                None if nonoverlap.empty else round(float((nonoverlap["forward_return_6m"] > 0).mean()), 6)
            ),
        }
    return output


def run(input_path: str) -> dict:
    raw = pd.read_csv(input_path, low_memory=False)
    raw["trade_date"] = pd.to_datetime(raw["trade_date"])
    scopes = {
        "cn_sectors": ["CN"],
        "cn_broad": ["CN_BROAD"],
        "us_broad": ["US"],
    }
    results = {}
    for scope, markets in scopes.items():
        results[scope] = {}
        selected = raw[raw["market"].isin(markets)]
        for threshold in THRESHOLDS:
            records = []
            for _, frame in selected.groupby("index_id"):
                records.extend(threshold_episodes(frame, threshold))
            results[scope][str(int(abs(threshold) * 100)) + "pct"] = summarize(records)
    return {
        "status": "validated_with_caveats",
        "hypothesis": "A股指数进入15%以上中周期回撤后，短期收复前高较慢；趋势未修复时当前位置买入的半年表现也偏弱。",
        "data_range": {
            "start": raw["trade_date"].min().strftime("%Y-%m-%d"),
            "end": raw["trade_date"].max().strftime("%Y-%m-%d"),
        },
        "method": {
            "return_series": "total_return_close",
            "episode_unit": "first_threshold_crossing_after_drawdown_repaired_above_minus_5pct",
            "censoring": "Kaplan-Meier right censoring",
            "entry_return_horizon": 126,
            "trend_check": "cross-sectional monthly median, January/July non-overlapping origins",
        },
        "threshold_results": results,
        "deep_drawdown_entry_return_by_trend": calendar_trend_check(raw),
        "decision": {
            "include_in_module": True,
            "rule": "trigger at -15%; display recovery probability separately; penalize recommendations only if 20/60-day trend is not resolved upward",
            "confidence": "medium",
            "limitations": [
                "行业指数会受同一市场冲击，原始跨行业阶段数不是完全独立样本。",
                "历史估值和部分指数序列是最新修订回填口径，不是严格PIT。",
                "收复旧高概率衡量修复距离，不等同于从当前位置买入的盈利概率。",
            ],
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", default="data/index_valuation/normalized_latest.csv")
    parser.add_argument("--output")
    args = parser.parse_args()
    result = run(args.input)
    payload = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        path = Path(args.output)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(payload + "\n", encoding="utf-8")
    print(payload)


if __name__ == "__main__":
    main()
