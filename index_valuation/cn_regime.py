"""A-share medium-cycle drawdown recovery state.

This is deliberately a risk overlay, not a return forecast.  A large distance
from the old high mechanically makes recovery harder, while an established
uptrend can still make returns from today's entry attractive.  The overlay
therefore penalizes recommendations only while the short trend is unresolved.
"""

import math
from typing import Optional

from .config import AnalyticsConfig


EVIDENCE_VERSION = "cn-total-return-threshold-episodes-2004-2026-v1"

# Kaplan-Meier six-month recovery benchmarks from first threshold crossings.
# Sector/broad estimates were almost identical at -15% and -20%.  The -30%
# estimate is conservatively placed between their noisier 3% and 19% results.
FALLBACK_RECOVERY_6M = {
    "medium_drawdown": 0.40,
    "deep_drawdown": 0.25,
    "extreme_drawdown": 0.10,
}


def _finite_probability(value: object) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:
        return None
    return max(0.0, min(1.0, number))


def assess_cn_drawdown_regime(
    market: str,
    drawdown_from_ath: float,
    trend_state: str,
    recovery_result: dict,
    config: AnalyticsConfig,
) -> dict:
    """Describe recovery drag without equating old-high recovery with profit."""
    if market not in {"CN", "CN_BROAD"}:
        return {
            "status": "not_applicable",
            "label": "非A股",
            "recommendation_risk_factor": 1.0,
            "evidence_version": EVIDENCE_VERSION,
        }

    try:
        drawdown = float(drawdown_from_ath)
    except (TypeError, ValueError):
        drawdown = float("nan")
    if not math.isfinite(drawdown):
        return {
            "status": "unavailable",
            "label": "回撤数据不可估",
            "drawdown_band": "unavailable",
            "trend_resolution": "unknown",
            "recommendation_risk_factor": 1.0,
            "evidence_version": EVIDENCE_VERSION,
        }
    if drawdown > config.cn_medium_drawdown_threshold:
        return {
            "status": "inactive",
            "label": "未触发深回撤",
            "drawdown_band": "above_minus_15pct",
            "trend_resolution": "not_needed",
            "recommendation_risk_factor": 1.0,
            "evidence_version": EVIDENCE_VERSION,
        }

    if drawdown <= config.cn_extreme_drawdown_threshold:
        band = "extreme_drawdown"
        label = "极深回撤修复期"
    elif drawdown <= config.cn_deep_drawdown_threshold:
        band = "deep_drawdown"
        label = "深回撤修复期"
    else:
        band = "medium_drawdown"
        label = "中周期回撤修复期"

    own_probability = None
    if recovery_result.get("status") == "ok":
        own_probability = _finite_probability(
            recovery_result.get("probabilities", {}).get("126")
        )
    recovery_probability = (
        own_probability if own_probability is not None else FALLBACK_RECOVERY_6M[band]
    )
    probability_source = (
        "current_index_matched_history"
        if own_probability is not None
        else "validated_cn_threshold_benchmark"
    )

    if trend_state == "persistent_up":
        resolution = "resolved_uptrend"
        risk_factor = 1.0
        message = "深回撤仍在，但20/60日上升趋势已确认；仅提示修复距离，不额外压低推荐。"
    elif trend_state == "rebound_or_mixed_up":
        resolution = "rebound_unconfirmed"
        risk_factor = 0.90 + 0.05 * recovery_probability
        message = "已出现反弹但趋势尚未完全确认，保留小幅修复期折扣。"
    else:
        resolution = "unresolved_down_or_range"
        trend_factor = 0.70 if trend_state == "persistent_down" else 0.80
        # Shrink the empirical recovery probability strongly toward a neutral
        # floor.  This prevents a small historical cohort from dictating the
        # score while still reflecting slow-repair risk.
        risk_factor = trend_factor * (0.75 + 0.25 * recovery_probability)
        message = "深回撤且短期趋势未修复，历史上快速收复前高较少，降低推荐可靠性。"

    return {
        "status": "active",
        "label": label,
        "drawdown_band": band,
        "drawdown_from_ath": drawdown,
        "trend_state": trend_state,
        "trend_resolution": resolution,
        "recovery_6m_probability": recovery_probability,
        "probability_source": probability_source,
        "probability_confidence": recovery_result.get("confidence_grade", "low"),
        "matched_episode_count": recovery_result.get("episode_count"),
        "recommendation_risk_factor": round(max(0.50, min(1.0, risk_factor)), 4),
        "message": message,
        "interpretation": "收复旧高概率不等于从当前位置买入的盈利概率",
        "evidence_version": EVIDENCE_VERSION,
    }
