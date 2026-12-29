# Investment Intelligence

面向 macOS 的信息采集与投资研究工具。微博、雪球监控、研究作者发现和中美指数估值共用一个菜单栏入口。研究结果有数据覆盖和样本限制，不构成投资建议。

## 模块

| 入口 | 功能 |
| --- | --- |
| `weibo_archive.py`、`xueqiu_archive.py` | 按账号增量归档，记录补抓进度 |
| `delivery_outbox.py` | 逐条落账，区分已发送、过滤、失败及交付未知 |
| `author_discovery/` | 提取观点，按时间和资产类别验证 |
| `index_valuation/` | 计算估值分位、回撤、趋势和历史条件统计 |
| `WeiboArchiveMenuBar.swift` | 监控状态、研究看板和邮件预览 |

## 本地验证

建议使用 Python 3.9 或更新版本和 macOS 命令行开发工具。以下步骤只运行测试和类型检查，无需账号。

```sh
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements.txt
python3 -m unittest discover -s tests -v
swiftc -typecheck WeiboArchiveMenuBar.swift
```

## 配置和运行

1. 查看 `.env.example`，按需复制为本机的 `.env`。该文件会被 shell 加载，只写入自有、可信且正确引用的配置。仅访问已获授权的内容。
2. 在项目根目录创建 `weibo_accounts.json` 和 `xueqiu_accounts.json`，格式均为 JSON 数组。初始可以使用空数组 `[]`。每条记录填写 `uid`、`screen_name` 和布尔值 `enabled`。发布版没有默认监控对象。
3. 安装前确认后台脚本使用的 Python 环境可导入所需依赖。菜单栏图标生成需要 Pillow，可用 `python3 -m pip install Pillow` 安装到安装脚本支持的 Python 环境。
4. `./weibo_archive_service.sh install` 会安装并启动后台任务，立即执行正常监控，有可能写入检查点和发送已启用的通知。运行目录为 `~/.investment_intelligence`。随后使用 `./install_menubar_app.sh` 安装菜单栏应用。若只想检查源码，无需安装服务。
5. 用 `./weibo_archive_service.sh status` 查看状态。使用 `./uninstall_launchd.sh` 和 `./uninstall_menubar_app.sh` 卸载服务及应用。

## 数据边界

- 发布版不读取浏览器的 Cookie 数据库。需要登录时请自行在本地配置。可选 X 接口依赖自有授权，默认不配置。飞书、邮件和模型服务均需要独立的本地设置。启用前请确认接收方及允许发送的内容。
- 不包含生产数据库、历史推送、真实账号列表、个人配置或运行报告。离线测试使用样例和去除脚本的页面片段。第三方网页变更可能影响解析。
- 关闭通知仍可能写入本地状态。测试请使用隔离目录。请勿提交凭据、操作日志、数据库、邮件、帖子归档或个人研究记录。
- 统计口径见 [预测方法](docs/forecast_methodology.md)、[数据时点](docs/data_vintage_and_pit.md) 和 [评分规则](docs/scoring_experience_knowledge.md)。
