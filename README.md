# Investment Intelligence

面向中低频投资者的 **macOS 投研工具**。持续跟踪微博、雪球上的研究观点，每日更新中美指数的估值与风险指标。通过菜单栏看板、博主晚报和指数早晚报，支持按周整理观点、按月或季度复核投资假设。

[快速开始](#快速开始) · [配置与运行](#配置与运行) · [研究方法](#研究方法) · [参与讨论](https://github.com/yao4399/investment-intelligence/issues)

## 核心功能

| 模块 | 主要功能 | 输出 |
| --- | --- | --- |
| 优质博主与观点挖掘 | 从阅读池和公开引用关系中发现研究者，提取标的、方向、依据，跟踪观点后续表现 | 博主晚报、原帖链接、观点验证记录 |
| 市场水位监控与研究建议 | 对照历史估值分位、回撤、趋势和下行情景，按风险调整后的相对表现排序 | 指数看板、早晚报、观察分级与风险说明 |
| 采集与通知 | 微博、雪球独立采集，支持增量归档、断点补抓和逐条投递记录 | 本地归档、可选飞书通知、抓取与交付状态 |

**市场覆盖**包括 A 股主流宽基和行业指数，以及道琼斯工业平均指数、标普 500 和纳斯达克 100。

博主晚报与指数报告独立生成，需自行交叉核对观点与行情。系统不执行交易。

## 快速开始

需要 macOS、Python 3.9+ 和 Xcode Command Line Tools。以下步骤可在不配置平台账号、不安装后台任务的情况下验证项目。

```sh
git clone https://github.com/yao4399/investment-intelligence.git
cd investment-intelligence
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements.txt
python3 -m unittest discover -s tests -v
swiftc -typecheck WeiboArchiveMenuBar.swift
```

## 配置与运行

### 1. 配置监控账号

在仓库根目录分别创建 `weibo_accounts.json` 和 `xueqiu_accounts.json`。两个文件都使用 JSON 数组，未启用的平台填写 `[]`。将下方示例替换为有权访问的目标账号。

```json
[
  { "uid": "123456789", "screen_name": "示例账号", "enabled": true }
]
```

按需将 [`.env.example`](.env.example) 复制为 `.env`，配置采集参数和登录信息。公开版不读取浏览器 Cookie 数据库。后台脚本会加载 `.env`，请只填写可信内容。

| 可选配置 | 用途 |
| --- | --- |
| `feishu_config.json` | 飞书消息推送 |
| `index_valuation_email_config.json` | 指数报告与博主晚报的邮件渠道 |
| `deepseek_config.json` | 观点提炼、报告解读等模型功能 |

### 2. 安装后台服务和菜单栏应用

指数任务需要能导入 `pandas`、`numpy` 和 `requests` 的 Python 环境。若自动查找失败，可在 `.env` 中用 `INDEX_VALUATION_PYTHON_BIN` 指定后台任务可访问的 Python 绝对路径。

> 安装服务后会立即启动正常监控，写入归档和检查点，并可能发送已启用的通知。请先核对账号和收件人。仅关闭通知仍会更新本地状态。

```sh
# 在已激活的虚拟环境中生成菜单栏图标
python3 -m pip install Pillow
python3 generate_app_icon.py

# 安装并检查服务
./weibo_archive_service.sh install
./install_menubar_app.sh
./weibo_archive_service.sh status
```

后台从 `~/.investment_intelligence/` 运行。首次安装会复制本地配置，重新安装会保留运行目录中已有的配置。修改源码后需重新安装对应组件。

### 3. 停止或卸载

```sh
./weibo_archive_service.sh stop   # 停止后台任务，保留安装
./uninstall_launchd.sh            # 卸载后台任务
./uninstall_menubar_app.sh        # 卸载菜单栏应用
```

## 研究方法

- **观点验证**：合并同一作者对同一标的、同一方向的密集发言，按 20、60、120 个交易日分别评估。历史回测与前瞻跟踪分开统计，前瞻从观点冻结后的下一个可用交易日开始。代理行情只供参考，缺少可比基准时不计算超额收益。
- **市场水位**：结合 PE、PB 的 5 年与 10 年历史分位、距总收益前高的回撤、20 日与 60 日趋势和波动率，评估未来 6 个月的收益区间与下行情景。行业优先与自身历史比较。
- **观察分级**：区分稳健增长候选、谨慎观察和仅观察。低置信度结果只作观察。评分不代表上涨概率，创新高概率也不等于从当前位置买入的盈利概率。

历史样本受删帖、数据修订和覆盖范围限制。报告仅供研究，不构成买卖指令或收益保证。

[作者发现](docs/author_discovery_design.md) · [预测方法](docs/forecast_methodology.md) · [数据时点](docs/data_vintage_and_pit.md) · [评分规则](docs/scoring_experience_knowledge.md) · [投递可靠性](docs/delivery_reliability.md)

## 项目结构

```text
author_discovery/          研究者发现、观点验证与博主晚报
index_valuation/           指数采集、统计分析与研究报告
weibo_archive.py           微博监控
xueqiu_archive.py          雪球监控
delivery_outbox.py         消息队列与交付记录
WeiboArchiveMenuBar.swift  macOS 菜单栏应用
scripts/                   定时任务与研究验证脚本
tests/                     自动化测试
docs/                      方法与设计文档
```

## 参与讨论

欢迎在 [GitHub Issues](https://github.com/yao4399/investment-intelligence/issues) 报告问题、提出改进建议，或分享能检验研究方法的反例。尤其欢迎讨论如何识别多位博主引用同一来源的观点，以及怎样呈现样本不足时的不确定性。

提交问题时请附上复现步骤、预期结果和实际结果。请使用脱敏示例，避免公开账号、持仓、Cookie、密钥和原始日志。
