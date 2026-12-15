# HANDOFF

- **P6 v7 C1 候选**：删除 OpenCode/workbench、旧 maintenance 和 Docker Lab Python 执行；A/B 的宿主命令/真实文件/后台任务保留，`host_jobs.py`、`long_task_status` 通用分支及通知链路保持一致。旧 `windows_files`/审批链仍留 C2。

## 当前接手

- **从哪起步**：先看 [STATUS.md](STATUS.md) 的正式运行基线，再看 [ACCEPTANCE.md](docs/ACCEPTANCE.md) 的待验行为。主线、正式服务和真机体验分别记录。更新版本时，核对正式源码提交、服务重新启动和健康结果；只更新代码或 CI 通过，不记为正式已运行。
- **P6 平台 v7 · 交付单 A → B 交接**：交付单 A 已把通用宿主命令与进程树控制原语集中在 [host_execution.py](veil/tools/host_execution.py)（`build_shell_command`、`host_process_kwargs`、`start_host_process`、`terminate_process_tree`、`run_host_command`、`HostCommandResult`、`format_command_result`），并将通用文件工具改为原生操作真实宿主路径、零逐文件审批。交付单 B 直接复用这些启动与进程树终止原语叠加后台运行、状态查询和完成通知，不重写第二套命令执行；C1 已清退旧工作台/Lab/maintenance；旧 `windows_files`/审批链留待 C2。
- **最近一次接力**：已读、个性化记忆及新记忆正文流程已进入正式运行基线。接下来随正常使用看 Peter 能否保留后来的理解、能否只更新有变化的记忆，以及 iPhone 和桌面上的前台已读表现。旧记忆没有在发布时被批量整理。
- **独立 UI 单**：[#612](https://github.com/yecays-ai/veil-agent/pull/612) 涉及一起的日子、收藏、聊天搜索、手机配色和语音倒数。小画框、手机首页重排和设置拆分均未纳入。
- **维护页**：发布和统计口径见 [维护说明](maintenance/README.md)；不从维护网页的更新时间推断 Peter 已更新。
- **日常维护再处理**：宽泛异常分支和过度防御、少数长函数（如 `windows_interaction._invoke`、`brain_health.run_health_scan`），以及按工单号累积的测试。架构增长检查继续沿用，不另开 G1 专项。

## 给来取经的开发者

- **一条聊天时间线，两套外壳。** [手机网关](veil/server/mobile_gateway.py)与[时间线](veil/server/chat_timeline.py)共用数据；[已读前端](desktop/chat-receipts.js)记录可见事实，不给模型猜用户有无看见。想复用，先看[手机通道测试](tests/test_mobile_lan.py)和[聊天回执测试](tests/test_web.py)。
- **记忆正文写理解，经历阶段留原证据。** 从[故事修订](veil/brain/event_story.py)和 [Dream 巩固](veil/brain/cognitive_consolidation.py)看如何保留事件和版本、选择不改正文，以及为什么不把原聊天重复塞给模型。复用前先看[实际验收边界](docs/ACCEPTANCE.md)。
- **同一份生活记录在两端复用。** [生活记录实现](veil/life/life_records.py)负责落盘；[生活页](desktop/chat-life.js)负责展现。便签回复和提醒用不同入口，不把留言变成推送。[生活记录回归](tests/test_life_records.py)适合作为最小接入检查。

## 历史交接

[上一版交接](https://github.com/yecays-ai/veil-agent/blob/34dd32cdc170209b5d611753cf93fc8a36a9af02/HANDOFF.md)保留此前移交与隔离验证记录。记忆设计见 [记忆专项总案](docs/phase4-memory-plan.md)，退役研究见[研究档案](https://github.com/yecays-ai/veil-agent/tree/399d8805d35d84128f95dbccc627654c92b916c8/research)。
