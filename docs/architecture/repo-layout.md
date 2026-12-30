# VEIL 仓库导航

运行从仓库根目录的启动脚本进入；Python 实现在 [`veil/`](../../veil/)，桌面壳和共享前端在 [`desktop/`](../../desktop/)。
先找实际入口，再沿同一职责追踪。当前进度与验收见 [文档索引](../README.md)。

| 要查什么 | 从哪里开始 |
| --- | --- |
| 聊天、模型与预算 | [聊天主循环](../../veil/core/veil_agent.py)、[对话与请求上下文](../../veil/chat/)、[模型配置](../../veil/core/model_settings.py)、[预算](../../veil/core/budget.py) |
| 自主活动与后台任务 | [唤醒与调度](../../veil/autonomy/autonomy.py)、[长任务](../../veil/autonomy/long_tasks.py)、[宿主作业](../../veil/tools/host_jobs.py) |
| 记忆与 Dream | [记忆工具](../../veil/brain/memory_native.py)、[读写与版本](../../veil/brain/storage/)、[召回](../../veil/brain/recall/)、[Dream](../../veil/brain/cognitive_consolidation.py) |
| 生活、日历与账本 | [生活模块](../../veil/life/)、[账本前端](../../desktop/bookkeeping/) |
| 权限与实机工具 | [工具分组和审批](../../veil/tools/)、[Windows 入口](../../veil/windows/)、[外部集成](../../veil/integrations/) |
| Electron、HTTP 与手机 | [桌面壳](../../desktop/main.cjs)、[本机服务](../../veil/server/)、[电脑与手机共享组件](../../desktop/ui/src/)、[手机主页外壳](../../desktop/ui/phone/) |
| 安装、更新与恢复 | [安装与启动](../installation.md)、[冷备与恢复](../backup-and-restore.md)、[运维脚本](../../scripts/)、[系统维护](../../veil/system/) |
| 测试与仓库体检 | [离线回归](../../tests/)、[桌面回归](../../desktop/tests/)、[CI 工作流](../../.github/workflows/)、[维护中心](../../maintenance/README.md) |

## 根目录兼容入口

这七个旧 Python 文件只做命令转发，仍用于旧桌面包、旧更新脚本和已保存命令；修改实现时应进入对应模块，不把逻辑放回兼容入口。

| 根入口 | 实现 |
| --- | --- |
| `web_agent.py`、`web_launcher.py` | [本机服务](../../veil/server/) |
| `veil_agent.py` | [聊天主循环](../../veil/core/veil_agent.py) |
| `setup_fetch.py` | [文件工具安装](../../veil/integrations/setup_fetch.py) |
| `backup_restore.py`、`data_repair.py` | [备份和数据修复](../../veil/system/) |
| `veil_brain.py` | [Brain 诊断入口](../../veil/brain/storage/veil_brain.py) |

回退到历史版本时使用 [离线回滚与重新打包](../installation.md#离线版本回滚与重新打包)，不要使用会拉取最新主线的普通更新脚本。

## 历史归档

- [工单 458 的迁移目录树、旧模块对照与旧分支迁移说明](https://github.com/yecays-ai/veil-agent/blob/64483bb118e391cc9aa036c537630c8c201b7c5d/docs/architecture/repo-layout.md)。旧映射不再是主线导航；其中的 `scripts/dev/migrate_layout.py` 不在当前主线。
- [研究档案](https://github.com/yecays-ai/veil-agent/tree/399d8805d35d84128f95dbccc627654c92b916c8/research)：已结案的历史实验、召回工具和结果，不参与运行。
