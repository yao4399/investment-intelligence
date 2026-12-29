import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from delivery_outbox import atomic_write_text

from .config import AnalyticsConfig


REPORT_SUFFIXES = ("cn", "cn_broad", "us")
PRIMARY_OBJECTIVE = "capital_preservation_and_steady_compounding"
SCORING_VERSION = "steady-compounding-experience-v6-live-validated"
MARKET_FRESHNESS_GATE_VERSION = "market-current-batch-v1"

CONFIDENCE_ORDER = {"unavailable": 0, "low": 1, "medium": 2, "high": 3}


def _minimum_confidence(*grades: str) -> str:
    usable = [grade if grade in CONFIDENCE_ORDER else "unavailable" for grade in grades]
    return min(usable, key=lambda grade: CONFIDENCE_ORDER[grade]) if usable else "unavailable"


def _forecast_confidence(robust: dict, legacy_grade: str) -> str:
    if not robust:
        return legacy_grade
    if robust.get("status") != "ok":
        return "low" if robust.get("path_risk", {}).get("status") == "ok" else "unavailable"
    oos = int(robust.get("oos_prediction_count") or 0)
    probability_skill = robust.get("probability_brier_skill")
    if (
        oos >= 20
        and robust.get("challenger_accepted")
        and probability_skill is not None
        and float(probability_skill) > 0
    ):
        return "high"
    if oos >= 16:
        return "medium"
    return "low"


def _path_confidence(robust: dict) -> str:
    path = robust.get("path_risk", {})
    if path.get("status") != "ok":
        return "unavailable"
    oos = int(robust.get("oos_prediction_count") or 0)
    samples = int(path.get("training_samples") or 0)
    episodes = int(path.get("training_episodes") or 0)
    if (
        oos >= 20
        and path.get("probability_model_accepted")
        and path.get("quantile_model_accepted")
    ):
        return "high"
    if samples >= 60 and episodes >= 10:
        return "medium"
    return "low"


def _latest_report(directory: Path, suffix: str) -> dict:
    paths = sorted(directory.glob("????-??-??_%s.json" % suffix))
    if not paths:
        return {}
    return json.loads(paths[-1].read_text(encoding="utf-8"))


def _report_version_issues(report: dict, config: AnalyticsConfig) -> List[str]:
    metadata = report.get("metadata", {})
    expected = {
        "feature_version": config.feature_version,
        "event_definition_version": config.event_definition_version,
        "model_version": config.model_version,
    }
    return [
        "%s=%s（期望%s）" % (key, metadata.get(key), value)
        for key, value in expected.items()
        if metadata.get(key) != value
    ]


def _market_collection_issues(report: dict, scope: str, statuses: dict) -> List[str]:
    """Only rank a report whose market was usable in this collection batch."""
    metadata = report.get("metadata", {})
    market = metadata.get("market")
    status = statuses.get(market, {})
    state = status.get("status")
    allowed = {"updated", "partial_updated"}
    if scope == "MORNING" and market in {"CN", "CN_BROAD"}:
        allowed.add("previous_close_market_not_open")
    issues = []
    if state not in allowed:
        issues.append("collection_status=%s（期望%s）" %
                      (state or "missing", "/".join(sorted(allowed))))
    if metadata.get("report_date") != status.get("trade_date"):
        issues.append("report_date=%s与本次采集交易日%s不一致" %
                      (metadata.get("report_date"), status.get("trade_date")))
    ids = status.get('included_index_ids')
    if ids == []:
        issues.append('无可用指数')
    if ids is not None and {item['index_id'] for item in report.get('sectors', [])} != set(ids):
        issues.append('报告指数与本批已采集指数不一致')
    return issues


def _percent(value):
    return None if value is None else round(float(value) * 100.0, 2)


def _scaled(value, low, high):
    if value is None or high <= low:
        return 0.0
    return max(0.0, min(1.0, (float(value) - low) / (high - low))) * 100.0


def _required_recovery(loss: float) -> float:
    """Return the gain required to recover from a negative total return."""
    bounded_loss = max(-0.95, min(0.0, float(loss)))
    return -bounded_loss / (1.0 + bounded_loss)


def _rank_opportunity(item: dict) -> dict:
    """Risk-adjust upside using confidence, data quality and realized volatility."""
    confirmed = item["time_to_high"]["confirmed_high"]
    forward = confirmed.get("forward_return_6m", {})
    robust = item.get("robust_forecast_6m", {})
    robust_available = robust.get("status") == "ok" and robust.get("expected_return") is not None
    path_risk = robust.get("path_risk", {})
    if not robust_available and (forward.get("status") != "ok" or forward.get("median") is None):
        return {}
    diagnostics = item.get("model_diagnostics", {})
    walk_forward = diagnostics.get("walk_forward", {})
    if robust_available:
        median = robust.get("expected_return")
        prediction_80 = robust.get("prediction_interval_80") or [None, None]
        p25 = prediction_80[0]
        positive = robust.get("positive_probability")
        interval = robust.get("prediction_interval_95") or [None, None]
        downside_label = "80%预测区间下限"
        forecast_method = robust.get("champion_model")
    else:
        median = forward.get("median")
        p25 = forward.get("p25")
        positive = forward.get("positive_probability")
        interval = forward.get("median_95ci") or [None, None]
        downside_label = "历史P25"
        forecast_method = "bucketed_historical_cohort"
    lower = interval[0]
    trend = item.get("position", {}).get("trend_state")
    trend_score = {
        "persistent_up": 100.0,
        "rebound_or_mixed_up": 55.0,
        "weakening_or_mixed_down": 15.0,
        "persistent_down": 0.0,
    }.get(trend, 15.0)
    skill = walk_forward.get("brier_skill_vs_unconditional")
    prediction_count = walk_forward.get("prediction_count") or 0
    champion_metrics = (robust.get("metrics") or {}).get(
        robust.get("champion_model"), {}
    ) if robust_available else {}
    direction_accuracy = champion_metrics.get("direction_accuracy")
    if robust_available and robust.get("challenger_accepted"):
        # Passing the challenger gate proves incremental skill, not certainty.
        # Direction accuracy remains material for an investable ranking.
        validation_score = 70.0 + 30.0 * float(direction_accuracy or 0.5)
    elif robust_available and (robust.get("oos_prediction_count") or 0) >= 16:
        validation_score = 70.0
    elif skill is not None and skill > 0 and prediction_count >= 10:
        validation_score = 100.0
    elif skill is not None and skill > 0:
        validation_score = 60.0
    elif skill is None:
        validation_score = 30.0
    else:
        validation_score = 0.0
    valuation_score = item.get("valuation", {}).get("valuation_score")
    cheaper_score = 50.0 if valuation_score is None else 100.0 - float(valuation_score)
    raw_score = (
        0.20 * _scaled(median, -0.20, 0.40)
        + 0.20 * _scaled(p25, -0.20, 0.20)
        + 0.15 * _scaled(positive, 0.30, 0.90)
        + 0.10 * _scaled(lower, -0.20, 0.20)
        + 0.15 * trend_score
        + 0.05 * cheaper_score
        + 0.15 * validation_score
    )
    vintage = item.get("data_vintage", {})
    pit_quality = vintage.get("pit_quality", "research_backfill_only")
    pit_confidence = vintage.get("pit_confidence", "low")
    high_event_confidence = confirmed.get("confidence_grade", "unavailable")
    forecast_confidence = _forecast_confidence(robust, high_event_confidence)
    path_confidence = _path_confidence(robust) if robust else high_event_confidence
    confidence = _minimum_confidence(
        high_event_confidence, forecast_confidence, path_confidence, pit_confidence
    )
    if item.get("quality_status") != "ok":
        confidence = _minimum_confidence(confidence, "low")
    # Confidence is deliberately dominant: a high point estimate based on a few
    # episodes must not outrank a modest estimate supported by durable evidence.
    confidence_factor = {"high": 1.0, "medium": 0.80, "low": 0.45}.get(
        confidence, 0.25
    )
    quality_status = item.get("quality_status")
    quality_factor = 1.0 if quality_status == "ok" else 0.65
    pit_factor = {
        "strict_provider_point_in_time": 1.0,
        "live_shadow_validated": 1.0,
        "live_vintage_accumulating_backfilled_history": 0.70,
        "research_backfill_only": 0.55,
    }.get(pit_quality, 0.50)
    pit_ready = pit_quality in {
        "strict_provider_point_in_time", "live_shadow_validated"
    }
    scope_factor = 1.0 if confirmed.get("estimation_scope") == "own_index_history" else 0.70
    annualized_volatility = item.get("position", {}).get("volatility_60d")
    volatility_factor = 1.0
    if annualized_volatility is not None and float(annualized_volatility) > 0.25:
        # Continuous penalty above 25% annualized volatility. It is market-neutral:
        # Chinese indices are penalized only when their measured risk is higher.
        volatility_factor = max(
            0.60, 1.0 - 1.5 * (float(annualized_volatility) - 0.25)
        )
    episode_count = confirmed.get("episode_count") or 0
    episode_factor = 0.65 + 0.35 * min(1.0, float(episode_count) / 20.0)
    stress_candidates = [0.0]
    for candidate in (p25, lower):
        if candidate is not None:
            stress_candidates.append(float(candidate))
    # Endpoint returns can recover after a large interim loss. Include the
    # adverse path quantile in this same stress scenario, avoiding a second
    # multiplicative penalty for the same downside risk.
    path_adverse_p10 = path_risk.get("entry_adverse_p10")
    if path_adverse_p10 is not None:
        stress_candidates.append(float(path_adverse_p10))
    if annualized_volatility is not None:
        stress_coefficient = {"high": 0.75, "medium": 1.0, "low": 1.28}.get(
            confidence, 1.50
        )
        stress_candidates.append(
            -float(annualized_volatility) * (0.5 ** 0.5) * stress_coefficient
        )
    # Six-month stress scenario: the worse of the forecast lower tail and a
    # confidence-adjusted volatility shock. Clamp only to keep recovery finite.
    stress_drawdown = max(-0.80, min(stress_candidates))
    recovery_required = _required_recovery(stress_drawdown)
    drawdown_recovery_factor = 1.0 / (1.0 + recovery_required)
    cn_regime = item.get("cn_drawdown_regime", {})
    cn_regime_factor = float(cn_regime.get("recommendation_risk_factor", 1.0))
    pe_percentiles = (
        item.get("valuation", {}).get("percentiles", {}).get("pe_ttm", {}) or {}
    )
    max_pe_pct = max(
        [
            float(v)
            for v in (pe_percentiles.get("5y"), pe_percentiles.get("10y"), valuation_score)
            if isinstance(v, (int, float))
        ],
        default=50.0,
    )
    valuation_crowding_factor = 1.0
    if max_pe_pct > 85.0:
        # Penalize extreme historical valuation crowding (>85th PE percentile) so sectors at 95-99.6%
        # (such as Public Utilities at 99.6% 5Y PE percentile) do not crowd out low-valuation opportunities.
        valuation_crowding_factor = max(0.50, 1.0 - 0.03 * (max_pe_pct - 85.0))
    reliability = (
        confidence_factor
        * quality_factor
        * pit_factor
        * scope_factor
        * volatility_factor
        * episode_factor
        * drawdown_recovery_factor
        * cn_regime_factor
        * valuation_crowding_factor
    )
    score = round(raw_score * reliability, 1)
    confidence_adjusted_upside = float(median) * reliability
    # Risk adjustments may downgrade the source confidence, never upgrade it.
    if confidence == "unavailable":
        ranking_confidence = "unavailable"
    elif confidence == "high" and reliability >= 0.80:
        ranking_confidence = "high"
    elif confidence in {"high", "medium"} and reliability >= 0.55:
        ranking_confidence = "medium"
    else:
        ranking_confidence = "low"

    reasons = []
    if median is not None and median >= 0.08 and ranking_confidence != "low":
        reasons.append("稳健6个月预估收益较高（%.1f%%）" % _percent(median))
    elif median is not None and median >= 0.08:
        reasons.append("模型点估计较高，但仅作低置信度弹性观察（%.1f%%）" % _percent(median))
    if positive is not None and positive >= 0.75:
        reasons.append("历史正收益比例较高（%.1f%%）" % _percent(positive))
    if p25 is not None and p25 > 0:
        reasons.append("%s仍为正（%.1f%%）" % (downside_label, _percent(p25)))
    if trend in {"persistent_up", "rebound_or_mixed_up"}:
        reasons.append("短期趋势保持向上")
    if valuation_score is not None and valuation_score <= 30:
        reasons.append("当前估值处于自身历史较低区域")
    if not reasons:
        reasons.append("综合收益、风险与趋势评分相对靠前")
    if robust_available and robust.get("challenger_accepted"):
        reasons.append("连续状态挑战模型通过非重叠样本外检验")

    risks = []
    severe_path_probability = path_risk.get("severe_drawdown_probability")
    if ranking_confidence == "low":
        risks.append("综合置信度低，只能作为弹性观察")
    elif ranking_confidence == "medium":
        risks.append("综合置信度中等")
    if quality_status != "ok":
        risks.append("历史序列存在分段或回填限制")
    if not pit_ready:
        if pit_quality == "live_vintage_accumulating_backfilled_history":
            risks.append("真实vintage正在积累，历史训练仍含回填数据")
        else:
            risks.append("仅有回填研究数据，尚未通过真实PIT验证")
    if annualized_volatility is not None and float(annualized_volatility) >= 0.30:
        risks.append("近60日年化波动率较高（%.1f%%）" % _percent(annualized_volatility))
    if recovery_required >= 0.15:
        risks.append(
            "压力情景回撤后需上涨%.1f%%才能回本" % _percent(recovery_required)
        )
    if severe_path_probability is not None and float(severe_path_probability) >= 0.35:
        risks.append(
            "未来6月内一度跌超10%%的历史/模型概率较高（%.1f%%）"
            % _percent(severe_path_probability)
        )
    if p25 is None or p25 < 0:
        risks.append("%s为负，存在明显下行情景" % downside_label)
    if lower is None or lower <= 0:
        risks.append("95%预测区间下限不为正")
    if trend not in {"persistent_up", "rebound_or_mixed_up"}:
        risks.append("短期趋势未向上")
    if cn_regime.get("status") == "active":
        recovery_probability = cn_regime.get("recovery_6m_probability")
        if cn_regime.get("trend_resolution") == "unresolved_down_or_range":
            risks.insert(
                0,
                "%s且趋势未修复（6月收复前高历史概率%s）"
                % (
                    cn_regime.get("label", "A股深回撤修复期"),
                    "不可估" if recovery_probability is None else "%.1f%%" % _percent(recovery_probability),
                )
            )
        elif cn_regime.get("trend_resolution") == "rebound_unconfirmed":
            risks.insert(0, "A股深回撤后的反弹尚未确认成持续上升趋势")
    if not robust_available:
        if skill is None:
            risks.append("样本外增益尚不可验证")
        elif skill <= 0:
            risks.append("样本外增益弱于基准")
    if valuation_score is not None and valuation_score >= 80:
        if trend != "persistent_up" or (
            severe_path_probability is not None
            and float(severe_path_probability) >= 0.35
        ):
            risks.insert(0, "估值处于自身历史高位，且趋势或路径风险不够安全")
        else:
            risks.append("估值处于自身历史高位")
    if robust_available and not robust.get("challenger_accepted"):
        risks.append("复杂模型未胜出，已回退历史中位数")
    quality_ok = quality_status == "ok"
    persistent_up = trend == "persistent_up"
    tolerable_downside = p25 is not None and float(p25) >= -0.05
    if (
        ranking_confidence in {"high", "medium"}
        and score >= 45.0
        and confidence_adjusted_upside >= 0.04
        and persistent_up
        and tolerable_downside
        and recovery_required <= 0.20
        and quality_ok
        and pit_ready
    ):
        capital_growth_tier = "core_candidate"
        capital_growth_label = "稳健增长候选"
    elif ranking_confidence in {"high", "medium"} and score >= 30.0:
        capital_growth_tier = "cautious_watch"
        capital_growth_label = "谨慎观察"
    else:
        capital_growth_tier = "observe_only"
        capital_growth_label = "仅观察，不进入可配置层"
    return {
        "index_id": item["index_id"],
        "name": item["sector"],
        "market": item["market"],
        "trade_date": item["trade_date"],
        "opportunity_score": score,
        "confidence": confidence,
        "confidence_components": {
            "time_to_high": high_event_confidence,
            "forward_return": forecast_confidence,
            "path_risk": path_confidence,
            "pit": vintage.get("pit_confidence", "low"),
        },
        "ranking_confidence": ranking_confidence,
        "capital_growth_tier": capital_growth_tier,
        "capital_growth_label": capital_growth_label,
        "reliability_factor": round(reliability, 4),
        "pit_quality": pit_quality,
        "pit_factor": round(pit_factor, 4),
        "latest_observed_at": vintage.get("latest_observed_at"),
        "live_vintage_coverage_pct": vintage.get("live_or_provider_pit_coverage_pct"),
        "confidence_adjusted_upside_pct": _percent(confidence_adjusted_upside),
        "annualized_volatility_60d_pct": _percent(annualized_volatility),
        "stress_drawdown_pct": _percent(stress_drawdown),
        "path_adverse_p10_pct": _percent(path_adverse_p10),
        "severe_path_drawdown_probability_pct": _percent(severe_path_probability),
        "path_risk_model": path_risk.get("quantile_model"),
        "recovery_required_pct": _percent(recovery_required),
        "drawdown_recovery_factor": round(drawdown_recovery_factor, 4),
        "cn_drawdown_regime_factor": round(cn_regime_factor, 4),
        "cn_drawdown_regime": cn_regime.get("label"),
        "episode_count": episode_count,
        "forward_6m_median_pct": _percent(median),
        "forward_6m_p25_pct": _percent(p25),
        "downside_metric_label": downside_label,
        "downside_pct": _percent(p25),
        "positive_probability_pct": _percent(positive),
        "forward_median_ci95_pct": [_percent(interval[0]), _percent(interval[1])],
        "valuation_label": item.get("valuation", {}).get("valuation_label"),
        "trend_state": trend,
        "forecast_method": forecast_method,
        "oos_non_overlapping_count": robust.get("oos_prediction_count") if robust_available else None,
        "reasons": reasons[:3],
        "risks": risks[:4] or ["模型统计不代表未来必然结果"],
    }


def _evaluate(item: dict) -> dict:
    """Apply the stricter configurable-reference gate used by Feishu alerts."""
    confirmed = item["time_to_high"]["confirmed_high"]
    robust = item.get("robust_forecast_6m", {})
    path = robust.get("path_risk", {})
    ranked = _rank_opportunity(item)
    confidence = ranked.get("ranking_confidence", "unavailable")
    median = robust.get("expected_return") if robust.get("status") == "ok" else None
    threshold = 0.08
    is_candidate = (
        median is not None
        and float(median) > threshold
        and confidence in {"high", "medium"}
    )
    reasons: List[str] = []
    pit_quality = item.get("data_vintage", {}).get(
        "pit_quality", "research_backfill_only"
    )
    if not is_candidate:
        if median is None:
            failed = ["本次稳健模型不可用，暂停评估"]
        elif float(median) <= threshold:
            failed = ["6个月稳健收益不再达到门槛（须超过8%）"]
        else:
            failed = ["综合置信度不足"]
        if pit_quality not in {"strict_provider_point_in_time", "live_shadow_validated"}:
            failed.append("尚未通过真实PIT/影子期验证")
        return {
            "index_id": item["index_id"],
            "name": item["sector"],
            "is_candidate": False,
            "trade_date": item.get("trade_date"),
            "evaluation_unavailable": median is None,
            "is_strong_attention": False,
            "failed_gates": failed,
        }
    interval80 = robust.get("prediction_interval_80") or [None, None]
    interval95 = robust.get("prediction_interval_95") or [None, None]
    lower80 = interval80[0]
    lower95 = interval95[0]
    positive_probability = robust.get("positive_probability")
    path_p10 = path.get("entry_adverse_p10")
    severe_probability = path.get("severe_drawdown_probability")
    diagnostics = item.get("model_diagnostics", {})
    sensitivity = diagnostics.get("window_sensitivity", {})
    if confirmed.get("estimation_scope") != "own_index_history":
        reasons.append("使用市场池而非自身历史")
    if item.get("quality_status") != "ok":
        reasons.append("数据质量非正常")
    if pit_quality not in {"strict_provider_point_in_time", "live_shadow_validated"}:
        reasons.append("尚未通过真实PIT/影子期验证")
    if lower80 is None or float(lower80) < -0.05:
        reasons.append("80%预测区间下限低于-5%")
    if lower95 is None or float(lower95) < -0.12:
        reasons.append("95%预测区间下限低于-12%")
    if positive_probability is None or float(positive_probability) < 0.65:
        reasons.append("历史/模型正收益比例低于65%")
    if path.get("status") != "ok":
        reasons.append("六个月路径风险不可估")
    if path_p10 is None or float(path_p10) < -0.18:
        reasons.append("买入后路径P10低于-18%")
    if severe_probability is None or float(severe_probability) > 0.35:
        reasons.append("六个月内跌超10%的历史/模型概率高于35%")
    if (robust.get("oos_prediction_count") or 0) < 16:
        reasons.append("非重叠样本外预测少于16次")
    if sensitivity.get("stability_grade") not in {"high", "medium"}:
        reasons.append("10年/完整历史窗口不稳定")
    if item.get("position", {}).get("trend_state") != "persistent_up":
        reasons.append("短期持续上升趋势未确认")
    if ranked.get("recovery_required_pct") is None or float(
        ranked["recovery_required_pct"]
    ) > 25.0:
        reasons.append("压力回撤后的回本涨幅超过25%")

    return {
        "index_id": item["index_id"],
        "name": item["sector"],
        "market": item["market"],
        "trade_date": item["trade_date"],
        "is_candidate": True,
        "is_strong_attention": not reasons,
        "failed_gates": reasons,
        "confidence": confidence,
        "confidence_components": ranked.get("confidence_components", {}),
        "threshold_pct": _percent(threshold),
        "forward_6m_median_pct": _percent(median),
        "forward_6m_p25_pct": _percent(lower80),
        "forward_6m_p75_pct": _percent(interval80[1]),
        "forward_median_ci95_pct": [_percent(interval95[0]), _percent(interval95[1])],
        "positive_probability_pct": _percent(positive_probability),
        "path_adverse_p10_pct": _percent(path_p10),
        "severe_path_drawdown_probability_pct": _percent(severe_probability),
        "path_risk_model": path.get("quantile_model"),
        "stress_drawdown_pct": ranked.get("stress_drawdown_pct"),
        "recovery_required_pct": ranked.get("recovery_required_pct"),
        "probability_new_high_12m_pct": _percent(
            confirmed.get("probabilities", {}).get("252")
        ),
        "valuation_label": item.get("valuation", {}).get("valuation_label"),
        "valuation_score": item.get("valuation", {}).get("valuation_score"),
        "drawdown_from_high_pct": _percent(item.get("position", {}).get("drawdown_from_ath")),
        "trend_state": item.get("position", {}).get("trend_state"),
        "episode_count": confirmed.get("episode_count"),
        "window_stability": sensitivity.get("stability_grade"),
        "walk_forward_count": robust.get("oos_prediction_count"),
        "brier_skill_pct": _percent(robust.get("probability_brier_skill")),
    }


def _render_markdown(digest: dict) -> str:
    ranked_count = len(digest.get("top_opportunities", []))
    lines = [
        "# 每日稳健增长观察",
        "",
        "报告交易日：%s　生成时间：%s" % (digest["report_date"], digest["generated_at"]),
        "覆盖范围：%s" % digest.get("scope_label", "中美市场"),
        "各市场交易日：%s" % "；".join(
            "%s %s" % (market, trade_date)
            for market, trade_date in digest.get("market_trade_dates", {}).items()
        ),
        "",
        "> 根本目标：资金持续稳步增长。先控制回撤、波动和误判，再考虑收益弹性；这不是买入指令或收益保证。",
        "",
    ]
    if digest.get("narrative"):
        from .overview_evidence import market_evidence, value
        overview = digest['market_overview']
        if digest.get('mainland_brief'):
            from .mainland_brief import brief_blocks, execution_and_regime_blocks
            for block in brief_blocks(digest['mainland_brief']) + execution_and_regime_blocks(overview, digest['mainland_brief'], digest):
                lines.extend(['## ' + block['title'], '', *block.get('paragraphs', []), ''])
                if block.get('columns'):
                    lines.extend(['| ' + ' | '.join(block['columns']) + ' |',
                                  '| ' + ' | '.join(['---'] * len(block['columns'])) + ' |'])
                    for row in block.get('table_rows', []):
                        lines.append('| ' + ' | '.join(str(v).replace('|', '／').replace('\n', ' ') for v in row) + ' |')
                    lines.append('')
                lines.extend('- %s：%s' % row for row in block.get('rows', []))
                lines.append('')
        else:
            lines.extend(["## 市场综述与整体配置建议", "", digest['narrative']['facts'][0], ""])
        lines.extend(["### 历史水位数值", "",
                      "| 指数 | PE（倍） | 5年PE分位 | 10年PE分位 | 行情日期 | PE日期 |",
                      "| --- | ---: | ---: | ---: | --- | --- |"])
        for market in ('US', 'CN_BROAD', 'CN'):
            for x in market_evidence(overview, market):
                fields = [x['name'], value(x['pe_ttm']), value(x['percentiles_5y_10y']['5y'],1,'%'),
                          value(x['percentiles_5y_10y']['10y'],1,'%'), x['trade_date'], x['valuation_as_of_date'] or '未记录']
                lines.append('| ' + ' | '.join(str(v).replace('|','／').replace('\n',' ') for v in fields) + ' |')
        lines.extend(['', '行业仅列各自10年PE分位最低/最高各两项，用于描述分化；不是买入排序。历史断点、实际观察数、收益口径和风险限制保留在完整明细。', '',
                      digest['narrative']['facts'][3], '', digest['change_summary']['summary'], ''])
    excluded = digest.get("excluded_incompatible_reports", [])
    if excluded:
        lines.extend(
            [
                "> 版本安全降级：%s。本次不参与横向排名。"
                % "；".join(
                    "%s %s" % (item.get("market"), "、".join(item.get("issues", [])))
                    for item in excluded
                ),
                "",
            ]
        )
    ai_commentary = digest.get("ai_commentary", {})
    if ai_commentary.get("status") == "ok" and ai_commentary.get("markdown"):
        lines.extend(
            [
                "## DeepSeek 解读",
                "",
                ai_commentary["markdown"].strip(),
                "",
                "> 模型只负责解释确定性计算结果，不参与稳健增长分和排名。",
                "",
            ]
        )
    lines.extend(["## 今日严格可配置参考", ""])
    configurable = digest.get("configurable_references", [])
    if not configurable:
        lines.append("今日没有同时通过收益、路径风险、趋势、置信度和数据质量闸门的指数。")
    for item in configurable:
        lines.append(
            "- **%s**：6个月稳健预估 %.1f%%；路径P10 %.1f%%；跌超10%%概率 %.1f%%；综合置信度 %s"
            % (
                item["name"], item["forward_6m_median_pct"],
                item["path_adverse_p10_pct"],
                item["severe_path_drawdown_probability_pct"], item["confidence"],
            )
        )
    lines.extend(["", "## 风险调整观察 Top %d" % ranked_count, ""])
    for rank, item in enumerate(digest["top_opportunities"], start=1):
        def _opt_pct(val):
            return "不可估" if val is None else "%.1f%%" % val

        ci = item["forward_median_ci95_pct"]
        ci_text = "不可估"
        if ci and len(ci) >= 2 and ci[0] is not None and ci[1] is not None:
            ci_text = "%.1f%%–%.1f%%" % (ci[0], ci[1])
        lines.extend(
            [
                "### %d. %s（稳健增长分 %.1f｜%s）"
                % (rank, item["name"], item["opportunity_score"], item["capital_growth_label"]),
                "",
                "- 6个月预估收益：%s；%s：%s；历史正收益比例：%s；95%%预测区间：%s"
                % (
                    _opt_pct(item.get("forward_6m_median_pct")),
                    item["downside_metric_label"],
                    _opt_pct(item.get("downside_pct")),
                    _opt_pct(item.get("positive_probability_pct")),
                    ci_text,
                ),
                "- 综合置信度：%s；置信度调整后收益贡献：%.1f%%；60日年化波动率：%s"
                % (
                    item["ranking_confidence"],
                    item["confidence_adjusted_upside_pct"],
                    "不可得" if item["annualized_volatility_60d_pct"] is None
                    else "%.1f%%" % item["annualized_volatility_60d_pct"],
                ),
                "- 压力情景回撤：%.1f%%；回到原值所需涨幅：%.1f%%"
                % (item["stress_drawdown_pct"], item["recovery_required_pct"]),
                "- 买入后路径P10：%s；期间一度跌超10%%概率：%s；路径口径：%s"
                % (
                    "不可估" if item.get("path_adverse_p10_pct") is None else "%.1f%%" % item["path_adverse_p10_pct"],
                    "不可估" if item.get("severe_path_drawdown_probability_pct") is None else "%.1f%%" % item["severe_path_drawdown_probability_pct"],
                    item.get("path_risk_model") or "不可估",
                ),
                "- 预测方法：%s%s"
                % (
                    item["forecast_method"],
                    "；非重叠样本外次数 %s" % item["oos_non_overlapping_count"]
                    if item.get("oos_non_overlapping_count") is not None
                    else "",
                ),
                "- 数据时点：%s；真实PIT/实时观测覆盖：%s"
                % (
                    item.get("pit_quality", "research_backfill_only"),
                    "不可估" if item.get("live_vintage_coverage_pct") is None
                    else "%.2f%%" % item["live_vintage_coverage_pct"],
                ),
                "- 入选原因：%s" % "；".join(item["reasons"]),
                "- 主要风险：%s" % "；".join(item["risks"]),
                "",
            ]
        )
    lines.extend(
        [
        "> 稳健增长分已经按置信度、数据质量、PIT时点质量、独立阶段数与实际波动率折减，不是上涨概率；未通过真实PIT/影子期验证的项目不进入稳健配置层。",
        "",
        "## 新增严格可配置参考",
        "",
        ]
    )
    new_signals = digest["new_strong_attention"]
    if not new_signals:
        lines.append("今日没有新增且通过全部有效性与风险闸门的指数。")
    for item in new_signals:
        lines.extend(
            [
                "### %s" % item["name"],
                "",
                "- 未来6个月稳健预估：%.1f%%（95%%预测区间 %.1f%%–%.1f%%）"
                % (
                    item["forward_6m_median_pct"],
                    item["forward_median_ci95_pct"][0],
                    item["forward_median_ci95_pct"][1],
                ),
                "- 80%%区间：%.1f%%–%.1f%%；历史/模型正收益比例：%.1f%%"
                % (item["forward_6m_p25_pct"], item["forward_6m_p75_pct"], item["positive_probability_pct"]),
                "- 估值：%s；距前高：%.1f%%；趋势：%s"
                % (item["valuation_label"], item["drawdown_from_high_pct"], item["trend_state"]),
                "- 路径P10：%.1f%%；跌超10%%概率：%.1f%%；压力回本涨幅：%.1f%%"
                % (
                    item["path_adverse_p10_pct"],
                    item["severe_path_drawdown_probability_pct"],
                    item["recovery_required_pct"],
                ),
                "- 非重叠样本外次数：%s；收益Brier skill：%s；窗口稳定性：%s"
                % (
                    item["walk_forward_count"],
                    "不可估" if item["brier_skill_pct"] is None else "%+.1f%%" % item["brier_skill_pct"],
                    item["window_stability"],
                ),
                "",
            ]
        )
    lines.extend(["## 持续严格可配置参考", ""])
    continued = digest["continued_strong_attention"]
    if not continued:
        lines.append("无。")
    for item in continued:
        lines.append(
            "- **%s**：6个月稳健预估 %.1f%%；路径P10 %.1f%%；跌超10%%概率 %.1f%%"
            % (
                item["name"],
                item["forward_6m_median_pct"],
                item["path_adverse_p10_pct"],
                item["severe_path_drawdown_probability_pct"],
            )
        )
    if digest.get("suspended_signals"):
        lines.extend(["", "## 暂停评估", ""])
        for item in digest["suspended_signals"]:
            lines.append("- **%s** 本期缺少有效数据或预测，等待恢复后复核。" % item["name"])
    lines.extend(["", "## 信号失效", ""])
    invalidated = digest["invalidated_signals"]
    if not invalidated:
        lines.append("无。")
    for item in invalidated:
        lines.append(
            "- **%s**：%s"
            % (item["name"], "、".join(item.get("invalidation_reasons") or ["未再通过全部闸门"]))
        )
    lines.extend(["", "## 达到收益门槛但被过滤", ""])
    filtered = digest["filtered_candidates"]
    if not filtered:
        lines.append("无。")
    for item in filtered:
        lines.append(
            "- **%s**：6个月稳健预估 %.1f%%；过滤原因：%s"
            % (item["name"], item["forward_6m_median_pct"], "、".join(item["failed_gates"]))
        )
    lines.extend(
        [
            "",
            "## 规则",
            "",
            "- 低置信度不进入严格可配置参考，无论收益点估计多高。",
            "- 严格参考要求：6个月稳健预估超过8%，80%/95%下限分别不低于-5%/-12%，正收益比例不低于65%。",
            "- 路径闸门要求：路径P10不低于-18%，跌超10%概率不高于35%，压力回本涨幅不超过25%。",
            "- 同时必须满足：自身历史、数据正常、至少16次非重叠样本外预测、窗口不低稳、20/60日持续上升趋势确认。",
            "- 真实PIT或已完成影子期验证是严格可配置参考的必要条件；最新修订回填只能研究观察。",
        ]
    )
    return "\n".join(lines) + "\n"


INDEX_TOP5_TASK_CONTRACT = (
    "你负责解释每日稳健增长观察榜。根本目标是资金持续稳步增长，控制回撤、波动和误判优先于追求最高点预测。"
    "覆盖范围必须与输入中的scope_label和included_markets完全一致；"
    "若scope_label为‘美股早间版’，覆盖范围必须写成‘美股三大指数’，且正文只能讨论输入中的三个项目，不得提及范围外市场或指数。"
    "只能使用输入JSON中的数字、原因和风险，不得补充行情、新闻、目标价或买卖指令。"
    "必须保持原排名；每项用一句话说明主要机会与最关键风险；最后用一句话比较确定性与弹性。"
    "必须严格按top_opportunities输入顺序逐项编号，项目数以输入数组实际长度为准，不得凑满5项、按候选层级重新分组或交换名次。"
    "每项必须原样准确表达ranking_confidence：high=高置信度、medium=中等置信度、low=低置信度；不得在同一项混用其他置信度标签。"
    "positive_probability_pct只能称为历史/模型正收益比例，不得改称上涨概率。"
    "annualized_volatility_60d_pct必须称为近60日年化波动率，不得简称年度波动率。"
    "forward_6m_median_pct字段在稳健模型启用后代表冠军模型的6个月点预测，不得称为收益中位数，应称为稳健预估收益。"
    "path_adverse_p10_pct是未来6个月内相对买入点最大不利波动的P10；severe_path_drawdown_probability_pct是期间一度跌超10%的历史/模型概率。"
    "若severe_path_drawdown_probability_pct不低于35%，该项必须明确写出路径风险，不能只讲期末收益。"
    "稳健增长分是风险调整后的横向排序分，不是上涨概率。必须优先解释capital_growth_label、ranking_confidence、reliability_factor、"
    "stress_drawdown_pct和recovery_required_pct。"
    "ranking_confidence为low时必须先说低置信度，只能称为弹性观察，不能使用确定性、最有机会、值得买入等措辞；"
    "不得给出首选、买入、仓位或配置建议，只能解释观察价值和风险；"
    "不得用很高的点预测掩盖分段数据、少量回撤阶段或高波动。输出简洁中文Markdown，不超过700字。"
)


def _compact_market_collection_status(raw: object) -> dict:
    if not isinstance(raw, dict):
        return {}
    out = {}
    for market, entry in raw.items():
        if isinstance(entry, dict):
            compact = {
                k: entry[k]
                for k in ("status", "trade_date", "success_count", "requested_count", "degraded")
                if k in entry
            }
            if compact:
                out[str(market)] = compact
    return out


def _deepseek_commentary(
    digest: dict, output: Path, config_path: Optional[str]
) -> dict:
    if not config_path:
        return {"status": "not_requested"}
    try:
        from weibo_archive import (
            call_deepseek_text,
            deepseek_cache_base_messages,
            deepseek_configured,
            deepseek_named_cache_path,
            load_json_object,
            stable_json_dumps,
            stable_json_hash,
            write_json,
        )
    except ImportError as exc:
        return {"status": "unavailable", "reason": str(exc)}
    config = load_json_object(Path(config_path).expanduser())
    if not deepseek_configured(config):
        return {"status": "disabled_or_unconfigured"}
    model = str(config.get("model") or "deepseek-flash")
    source = {
        "report_date": digest["report_date"],
        "scope_label": digest.get("scope_label"),
        "included_markets": digest.get("included_markets", []),
        "market_trade_dates": digest.get("market_trade_dates", {}),
        "market_collection_status": _compact_market_collection_status(
            digest.get("market_collection_status")
        ),
        "primary_objective": digest.get("primary_objective"),
        "steady_growth_candidates": digest.get("steady_growth_candidates", []),
        "configurable_references": digest.get("configurable_references", []),
        "top_opportunities": digest["top_opportunities"],
        "new_strong_attention": digest["new_strong_attention"],
        "invalidated_signals": digest["invalidated_signals"],
    }
    cache_key = stable_json_hash(
        {
            "model": model,
            "source": source,
            "commentary_contract_version": "v11-prefix-cache-stable",
        },
        24,
    )
    cache_path = deepseek_named_cache_path(
        output / "latest_signals.md", "index_top5", cache_key
    )
    cached = load_json_object(cache_path)
    def complete(markdown: object) -> bool:
        if not isinstance(markdown, str) or len(markdown.strip()) < 240:
            return False
        expected_names = [str(item.get("name") or "") for item in source["top_opportunities"]]
        positions = [markdown.find(name) for name in expected_names]
        if not all(position >= 0 for position in positions) or positions != sorted(positions):
            return False
        confidence_labels = {
            "high": "高置信度",
            "medium": "中等置信度",
            "low": "低置信度",
        }
        all_confidence_labels = tuple(confidence_labels.values())
        for index, (item, start) in enumerate(zip(source["top_opportunities"], positions)):
            end = positions[index + 1] if index + 1 < len(positions) else len(markdown)
            section = markdown[start:end]
            confidence_window = section[:240]
            expected = confidence_labels.get(str(item.get("ranking_confidence")))
            if expected and expected not in confidence_window:
                return False
            if expected and any(
                label != expected and label in confidence_window
                for label in all_confidence_labels
            ):
                return False
            severe_probability = item.get("severe_path_drawdown_probability_pct")
            if (
                severe_probability is not None
                and float(severe_probability) >= 35.0
                and "跌超10%" not in section
                and "路径风险" not in section
            ):
                return False
        forbidden = (
            "首选", "控制仓位", "建议买入", "值得买入", "适合配置", "年度波动率",
            "前两项", "后两项", "确定性最高", "确定性较高",
            "低于置信度调整", "高于置信度调整", "低于置信调整", "高于置信调整",
        )
        if any(phrase in markdown for phrase in forbidden):
            return False
        if source.get("scope_label") == "美股早间版":
            cn_references = ("A股", "中国股市", "沪深", "中证", "创业板", "科创")
            if any(reference in markdown for reference in cn_references):
                return False
        return True

    if complete(cached.get("markdown")):
        return {
            "status": "ok",
            "provider": "deepseek",
            "model": model,
            "cache": "hit",
            "markdown": str(cached["markdown"]),
        }
    messages = deepseek_cache_base_messages(INDEX_TOP5_TASK_CONTRACT) + [
        {"role": "user", "content": "指数机会数据：" + stable_json_dumps(source)}
    ]
    markdown = call_deepseek_text(
        config,
        messages,
        max_tokens=1200,
        temperature=0.1,
        purpose="index_top5_daily",
        thinking=False,
    )
    if not markdown:
        return {"status": "call_failed", "provider": "deepseek", "model": model}
    if not complete(markdown):
        return {
            "status": "call_incomplete",
            "provider": "deepseek",
            "model": model,
            "reason": "commentary_missing_ranked_items_or_too_short",
        }
    write_json(
        cache_path,
        {"provider": "deepseek", "model": model, "cache_key": cache_key, "markdown": markdown},
    )
    return {
        "status": "ok",
        "provider": "deepseek",
        "model": model,
        "cache": "miss",
        "markdown": markdown,
    }


def _load_state(output: Path) -> dict:
    path = output / "signal_state.json"
    if not path.exists():
        return {}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if state.get("schema_version") not in (None, "signal-state-v1", "signal-state-v2", "signal-state-v3"):
            raise ValueError("unknown signal state")
        datetime.strptime(state["last_report_date"], "%Y-%m-%d")
        for field in ("active_signals", "prior_active_signals", "last_decisions"):
            rows = state[field] if field == "active_signals" else state.get(field, {})
            for key, row in rows.items():
                if field == "last_decisions":
                    if type(row["active"]) is not bool or row["active"] != (key in state["active_signals"]):
                        raise ValueError(key)
                    datetime.strptime(row["report_date"], "%Y-%m-%d")
                    if row["trade_date"] is not None:
                        datetime.strptime(row["trade_date"], "%Y-%m-%d")
                    if row.get("closed_signal") is not None and row["closed_signal"]["index_id"] != key:
                        raise ValueError(key)
                elif row["index_id"] != key:
                    raise ValueError(key)
        if state.get("schema_version") == "signal-state-v3":
            if state["active_signals"].keys() - state["last_decisions"].keys():
                raise ValueError("missing decisions")
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ValueError("信号状态损坏，暂停覆盖并等待核对") from exc
    return state


def _signal_transitions(report_date: str, evaluated: List[dict], output: Path) -> dict:
    state = _load_state(output)
    active = state.get("active_signals", {})
    same_day = state.get("last_report_date") == report_date
    prior = state.get("prior_active_signals", {}) if same_day else active
    decisions = state.get("last_decisions", {})
    for key, row in active.items():
        decisions.setdefault(key, dict(active=True, report_date=state["last_report_date"],
                                       trade_date=row.get("trade_date"), new=key not in prior))
    current, suspended, invalidated = {}, {}, []
    available = {x["index_id"]: x for x in evaluated if not x.get("evaluation_unavailable")}
    for key in sorted(active.keys() - available.keys()):
        suspended[key] = active[key]
    for key, row in sorted(available.items()):
        last = decisions.get(key, {})
        repeat = last.get("report_date") == report_date
        passed = bool(row.get("is_strong_attention"))
        decision = dict(active=passed, report_date=report_date, trade_date=row.get("trade_date"))
        if passed:
            current[key] = row
            decision["new"] = key not in active or (repeat and last.get("new", False))
        else:
            previous = active.get(key) or (last.get("closed_signal") if repeat else None)
            if previous:
                decision["closed_signal"] = previous
                invalidated.append(dict(previous, invalidation_reasons=row.get("failed_gates") or [
                    "6个月收益中位数不再达到对应置信度门槛"]))
        decisions[key] = decision
    new_ids = {key for key in current if decisions[key]["new"]}
    continued_ids = current.keys() - new_ids
    return {
        "new": [current[index_id] for index_id in sorted(new_ids)],
        "continued": [current[index_id] for index_id in sorted(continued_ids)],
        "invalidated": invalidated,
        "suspended": list(suspended.values()),
        "state": {
            "schema_version": "signal-state-v3",
            "last_decisions": decisions,
            "last_report_date": report_date,
            "prior_active_signals": prior,
            "active_signals": {**current, **suspended},
            "suspended_ids": sorted(suspended),
        },
    }


def generate_signal_digest(
    report_directory: str,
    output_directory: str,
    deepseek_config_path: Optional[str] = None,
    scope: str = "ALL",
    collection_status_path: Optional[str] = None,
) -> Dict[str, str]:
    normalized_scope = str(scope).upper()
    if normalized_scope not in {"ALL", "MORNING", "US"}:
        raise ValueError("unsupported signal scope: %s" % scope)
    report_suffixes = ("us",) if normalized_scope == "US" else REPORT_SUFFIXES
    reports = [_latest_report(Path(report_directory), suffix) for suffix in report_suffixes]
    reports = [report for report in reports if report]
    if not reports:
        raise ValueError("no valuation reports available")
    collection_status = {}
    if collection_status_path:
        try:
            collection_status = json.loads(
                Path(collection_status_path).read_text(encoding="utf-8")
            )
        except (OSError, ValueError, TypeError):
            collection_status = {"status": "unreadable"}
        expected_slot = "evening" if normalized_scope == "ALL" else "morning"
        if collection_status.get("delivery_slot") != expected_slot:
            raise ValueError("collection manifest slot does not match signal scope")
    statuses = collection_status.get("markets", {})
    if collection_status_path:
        # Exact manifest snapshots win over a newer cached file (e.g. US intraday data).
        selected = []
        for suffix in report_suffixes:
            market = {"cn": "CN", "cn_broad": "CN_BROAD", "us": "US"}[suffix]
            day = statuses.get(market, {}).get("trade_date")
            exact = Path(report_directory) / (str(day) + "_" + suffix + ".json")
            if day and exact.exists():
                selected.append(json.loads(exact.read_text(encoding="utf-8")))
            else:
                cached = _latest_report(Path(report_directory), suffix)
                if cached:
                    selected.append(cached)
        reports = selected

    latest_cn_date = max(
        (str(status.get("trade_date")) for market, status in statuses.items()
         if market in {"CN", "CN_BROAD"} and status.get("trade_date")),
        default=None,
    )
    analytics_config = AnalyticsConfig()
    excluded_reports = []
    excluded_stale_reports = []
    compatible_reports = []
    for report in reports:
        issues = _report_version_issues(report, analytics_config)
        if issues:
            excluded_reports.append(
                {
                    "market": report.get("metadata", {}).get("market"),
                    "report_date": report.get("metadata", {}).get("report_date"),
                    "issues": issues,
                }
            )
            continue
        if collection_status_path:
            market = report.get("metadata", {}).get("market")
            status = statuses.get(market, {})
            if status.get("status") == "previous_close_market_not_open" and "included_index_ids" in status:
                rows = [r for r in report.get("sectors", [])
                        if r.get("index_id") in status["included_index_ids"]
                        and r.get("market") == market and r.get("trade_date") == status.get("trade_date")]
                report = dict(report, sectors=rows)
            freshness_issues = _market_collection_issues(
                report, normalized_scope, statuses
            )
            metadata = report.get("metadata", {})
            if (normalized_scope == "MORNING"
                    and metadata.get("market") in {"CN", "CN_BROAD"}
                    and metadata.get("report_date") != latest_cn_date):
                freshness_issues.append("A股前收盘日期落后于本次可用A股最新交易日%s" % latest_cn_date)
            if freshness_issues:
                excluded_stale_reports.append(
                    {
                        "market": report.get("metadata", {}).get("market"),
                        "report_date": report.get("metadata", {}).get("report_date"),
                        "issues": freshness_issues,
                    }
                )
                continue
        compatible_reports.append(report)
    reports = compatible_reports
    if not reports:
        raise ValueError("no current and version-compatible valuation reports available")
    evaluated = [_evaluate(item) for report in reports for item in report["sectors"]]
    ranked = [_rank_opportunity(item) for report in reports for item in report["sectors"]]
    ranked = sorted(
        [item for item in ranked if item],
        key=lambda item: (-item["opportunity_score"], item["index_id"]),
    )
    candidates = [item for item in evaluated if item.get("is_candidate")]
    strong = [item for item in candidates if item.get("is_strong_attention")]
    filtered = [item for item in candidates if not item.get("is_strong_attention")]
    steady_growth = [
        item for item in ranked if item.get("capital_growth_tier") == "core_candidate"
    ]
    report_date = max(report["metadata"]["report_date"] for report in reports)
    output = Path(output_directory)
    output.mkdir(parents=True, exist_ok=True)
    state_output = output if normalized_scope == "ALL" else output / "morning_state"
    state_output.mkdir(parents=True, exist_ok=True)
    transitions = _signal_transitions(report_date, evaluated, state_output)
    market_trade_dates = {
        report["metadata"]["market"]: report["metadata"]["report_date"]
        for report in reports
    }
    top_opportunities = ranked[:5]
    if normalized_scope == "MORNING" and len(top_opportunities) >= 2:
        has_us = any(item.get("market") == "US" for item in top_opportunities)
        has_cn = any(item.get("market") in {"CN", "CN_BROAD"} for item in top_opportunities)
        replacements = []
        if not has_us:
            replacements = [item for item in ranked if item.get("market") == "US"][:1]
        elif not has_cn:
            replacements = [
                item for item in ranked if item.get("market") in {"CN", "CN_BROAD"}
            ][:1]
        if replacements:
            top_opportunities = sorted(
                top_opportunities[:-1] + replacements,
                key=lambda item: (-item["opportunity_score"], item["index_id"]),
            )
    scope_labels = {
        "ALL": "中美全市场晚间版",
        "MORNING": "中美市场早间版",
        "US": "美股早间版",
    }
    scope_label = scope_labels[normalized_scope]
    if excluded_reports:
        scope_label += "（已排除版本不兼容市场）"
    if excluded_stale_reports:
        scope_label += "（已排除本次未更新市场）"
    digest = {
        "schema_version": "signal-v4",
        "report_date": report_date,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "primary_objective": PRIMARY_OBJECTIVE,
        "decision_readiness": "steady_compounding_research_not_buy_instruction",
        "ranking_method": SCORING_VERSION,
        "market_freshness_gate_version": MARKET_FRESHNESS_GATE_VERSION,
        "delivery_scope": normalized_scope,
        "scope_label": scope_label,
        "included_markets": [report["metadata"]["market"] for report in reports],
        "market_trade_dates": market_trade_dates,
        "market_collection_status": collection_status.get("markets", {}),
        "calculation_versions": {
            "feature_version": analytics_config.feature_version,
            "event_definition_version": analytics_config.event_definition_version,
            "model_version": analytics_config.model_version,
        },
        "excluded_incompatible_reports": excluded_reports,
        "excluded_stale_reports": excluded_stale_reports,
        "collection_run": {
            key: collection_status.get(key)
            for key in (
                "delivery_slot", "started_at", "finished_at", "daily_lookback_years",
                "max_attempts_per_market", "market_timeout_seconds", "morning_publication_policy",
            )
            if collection_status.get(key) is not None
        },
        "steady_growth_candidates": steady_growth,
        "steady_growth_candidate_count": len(steady_growth),
        "configurable_references": strong,
        "configurable_reference_count": len(strong),
        "top_opportunities": top_opportunities,
        "strong_attention": strong,
        "new_strong_attention": transitions["new"],
        "continued_strong_attention": transitions["continued"],
        "invalidated_signals": transitions["invalidated"],
        "suspended_signals": transitions["suspended"],
        "suspended_signal_count": len(transitions["suspended"]),
        "filtered_candidates": filtered,
        "candidate_count": len(candidates),
        "strong_attention_count": len(strong),
        "new_strong_attention_count": len(transitions["new"]),
        "invalidated_signal_count": len(transitions["invalidated"]),
    }
    from .market_overview import build_overview, build_changes
    from .allocation_guidance import build_guidance, local_narrative
    digest["report_snapshots"] = {item["index_id"]: {k: item.get(k) for k in
        ("index_id", "sector", "market", "trade_date", "valuation", "position", "time_to_high",
         "quality_status", "source", "known_at", "data_vintage", "model_diagnostics", "robust_forecast_6m")}
        for report in reports for item in report["sectors"]}
    from .market_overview import fact_hash
    digest["report_snapshots_hash"] = fact_hash(digest["report_snapshots"])
    digest["observation_evidence"] = ranked
    digest["observation_evidence_hash"] = fact_hash(ranked)
    digest["market_overview"] = build_overview(reports, ranked, digest)
    digest["allocation_guidance"] = build_guidance(digest["market_overview"], strong)
    prior_path = output / ("latest_signals.json" if normalized_scope == "ALL" else "latest_signals_morning.json")
    prior_snapshot_path = state_output / "prior_digest_snapshot.json"
    try:
        prior = json.loads(prior_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        prior = None
    if isinstance(prior, dict) and prior.get("report_date") == report_date:
        # Same-day rerun: avoid comparing today's digest against itself.
        try:
            saved_prior = json.loads(prior_snapshot_path.read_text(encoding="utf-8"))
            prior = saved_prior if isinstance(saved_prior, dict) and saved_prior.get("report_date") != report_date else None
        except (OSError, ValueError):
            prior = None
    elif isinstance(prior, dict) and prior.get("report_date"):
        atomic_write_text(prior_snapshot_path, json.dumps(prior, ensure_ascii=False))
    # If prior is missing valid dynamic allocation weights (e.g. yesterday's model call failed),
    # look back through historical signal snapshots for the most recent valid allocation reference.
    from .dynamic_allocation import previous_snapshot
    alloc_prior = prior
    if previous_snapshot(alloc_prior) is None:
        hist_pattern = "*_signals.json" if normalized_scope == "ALL" else "*_signals_morning.json"
        for hist_file in sorted(output.glob(hist_pattern), reverse=True):
            if hist_file.name.startswith("latest_") or hist_file.name.startswith(report_date):
                continue
            try:
                cand_prior = json.loads(hist_file.read_text(encoding="utf-8"))
                if previous_snapshot(cand_prior) is not None:
                    alloc_prior = cand_prior
                    break
            except (OSError, ValueError):
                continue
    digest["change_summary"] = build_changes(digest, prior, "上一同时间段报告")
    digest["narrative"] = local_narrative(digest["market_overview"], digest["allocation_guidance"])
    digest["ai_commentary"] = _deepseek_commentary(
        digest, output, deepseek_config_path
    )
    from .funds.service import attach as attach_funds
    attach_funds(digest, output)
    from .mainland_brief import build_brief, validate_macro
    if collection_status.get('mainland_macro') is not None:
        digest['mainland_macro'] = validate_macro(collection_status['mainland_macro'])
    from .dynamic_allocation import generate as generate_allocation
    digest['dynamic_allocation'] = generate_allocation(digest, deepseek_config_path, alloc_prior)
    digest['mainland_brief'] = build_brief(digest['market_overview'], digest['allocation_guidance'], digest)
    suffix = "_signals" if normalized_scope == "ALL" else (
        "_signals_us" if normalized_scope == "US" else "_signals_morning"
    )
    json_path = output / (report_date + suffix + ".json")
    markdown_path = output / (report_date + suffix + ".md")
    latest_json = output / (
        "latest_signals.json" if normalized_scope == "ALL" else "latest_signals_morning.json"
    )
    latest_markdown = output / (
        "latest_signals.md" if normalized_scope == "ALL" else "latest_signals_morning.md"
    )
    from .funds.rendering import render_funds
    markdown = _render_markdown(digest)
    fund_text = render_funds(digest)
    if fund_text:
        digest["fund_purchase_text"] = fund_text
        markdown += "\n\n" + fund_text + "\n"
    payload = json.dumps(digest, ensure_ascii=False, indent=2)
    for path in [json_path, latest_json]:
        atomic_write_text(path, payload)
    for path in [markdown_path, latest_markdown]:
        atomic_write_text(path, markdown)
    atomic_write_text(
        state_output / "signal_state.json",
        json.dumps(transitions["state"], ensure_ascii=False, indent=2),
    )
    return {"json": str(json_path), "markdown": str(markdown_path)}
