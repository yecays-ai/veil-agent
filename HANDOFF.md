# HANDOFF

- **P6 v7 C2 候选**：删除旧 `windows_files`、桌面专用文件读写/扫描/整理、固定清单审批、`desktop_files` 分组及 `/api/desktop-tidy/revert` 路由/UI/测试；新增通用宿主看图工具 `read_image`（走模型真视觉输入，并拆出 `veil/tools/host_files.py`）；历史 `desktop_tidy_runs.jsonl` 可通过独立脚本 `scripts/restore_legacy_tidy.py` 列表、预览和无覆盖恢复。A/B 的宿主命令、通用文件与后台任务，以及预算/自主次数审批和桌面窗口控制均保留。下一棒可按顺序推进 D（完整子 Agent）。

## 当前接手

- **从哪起步**：先看 [STATUS.md](STATUS.md) 的正式运行基线，再看 [ACCEPTANCE.md](docs/ACCEPTANCE.md) 的待验行为。主线、正式服务和真机体验分别记录。更新版本时，核对正式源码提交、服务重新启动和健康结果；只更新代码或 CI 通过，不记为正式已运行。
- **P6 平台 v7 · A → B → C1 → C2 交接**：通用宿主命令与进程树原语在 [host_execution.py](veil/tools/host_execution.py)，真实路径文件与 `read_image` 视觉读图在 [host_files.py](veil/tools/host_files.py)，后台任务与完成通知在 [host_jobs.py](veil/tools/host_jobs.py)。旧工作台/Lab/maintenance（C1）和旧 `windows_files`/固定清单审批链（C2）均已清退；D/E 所需工具注册与后台任务基础设施保持完整。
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
