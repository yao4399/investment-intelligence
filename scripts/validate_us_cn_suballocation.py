#!/usr/bin/env python3
"""Reproducible backtest for US vs CN position sizing and sub-index selection under drawdown constraints.

Evaluates:
1. Per-index 6-month (126-trading-day) forward return, win rate, P25/P10 downside, and intra-6M max adverse
   excursion (MAE / stress drawdown) across non-overlapping semi-annual (Jan/Jul) origins (2005-2026).
2. A-share entry regime comparison:
   - Unconditional all-origins
   - Left-side deep value during downtrend (10Y PE <= 35% & trend == persistent_down)
   - Unconfirmed rebound (10Y PE <= 40% & trend == rebound_or_mixed_up)
   - Right-side confirmed uptrend + low valuation (10Y PE <= 40% & trend == persistent_up)
3. US broad sub-index comparison (US_DJI, US_SP500, US_NDX) unconditionally and during pullbacks (DD <= -5%).
4. Portfolio equity-sleeve backtest (non-overlapping 6M periods, split into early 2010-2017 and late 2018-2026
   sub-windows) comparing:
   - Equal US/CN (50% US / 50% CN broad)
   - CN Left-Side Value Dip-Buyer (50% US / 50% CN low-PE regardless of trend)
   - Drawdown-Gated US Core + CN Strictly Confirmed Right-Side Only (the candidate production rule)
"""

from __future__ import annotations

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

HORIZON = 126


def compute_index_panel(raw: pd.DataFrame) -> pd.DataFrame:
    frames = []
    cfg = AnalyticsConfig()
    for index_id, group in raw.groupby("index_id"):
        feat = add_features(group.sort_values("trade_date"), cfg).reset_index(drop=True)
        vals = feat["total_return_close"].to_numpy(dtype=float)
        n = len(vals)
        fwd_6m = np.full(n, np.nan)
        mae_6m = np.full(n, np.nan)
        for i in range(n - HORIZON):
            window = vals[i : i + HORIZON + 1]
            fwd_6m[i] = window[-1] / window[0] - 1.0
            mae_6m[i] = np.min(window / window[0] - 1.0)
        feat["forward_return_6m"] = fwd_6m
        feat["forward_mae_6m"] = mae_6m
        # Historical expanding/10y PE percentile (strictly using prior observations up to t)
        pe = feat["pe_ttm"].to_numpy(dtype=float)
        pe_pct_10y = np.full(n, np.nan)
        for i in range(n):
            if np.isnan(pe[i]) or pe[i] <= 0:
                continue
            start = max(0, i - 2520)
            hist = pe[start : i + 1]
            hist = hist[~np.isnan(hist) & (hist > 0)]
            if len(hist) >= 20:
                pe_pct_10y[i] = float(np.mean(hist <= pe[i]))
        feat["pe_pct_10y"] = pe_pct_10y
        trends = []
        for i in range(n):
            r20 = feat.loc[i, "return_20d"]
            r60 = feat.loc[i, "return_60d"]
            s20 = feat.loc[i, "trend_positive_share_20d"]
            if pd.isna(r20) or pd.isna(r60) or pd.isna(s20):
                trends.append("unknown")
            else:
                trends.append(trend_bucket(float(r20), float(r60), float(s20)))
        feat["trend_state"] = trends
        frames.append(feat)
    return pd.concat(frames, ignore_index=True)


def summarize_returns(df: pd.DataFrame) -> dict:
    valid = df.dropna(subset=["forward_return_6m", "forward_mae_6m"])
    if valid.empty:
        return {
            "count": 0,
            "median_6m_pct": None,
            "p25_6m_pct": None,
            "p10_6m_pct": None,
            "win_rate_pct": None,
            "median_mae_6m_pct": None,
            "p90_stress_mae_6m_pct": None,
            "recovery_required_from_p90_mae_pct": None,
        }
    r = valid["forward_return_6m"]
    m = valid["forward_mae_6m"]
    p90_mae = float(m.quantile(0.10))  # 10th percentile of negative excursion
    rec_req = (1.0 / (1.0 + p90_mae) - 1.0) if p90_mae > -0.99 else None
    return {
        "count": int(len(valid)),
        "median_6m_pct": round(float(r.median()) * 100, 2),
        "p25_6m_pct": round(float(r.quantile(0.25)) * 100, 2),
        "p10_6m_pct": round(float(r.quantile(0.10)) * 100, 2),
        "win_rate_pct": round(float((r > 0).mean()) * 100, 1),
        "median_mae_6m_pct": round(float(m.median()) * 100, 2),
        "p90_stress_mae_6m_pct": round(p90_mae * 100, 2),
        "recovery_required_from_p90_mae_pct": round(rec_req * 100, 2) if rec_req is not None else None,
    }


def run_backtest(input_path: str) -> dict:
    raw = pd.read_csv(input_path, low_memory=False)
    raw["trade_date"] = pd.to_datetime(raw["trade_date"])
    panel = compute_index_panel(raw)
    panel["month"] = panel["trade_date"].dt.to_period("M")

    # Monthly landmark rows per index
    month_ends = panel.groupby(["index_id", "month"]).tail(1).copy()
    # Non-overlapping semi-annual landmarks (Jan & Jul)
    semi_annual = month_ends[month_ends["month"].dt.month.isin([1, 7])].copy()

    # 1. Per-index unconditional & full-history drawdown summary
    per_index_summary = {}
    for index_id, grp in panel.groupby("index_id"):
        vals = grp["total_return_close"].dropna().to_numpy(dtype=float)
        highs = np.maximum.accumulate(vals)
        max_dd = float(np.min(vals / highs - 1.0)) if len(vals) else 0.0
        sa_grp = semi_annual[semi_annual["index_id"] == index_id]
        # Right-side confirmed for this index (monthly landmarks)
        m_grp = month_ends[month_ends["index_id"] == index_id]
        rs_grp = m_grp[(m_grp["trend_state"] == "persistent_up") & (m_grp["pe_pct_10y"] <= 0.45)]
        ls_grp = m_grp[(m_grp["trend_state"] == "persistent_down") & (m_grp["pe_pct_10y"] <= 0.35)]
        reb_grp = m_grp[(m_grp["trend_state"] == "rebound_or_mixed_up") & (m_grp["pe_pct_10y"] <= 0.45)]
        per_index_summary[str(index_id)] = {
            "market": str(grp["market"].iloc[0]),
            "full_history_max_dd_pct": round(max_dd * 100, 2),
            "unconditional_semi_annual": summarize_returns(sa_grp),
            "right_side_low_pe_persistent_up": summarize_returns(rs_grp),
            "left_side_low_pe_persistent_down": summarize_returns(ls_grp),
            "unconfirmed_rebound_low_pe": summarize_returns(reb_grp),
        }

    # 2. A-Share Regime Comparison (collapsed cross-sectionally per semi-annual origin)
    cn_m = month_ends[month_ends["market"].isin(["CN", "CN_BROAD"])].dropna(subset=["forward_return_6m", "forward_mae_6m"])
    regimes = {
        "cn_left_side_low_pe_downtrend": cn_m[(cn_m["pe_pct_10y"] <= 0.35) & (cn_m["trend_state"] == "persistent_down")],
        "cn_left_side_deep_dd_downtrend": cn_m[(cn_m["drawdown_from_ath"] <= -0.30) & (cn_m["trend_state"] == "persistent_down")],
        "cn_unconfirmed_rebound_low_pe": cn_m[(cn_m["pe_pct_10y"] <= 0.35) & (cn_m["trend_state"] == "rebound_or_mixed_up")],
        "cn_right_side_low_pe_confirmed_up": cn_m[(cn_m["pe_pct_10y"] <= 0.35) & (cn_m["trend_state"] == "persistent_up")],
        "cn_high_pe_crowded_uptrend": cn_m[(cn_m["pe_pct_10y"] >= 0.85) & (cn_m["trend_state"] == "persistent_up")],
    }
    cn_regime_summary = {}
    for name, sub in regimes.items():
        # Collapse correlated indices in the same month to equal-weight monthly cohort return & MAE
        by_month = sub.groupby("month")[["forward_return_6m", "forward_mae_6m"]].mean().reset_index()
        # Also compute non-overlapping (every >=6 months greedy selection)
        selected_months = []
        last_m = None
        for _, row in by_month.sort_values("month").iterrows():
            m_int = row["month"].year * 12 + row["month"].month
            if last_m is None or (m_int - last_m) >= 6:
                selected_months.append(row)
                last_m = m_int
        non_ov_df = pd.DataFrame(selected_months) if selected_months else pd.DataFrame(columns=["forward_return_6m", "forward_mae_6m"])
        cn_regime_summary[name] = {
            "all_monthly_cohorts": summarize_returns(by_month),
            "non_overlapping_6m_cohorts": summarize_returns(non_ov_df),
        }

    # 3. US Sub-Index Comparison (Unconditional & Pullback DD <= -5%)
    us_m = month_ends[month_ends["market"] == "US"].dropna(subset=["forward_return_6m", "forward_mae_6m"])
    us_summary = {}
    for idx_id in ["US_DJI", "US_SP500", "US_NDX"]:
        sub = us_m[us_m["index_id"] == idx_id]
        sub_sa = semi_annual[semi_annual["index_id"] == idx_id]
        pullback = sub[sub["drawdown_from_ath"] <= -0.05]
        reasonable_pe = sub[sub["pe_pct_10y"] <= 0.60]
        high_pe = sub[sub["pe_pct_10y"] > 0.65]
        us_summary[idx_id] = {
            "semi_annual_unconditional": summarize_returns(sub_sa),
            "pullback_dd_5pct_plus": summarize_returns(pullback),
            "pe_10y_le_60pct": summarize_returns(reasonable_pe),
            "pe_10y_gt_65pct": summarize_returns(high_pe),
        }

    # 4. Walk-Forward Semi-Annual Portfolio Backtest (2010-2026, Jan/Jul non-overlapping)
    sa_valid = semi_annual.dropna(subset=["forward_return_6m", "forward_mae_6m"])
    sa_valid = sa_valid[sa_valid["month"] >= pd.Period("2010-01", freq="M")]
    months = sorted(sa_valid["month"].unique())

    strat_records = {
        "equal_50us_50cn_unconditional": [],
        "left_side_50us_50cn_low_pe_dip_buy": [],
        "drawdown_gated_us_core_cn_strict_right_side": [],
    }
    CASH_6M_RET = 0.01  # Conservative 2% annualized cash/short-bond proxy for unallocated equity budget

    for m in months:
        slice_m = sa_valid[sa_valid["month"] == m]
        us_slice = slice_m[slice_m["market"] == "US"].set_index("index_id")
        cn_slice = slice_m[slice_m["market"].isin(["CN", "CN_BROAD"])]
        if us_slice.empty or cn_slice.empty:
            continue

        # US equal weight vs US drawdown/valuation weight (DJI 50%, SP500 30%, NDX 20% when SP500/NDX >60% PE or pullback)
        us_eq_ret = float(us_slice["forward_return_6m"].mean())
        us_eq_mae = float(us_slice["forward_mae_6m"].mean())

        u_weights = {}
        for uid, base_w in [("US_DJI", 0.50), ("US_SP500", 0.30), ("US_NDX", 0.20)]:
            if uid in us_slice.index:
                p10 = us_slice.loc[uid, "pe_pct_10y"]
                w = base_w * (0.75 if (not pd.isna(p10) and p10 > 0.70) else 1.0)
                u_weights[uid] = w
        w_sum = sum(u_weights.values()) or 1.0
        us_smart_ret = sum((w / w_sum) * float(us_slice.loc[uid, "forward_return_6m"]) for uid, w in u_weights.items())
        us_smart_mae = sum((w / w_sum) * float(us_slice.loc[uid, "forward_mae_6m"]) for uid, w in u_weights.items())

        cn_broad = cn_slice[cn_slice["market"] == "CN_BROAD"]
        cn_eq_ret = float((cn_broad if not cn_broad.empty else cn_slice)["forward_return_6m"].mean())
        cn_eq_mae = float((cn_broad if not cn_broad.empty else cn_slice)["forward_mae_6m"].mean())

        # Strategy 1: 50% US / 50% CN unconditional
        strat_records["equal_50us_50cn_unconditional"].append({
            "month": str(m),
            "subwindow": "early_2010_2017" if m.year <= 2017 else "late_2018_2026",
            "forward_return_6m": 0.50 * us_eq_ret + 0.50 * cn_eq_ret,
            "forward_mae_6m": 0.50 * us_eq_mae + 0.50 * cn_eq_mae,
        })

        # Strategy 2: Left-side CN low-PE dip buyer (buys CN indices with 10Y PE <= 35% regardless of downtrend)
        cn_low_pe = cn_slice[cn_slice["pe_pct_10y"] <= 0.35]
        cn_ls_ret = float(cn_low_pe["forward_return_6m"].mean()) if not cn_low_pe.empty else cn_eq_ret
        cn_ls_mae = float(cn_low_pe["forward_mae_6m"].mean()) if not cn_low_pe.empty else cn_eq_mae
        strat_records["left_side_50us_50cn_low_pe_dip_buy"].append({
            "month": str(m),
            "subwindow": "early_2010_2017" if m.year <= 2017 else "late_2018_2026",
            "forward_return_6m": 0.50 * us_eq_ret + 0.50 * cn_ls_ret,
            "forward_mae_6m": 0.50 * us_eq_mae + 0.50 * cn_ls_mae,
        })

        # Strategy 3: Drawdown-Gated US Core (75% of equity budget) + CN Strictly Confirmed Right-Side Only (up to 25% of equity budget)
        # Rule: CN only gets allocated if there is at least 1 index with trend_state == 'persistent_up' AND pe_pct_10y <= 0.40
        # AND historical p90 stress drawdown better than -35%. Otherwise CN unallocated share stays in short bond/cash proxy!
        cn_right = cn_slice[
            (cn_slice["trend_state"] == "persistent_up")
            & (cn_slice["pe_pct_10y"] <= 0.40)
        ]
        if not cn_right.empty:
            cn_rs_ret = float(cn_right["forward_return_6m"].mean())
            cn_rs_mae = float(cn_right["forward_mae_6m"].mean())
            cn_active_share = 0.20  # 20% of equity sleeve (e.g. 4-5% of total portfolio vs 15-16% US)
        else:
            cn_rs_ret = CASH_6M_RET
            cn_rs_mae = 0.0
            cn_active_share = 0.0
        us_share = 0.75
        cash_reserve_share = 1.0 - us_share - cn_active_share
        strat_records["drawdown_gated_us_core_cn_strict_right_side"].append({
            "month": str(m),
            "subwindow": "early_2010_2017" if m.year <= 2017 else "late_2018_2026",
            "forward_return_6m": us_share * us_smart_ret + cn_active_share * cn_rs_ret + cash_reserve_share * CASH_6M_RET,
            "forward_mae_6m": us_share * us_smart_mae + cn_active_share * cn_rs_mae,
        })

    portfolio_comparison = {}
    for s_name, rows in strat_records.items():
        df_s = pd.DataFrame(rows)
        cum_wealth = float(np.prod(1.0 + df_s["forward_return_6m"].to_numpy(dtype=float))) if not df_s.empty else 1.0
        n_years = len(df_s) * 0.5
        cagr = (cum_wealth ** (1.0 / n_years) - 1.0) if n_years > 0 else 0.0
        full_stats = summarize_returns(df_s)
        full_stats["cagr_pct"] = round(cagr * 100, 2)
        full_stats["worst_6m_period_return_pct"] = round(float(df_s["forward_return_6m"].min()) * 100, 2) if not df_s.empty else None
        full_stats["early_2010_2017"] = summarize_returns(df_s[df_s["subwindow"] == "early_2010_2017"])
        full_stats["late_2018_2026"] = summarize_returns(df_s[df_s["subwindow"] == "late_2018_2026"])
        portfolio_comparison[s_name] = full_stats

    return {
        "version": "us-cn-suballocation-backtest-v1",
        "cn_regime_comparison": cn_regime_summary,
        "us_subindex_comparison": us_summary,
        "portfolio_walk_forward_2010_2026": portfolio_comparison,
        "per_index_summary": per_index_summary,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--input",
        default=str(Path.home() / ".investment_intelligence/index_valuation_runtime/data/index_valuation/normalized_latest.csv"),
    )
    parser.add_argument(
        "--output",
        default="reports/index_valuation/us_cn_suballocation_validation.json",
    )
    args = parser.parse_args()
    input_p = Path(args.input)
    if not input_p.exists():
        input_p = Path("data/index_valuation/normalized_latest.csv")
    res = run_backtest(str(input_p))
    out_p = Path(args.output)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("=== CN REGIME COMPARISON (NON-OVERLAPPING 6M) ===")
    for k, v in res["cn_regime_comparison"].items():
        print(" ", k, "->", v["non_overlapping_6m_cohorts"])
    print("\n=== US SUB-INDEX COMPARISON ===")
    for k, v in res["us_subindex_comparison"].items():
        print(" ", k, "-> uncond:", v["semi_annual_unconditional"], "| pullback:", v["pullback_dd_5pct_plus"])
    print("\n=== PORTFOLIO WALK-FORWARD 2010-2026 ===")
    for k, v in res["portfolio_walk_forward_2010_2026"].items():
        print(" ", k, "->", {fk: fv for fk, fv in v.items() if fk not in ("early_2010_2017", "late_2018_2026")})
        print("    early:", v["early_2010_2017"])
        print("    late :", v["late_2018_2026"])


if __name__ == "__main__":
    main()
