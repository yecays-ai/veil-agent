# VEIL 仓库维护中心

开发者维护设施，不是 Peter 的运行时功能。只读取 Git 与 GitHub API，不访问 `data/peter/`、聊天记录、人设、记忆或密钥。

- 页面：`https://yecays-ai.github.io/veil-agent/`（Lan 已确认启用 GitHub Pages；源为 GitHub Actions，使用官方 `upload-pages-artifact` + `deploy-pages`）
- 构建：GitHub Actions `Repository maintenance`（`.github/workflows/repo-health.yml`）
- 数据：由工作流生成；`main` 不提交快照，唯一历史副本保存在 `maintenance-records` 分支的 `records/` 下（该分支只存数据，不是 Pages 源）。没有数据库和常驻后端。

## 页面包含什么

| 页面 | 数据来源 |
|---|---|
| 总览 | `scripts/repo_health.py` 的真实 Git 行数、周变化、commit；`repo_health_ci.py` 的 CI 与 PR 状态 |
| 架构与体积 | 模块聚合、7/28 天变化、大文件排行、搬运检查；Radon 高复杂度函数 |
| 代码体检 | Vulture 死代码、Radon 复杂度、工具状态、与上次扫描的差异 |
| 历史周报 | 从 Git 第一父提交重建的周快照；GitHub Actions 的 Windows 回归样本；体检历史 |

### 统计口径

- 生产代码：`veil/`、`desktop/`（不含 `desktop/tests/`）、根入口和历史版本的根级 Python 模块。
- 测试代码：`tests/` 与 `desktop/tests/`。
- 文档：仓库 Markdown；`docs/tickets/`、`docs/reports/` 单列为历史文档。
- 维护代码：`scripts/`、CI 工作流、启动/更新脚本和维护面板源码；不计入 Peter 的生产代码。
- 排除：`desktop/emoji-data.js`（生成文件）、`.agents/`、二进制资源、锁文件和其他数据文件。
- 行数按 Git 跟踪文本文件的物理行统计，包含空行和注释；不是字节数、token 或代码复杂度评分。
- 历史周按 UTC 自然周、第一父提交重建；没有提交的周不生成。2026-11 目录重构前后的模块名不能直接逐名对比，页面只对同一模块名的 28 天变化标数字，否则标“新模块”。

## 工具取舍（2026-12-11 隔离试跑）

| 工具 | 结论 | 实测与原因 |
|---|---|---|
| Vulture 2.16 | 保留 | 只扫 `veil/` 与 `scripts/`，6 条生产发现；约 2 秒。框架回调固定形参可能误报，页面不自动修。 |
| Radon 6.0.1 | 保留 | 297 个 D–F 函数，页面列最高 30 个；约 2 秒。只作维护建议，不作合并门槛。 |
| Pyright 1.1.414 | 不保留 | 全量 1,453 条，其中 774 条是动态字典/可选值引起的属性访问告警；缺类型基线，直接接入会把噪声当信号。 |
| jscpd 5.4.3 | 不保留 | 全仓 16 处重复；生产代码仅 2 处、重复率 0.26%；约 22 秒，维护收益低。 |
| pydeps 3.0.9 | 不保留 | `--show-cycles` 未发现循环；与现有 PR 架构检查重叠，没有新增发现。 |
| Bandit 1.9.4 | 不保留 | 247 条；12 条 HIGH 全为非安全用途的 SHA1/MD5，MEDIUM 多为容器/内部 URL/动态表名，噪声大于信号。 |
| CodeQL | 未接入 | 本机下载已因网络失败；GitHub Actions 最简方式是用 `github/codeql-action` 的临时 job（init + analyze），需要 `security-events: write` 或开启 code scanning。两者都超出本轮“不新增检查路径/平台设置”的边界，因此没有落库，也没有实际结果。 |
| Semgrep | 未接入 | 安装持续超时；不把未完成试跑写成“零问题”。 |

安全与密钥仍由现有 gitleaks、`pip-audit`、`npm audit` 和 PR 审查负责；本次没有新增安全门禁。

## 本地生成与预览

```powershell
python -m pip install vulture==2.16 radon==6.0.1
python scripts/repo_health.py --json maintenance/records/repo.json --history-weeks 26
python scripts/repo_health_ci.py --json maintenance/records/activity.json --weeks 12
python scripts/repo_maintenance_scan.py --output maintenance/records/health.json
python -m http.server 8765 --bind 127.0.0.1 --directory maintenance
```

打开 `http://127.0.0.1:8765/`。本地生成的 `maintenance/records/` 不提交；没有 GitHub token 时，CI/PR 区域显示不可用，不会显示为零。没有安装扫描工具时，体检页会显示“未安装”，同样不会显示为零。

## 自动更新

- 每周一 09:15（北京时间）运行：体积、CI 历史、深度扫描，并部署。
- 手动 `workflow_dispatch`：同一套流程，可随时重跑。
- 每次 push 到 `main`：只刷新体积数据并部署；CI 历史、扫描结果沿用上次发布值，不重复抓取。
- CI 历史和深度扫描只在周检、手动触发和维护相关 PR 中更新。
- PR 只有改动维护脚本、工作流或 `maintenance/` 时才运行构建校验，不读取 CI API、不发布。正式任务串行排队，开跑时取最新 main；只有周检和手动扫描写回历史。
- 部署方式：使用 GitHub 官方 Pages 流程（`actions/configure-pages`、`actions/upload-pages-artifact`、`actions/deploy-pages`）；不再通过推送 `gh-pages` 触发网站发布。`maintenance-records` 只存 `records/health.json` 与 `records/activity.json` 作为下一次运行的历史输入。`maintenance/records/` 是本地生成目录，已在 `.gitignore` 中排除。
- 成本：公开仓库的 Actions 分钟免费；不引入付费模型、数据库或常驻服务器。普通 push 约 1 分钟，周检约 2 分钟，主要耗时在 GitHub API 读取 CI 详情。

## Pages 设置

Lan 已确认启用。Settings → Pages → Source: GitHub Actions；URL 为 https://yecays-ai.github.io/veil-agent/。工作流用 `pages: write` / `id-token: write` 走官方部署，另用 `contents: write` 更新只存数据的 `maintenance-records`；不会修改 `main`、分支保护、审查机器人或必需检查。

## 边界

- 扫描结果不增加合并门槛，不自动修代码、不自动开 Issue、不自动开 PR。
- 不建立综合健康评分；不以单文件缩小判断瘦身成功。
- 页面数据是公开仓库信息，不包含正式运行数据和隐私。
