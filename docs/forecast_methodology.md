# 六个月指数收益与路径风险预测方法

## 目标

系统预测的是未来126个交易日总收益的条件分布，包括点预测、正收益概率、80%与95%预测区间。它不预测精确价格，也不把历史统计解释为收益保证。

从 v3 起另设独立路径风险目标，不能再由终点收益区间代替：

- `entry_adverse_6m`：未来126个交易日内，总收益财富相对买入点的最低值；
- `peak_to_trough_6m`：同一窗口内最差峰谷回撤；
- `severe_drawdown`：`entry_adverse_6m <= -10%`。

这样可以识别“期间先大跌、期末又收回”的情形。接近前高只是一项状态变量，不能直接等同于高风险。

预测模型输出之后采用的风险偏好、经验折扣、评分权重和候选闸门不属于本预测模型，单独记录在 `docs/scoring_experience_knowledge.md`。

## 为什么不直接使用复杂机器学习

现有单指数历史约22年。六个月非重叠样本只有约25至28个，远小于训练神经网络、随机森林或大规模提升树通常需要的有效样本。Welch与Goyal（2008）发现大量股票市场收益预测变量在样本外不稳定；Campbell与Thompson（2008）表明，经济约束可带来小幅但有意义的改善。Gu、Kelly与Xiu（2020）的机器学习结果来自大规模个股横截面，不能直接外推到三个指数的短时间序列。

因此本系统采用固定、小规模、可回退的冠军/挑战者设计，而不是调参寻找最好看的回测。

## 候选模型

1. 历史中位数：无条件基准。
2. 旧分桶模型：回撤、估值、趋势和水下时间的离散相似状态。
3. 固定岭回归：估值、回撤、水下时间、20/60/252日收益、60日波动率和200日均线距离；惩罚系数预先固定，不在本样本调参。
4. 连续相似状态：对上述特征做稳健标准化，以连续距离寻找近邻；按独立回撤阶段等权，并向无条件基准收缩。
5. 岭回归与连续状态等权集成。

## 样本外验证

- 每个预测起点只使用当时已经成熟的六个月结果。
- 预测起点至少相隔126个交易日，避免把重叠收益误当成独立证据。
- 所有可用候选在同一组起点上比较。
- 挑战模型只有同时满足以下条件才替换历史基准：MAE至少改善5%；样本外R²为正；方向准确率不下降；前、后两个子样本MAE都改善。
- 若旧分桶模型有至少16个公平样本外预测，也参加同场比较。
- 概率预测仅在Brier分数优于历史正收益基准时启用，否则回退基准概率。
- 跌超10%的路径概率用Brier loss验收，路径P10用pinball loss验收；两者都要求整体优于历史基准且前后子窗口方向一致，否则回退指数自身历史路径基线。

这套门槛是保守的。它宁愿显示“复杂模型未胜出”，也不把样本内拟合包装成预测能力。

当非重叠样本外次数不足时，系统不再把路径风险留空：只要自身历史至少有24个成熟月末观察和6个独立阶段，就输出明确标注的自身历史路径基线；收益预测仍保持不可用。路径基线不能升级收益置信度，只用于防止“数据少反而看起来没有风险”。

## 区间与限制

80%和95%区间由非重叠样本外的有符号残差分位校准，允许上下行误差不对称；旧版绝对残差强制对称，可能掩盖更厚的左尾。区间表达结果不确定性，不是参数均值置信区间。当前输入仍是供应商最新修订回填数据，不是严格的历史时点可见数据；中国部分序列还有分段与代理数据。因此结果保持“研究用途”，待积累每日真实vintage后再做完全PIT验证。

## 真实运行期校准

从 P2/P3 接入开始，每个市场日报在首次生成时把模型概率、六个月收益预测、路径风险预测、透明基线、输入 vintage 和当时的财富指数水平写入不可覆盖的 `live_model_prediction`。同一天重跑报告不会改写这份预测。

结果仅在未来交易日自然到达126/252日后成熟。校准以月末起点汇总，同时单列至少相隔126个交易日的非重叠起点数；比较收益MAE、创新高与深回撤Brier loss、路径P10 pinball loss。只有影子数据修订质量通过、成熟起点和非重叠起点均达版本化门槛、模型在各目标上稳定优于冻结基线时，才允许形成 `live_shadow_validated`。在此之前状态为 `accumulating`，不能提高推荐等级。

## 主要研究依据

- Welch, I. and Goyal, A. (2008), [A Comprehensive Look at the Empirical Performance of Equity Premium Prediction](https://www.ivo-welch.info/research/journalcopy/2008-rfs.pdf).
- Campbell, J. Y. and Thompson, S. B. (2008), [Predicting Excess Stock Returns Out of Sample](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=1212066).
- Moskowitz, T. J., Ooi, Y. H. and Pedersen, L. H. (2012), [Time Series Momentum](https://w4.stern.nyu.edu/facdir/lpederse/papers/TimeSeriesMomentum.pdf).
- Gu, S., Kelly, B. and Xiu, D. (2020), [Empirical Asset Pricing via Machine Learning](https://doi.org/10.1093/rfs/hhaa009).
- Gibbs, I. and Candès, E. (2021), [Adaptive Conformal Inference Under Distribution Shift](https://papers.neurips.cc/paper_files/paper/2021/hash/0d441de75945e5acbc865406fc9a2559-Abstract.html).
