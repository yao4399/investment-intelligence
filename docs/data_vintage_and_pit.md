# 数据 Vintage、PIT 与生产迁移

版本：`data-vintage-contract-v1`  
生效日期：2026-09-13

## 1. 时间字段

- `trade_date`：指数所属市场的交易日。
- `effective_at`：该观测对应的经济生效日；当前日频来源使用交易日日期。
- `observed_at`：本系统这次真实收到数据的 UTC 时间。
- `known_at`：本系统最早可使用该输入的时间。公共回填来源没有可信的供应商发布时间时，等于 `observed_at`，不得回写为历史交易日末。
- `first_observed_at`：某个经济修订第一次进入数据库的时间。
- `valuation_as_of_date`：估值值本身对应的月度或日度日期，不能由价格日期替代。

## 2. Vintage 等级

- `provider_point_in_time`：供应商明确提供历史时点快照与发布时间。
- `live_observed`：数据在它仍是最新市场观测时由本系统真实取得。
- `live_observed_cached_valuation`：价格为最新观测，但估值字段来自仍在有效期内的已标注缓存。
- `backfilled_latest`：本次下载的是历史区间的最新修订值。
- `legacy_backfill_unknown`：旧库迁移数据；旧 `known_at` 曾由交易日合成，不能作为PIT证据。

每次采集产生唯一 `data_vintage_id`。缓存命中、失败后缓存降级等运行状态只写入
`collection_mode` 和批次记录，不参与经济内容哈希。

## 3. 修订与读取

`daily_metric_revision` 只在价格、估值、方法学或稳定来源发生经济变化时新增修订。
采集时间、vintage ID、缓存状态发生变化但数值不变时，不新增修订。最新状态读取使用
`load_latest()`；历史时点审计必须使用 `load_as_known(cutoff_at)`，后者按
`first_observed_at` 截断，不能读取当时尚未进入系统的回填修订。

公开行情接口的复权价会在重复请求间产生远低于一分钱的浮点抖动。内容哈希按价格/指数
点位两位小数、估值四位小数及比例八位小数规范化；数据库仍保存供应商原始数值。超过
该阈值的变化继续生成修订，完整的标准化输入批次另以 gzip 快照和SHA-256留档。

## 4. 评分与上线边界

回填研究、真实vintage积累期、严格PIT分别使用0.55、0.70、1.00的时点质量因子。
在真实影子期校准完成前，回填或积累期结果最多是研究观察，不能成为稳健增长候选或
严格可配置参考。历史模型的统计置信度与PIT置信度分列，禁止相互替代。

## 5. 安全迁移

压缩工具始终创建新库，不覆盖源库：

```bash
python3 scripts/compact_index_valuation_db.py SOURCE.sqlite DESTINATION.sqlite
```

工具会规范化旧缓存来源标签、折叠连续的等价经济修订、保留真实数值修订和报告快照，
并验证每个 `index_id + trade_date` 的最新经济状态、SQLite完整性和目标库大小。生产切换
前必须另存源库备份；目标验证通过后才能原子替换。旧数据统一保留为
`legacy_backfill_unknown`，不会在迁移中伪造成PIT历史。

## 6. 构建追溯

安装脚本生成 `build_manifest.json`，列出运行时代码文件SHA-256、整体源码树哈希和
`build_id`。采集批次与日报均记录 `build_id`。清单排除数据、报告、账户和日志目录，
不包含API Key、Cookie或飞书配置。
