import json
from pathlib import Path
from typing import Any, Dict

import numpy as np
import pandas as pd

from .peg import peg_text, historical_peg_text
from delivery_outbox import atomic_write_text


HORIZON_LABELS = {
    "63": "3个月",
    "126": "6个月",
    "252": "12个月",
    "504": "24个月",
    "756": "36个月",
}


def json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        return None if not np.isfinite(value) else float(value)
    if isinstance(value, pd.Timestamp):
        return value.isoformat()
    return value


def _format_number(value: Any, digits: int = 1, suffix: str = "") -> str:
    if value is None or (isinstance(value, float) and not np.isfinite(value)):
        return "—"
    return ("%%.%df%%s" % digits) % (value, suffix)


def report_to_markdown(report: dict) -> str:
    metadata = report["metadata"]
    title = {
        "CN": "# 中国行业估值与创新高统计",
        "CN_BROAD": "# 中国宽基指数估值与创新高统计",
        "US": "# 美国宽基指数估值与创新高统计",
    }.get(metadata["market"], "# 指数估值与创新高统计")
    lines = [
        title,
        "",
        "报告日期：%s　市场：%s　数据状态：%s　数据版本：%s"
        % (metadata["report_date"], metadata["market"], metadata["quality_status"], metadata.get("data_vintage_mode", "unknown")),
        "PIT状态：%s　决策就绪度：%s"
        % (metadata.get("pit_quality", "unknown"), metadata.get("decision_readiness", "unknown")),
        "P2/P3：%s / %s"
        % (
            metadata.get("development_phases", {}).get("P2", {}).get("implementation_status", "unknown"),
            metadata.get("development_phases", {}).get("P3", {}).get("implementation_status", "unknown"),
        ),
        "",
        "| 行业/指数 | PE | PB | 预期PEG | 历史PEG（研究代理） | ERP | 估值依据 | 10年PE分位 | 可用指标得分 | 距参考序列前高 | A股中周期修复 | 稳健后续6月预估 | 6月路径风险 | 12月确认新高概率 | 等待期中位数 | 创新高样本置信度 | 模型诊断 |",
        "|---|---:|---:|---|---|---:|---|---:|---:|---:|---|---:|---:|---:|---:|---|---|",
    ]
    for item in report["sectors"]:
        valuation = item["valuation"]
        position = item["position"]
        own_confirmed = item["time_to_high"]["confirmed_high"]
        supplemental_pool = own_confirmed.get("supplemental_pool", {})
        using_pooled_high = (
            own_confirmed.get("status") != "ok" and supplemental_pool.get("status") == "ok"
        )
        confirmed = supplemental_pool if using_pooled_high else own_confirmed
        diagnostics = item.get("model_diagnostics", {})
        sensitivity = diagnostics.get("window_sensitivity", {})
        walk_forward = diagnostics.get("walk_forward", {})
        predictive_validity = diagnostics.get("predictive_validity", "unvalidated")
        own_forward_return = own_confirmed.get("forward_return_6m", {})
        pooled_forward_return = supplemental_pool.get("forward_return_6m", {})
        using_pooled_forward = (
            own_forward_return.get("status") != "ok"
            and pooled_forward_return.get("status") == "ok"
        )
        forward_return = pooled_forward_return if using_pooled_forward else own_forward_return
        robust_forecast = item.get("robust_forecast_6m", {})
        probability = confirmed.get("probabilities", {}).get("252")
        probability_ci = confirmed.get("probability_95ci", {}).get("252")
        median = confirmed.get("median_days")
        status = confirmed.get("status")
        if status == "insufficient_history":
            probability_text = "样本不足"
        else:
            probability_text = _format_number(None if probability is None else probability * 100, 1, "%")
            if probability_ci and len(probability_ci) == 2:
                probability_text += "（95%%CI %s–%s）" % (
                    _format_number(probability_ci[0] * 100, 0, "%"),
                    _format_number(probability_ci[1] * 100, 0, "%"),
                )
            if using_pooled_high:
                probability_text += "（市场年度池参考）"
        three_year = confirmed.get("probabilities", {}).get("756")
        median_text = (
            "样本不足" if status == "insufficient_history"
            else "未达50%%（3年累计%s）" % _format_number(None if three_year is None else three_year * 100, 1, "%") if median is None
            else "%s交易日" % median
        )
        def _pct(val):
            return _format_number(None if val is None else val * 100, 1, "%")

        forward_return_text = (
            "样本不足"
            if forward_return.get("status") != "ok"
            else "%s（P25–P75 %s–%s）" % (
                _pct(forward_return.get("median")),
                _pct(forward_return.get("p25")),
                _pct(forward_return.get("p75")),
            )
        )
        if forward_return.get("status") == "ok" and forward_return.get("median_95ci"):
            interval = forward_return["median_95ci"]
            forward_return_text += "；中位95%%CI %s–%s" % (
                _pct(interval[0] if len(interval) > 0 else None),
                _pct(interval[1] if len(interval) > 1 else None),
            )
        if using_pooled_forward:
            forward_return_text += "；市场年度池参考"
        if robust_forecast.get("status") == "ok":
            interval80 = robust_forecast.get("prediction_interval_80", [None, None])
            interval95 = robust_forecast.get("prediction_interval_95", [None, None])
            model_label = robust_forecast.get("champion_model", "unknown")
            forward_return_text = "%s（80%%区间 %s–%s；95%%区间 %s–%s；%s）" % (
                _pct(robust_forecast.get("expected_return")),
                _pct(interval80[0] if len(interval80) > 0 else None),
                _pct(interval80[1] if len(interval80) > 1 else None),
                _pct(interval95[0] if len(interval95) > 0 else None),
                _pct(interval95[1] if len(interval95) > 1 else None),
                model_label,
            )
        path_risk = robust_forecast.get("path_risk", {})
        if path_risk.get("status") == "ok":
            path_risk_text = "买入后P10 %s；跌超10%%概率 %s；%s" % (
                _pct(path_risk.get("entry_adverse_p10")),
                _pct(path_risk.get("severe_drawdown_probability")),
                "相似状态模型"
                if path_risk.get("quantile_model") == "continuous_analog"
                else "自身历史基线",
            )
        else:
            path_risk_text = "不可估"
        basis_labels = {
            "pe_ttm": "PE", "pb_lf": "PB", "ps_ttm": "PS", "dividend_yield_ttm": "股息率"
        }
        basis_text = "+".join(
            basis_labels.get(metric, metric) for metric in valuation.get("valuation_basis", [])
        ) or "无"
        validity_labels = {
            "no_incremental_skill": "未优于基准",
            "positive_pseudo_walk_forward_research_only": "伪WF有增益/仅研究",
            "unavailable": "不可验证",
            "unvalidated": "尚未验证",
        }
        stability_text = validity_labels.get(predictive_validity, predictive_validity)
        stability_text += "/窗口%s" % sensitivity.get("stability_grade", "unavailable")
        skill = walk_forward.get("brier_skill_vs_unconditional")
        if skill is not None:
            stability_text += "/WF skill %+.0f%%" % (skill * 100)
        else:
            stability_text += "/WF不足"
        if robust_forecast.get("status") == "ok":
            if robust_forecast.get("challenger_accepted"):
                stability_text += "/挑战模型通过"
            else:
                stability_text += "/复杂模型未胜出→历史基准"
        live_shadow = diagnostics.get("live_shadow_validation", {})
        live_calibration = diagnostics.get("live_prediction_calibration", {})
        stability_text += "/影子%s/live-WF%s" % (
            live_shadow.get("status", "unknown"),
            live_calibration.get("status", "unknown"),
        )
        cn_regime = item.get("cn_drawdown_regime", {})
        if cn_regime.get("status") == "active":
            cn_regime_text = "%s；6月收复前高%s；%s" % (
                cn_regime.get("label", "深回撤修复期"),
                _pct(cn_regime.get("recovery_6m_probability")),
                {
                    "resolved_uptrend": "上升趋势已确认",
                    "rebound_unconfirmed": "反弹待确认",
                    "unresolved_down_or_range": "趋势未修复",
                }.get(cn_regime.get("trend_resolution"), "状态未知"),
            )
        elif cn_regime.get("status") == "inactive":
            cn_regime_text = "未触发（回撤浅于15%）"
        else:
            cn_regime_text = "不适用"
        lines.append(
            "| %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s |"
            % (
                item["sector"],
                _format_number(valuation.get("pe_ttm"), 1),
                _format_number(valuation.get("pb_lf"), 2),
                peg_text(valuation).replace("|", "／").replace("\n", " "),
                historical_peg_text(valuation).replace("|", "／").replace("\n", " "),
                _format_number(
                    None if valuation.get("erp") is None else valuation.get("erp") * 100,
                    2,
                    "%",
                ),
                basis_text,
                _format_number(
                    valuation.get("percentiles", {}).get("pe_ttm", {}).get("10y"), 1, "%"
                ),
                _format_number(valuation.get("valuation_score"), 1),
                _pct(position.get("drawdown_from_ath")),
                cn_regime_text,
                forward_return_text,
                path_risk_text,
                probability_text,
                median_text,
                ("low/市场池" if using_pooled_high else confirmed.get("confidence_grade", "—")),
                stability_text,
            )
        )
    lines.extend(
        [
            "",
            "说明：系统现已分别记录交易生效日、真实首次观测时点和数据vintage；旧历史仍是供应商最新修订回填，不能冒充当时可见数据。P2影子验证比较首次实时观测与后续修订；P3每天冻结预测，只有结果自然成熟后才进入live walk-forward校准。样本门槛未满足时始终仅作研究观察。美国ERP使用FRED的美联储H.15十年期国债收益率，保留实际利率观测日；当前ERP只作诊断，不进入综合评分。稳健6月预估使用126个交易日目标；在历史中位数、固定岭回归、连续相似状态和等权集成间比较，仅当挑战模型在非重叠扩展窗口样本外、前后子区间及方向准确率同时胜出时才启用，否则回退历史中位数。80%/95%区间由非重叠样本外有符号残差校准。路径风险单独统计买入后期间最大不利波动，跌超10%概率和P10模型未稳定胜出时回退自身历史基线。创新高结果继续按实质回撤周期聚类并保留右删失。A股中周期修复状态在回撤达到15%后触发；收复旧高概率不等于当前位置买入盈利概率，只有趋势未修复时才折减推荐可靠性。",
            "",
            "版本：特征 `%s`，事件 `%s`，模型 `%s`"
            % (
                metadata["feature_version"],
                metadata["event_definition_version"],
                metadata["model_version"],
            ),
        ]
    )
    return "\n".join(lines) + "\n"


def write_report(report: dict, output_directory: str) -> Dict[str, str]:
    output = Path(output_directory)
    output.mkdir(parents=True, exist_ok=True)
    metadata = report["metadata"]
    stem = "%s_%s" % (metadata["report_date"], metadata["market"].lower())
    json_path = output / (stem + ".json")
    markdown_path = output / (stem + ".md")
    safe_report = json_safe(report)
    atomic_write_text(json_path, json.dumps(safe_report, ensure_ascii=False, indent=2))
    atomic_write_text(markdown_path, report_to_markdown(safe_report))
    return {"json": str(json_path), "markdown": str(markdown_path)}
