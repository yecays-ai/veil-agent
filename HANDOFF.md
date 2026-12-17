# HANDOFF

P7 双审计复审：费用入口用 Budget 的同一快照，路由状态保留原文件；暂停字段由 PausedTasks 消费。消息操作在 interactions，schema 在 tool_schemas，ongoing 在 profile_maintenance。数字、隔离抓包口径和未结项见原验收页。

P7 双审计：输入监控与 UIA 执行在 windows_input，交互工具文件继续管授权和回执；模型请求传输在 model_client，诊断文本在 diagnostic_report。验收表区分已部署的 #647、当前修订与现场待签项，并列了旧 Brain 代理有实际消费者的迁移路径。

P7-05 隔离收尾：Hub 媒体归 attachment_utils，人设归 persona_versions，聊天投递与后台暂停归各自模块。变更后的三端轨迹、十五个原巨文件与接收方、仍在的依赖回环、前四单及未签的真机/付费项目见 [验收记录](docs/ACCEPTANCE.md)。无需对正式 Peter 写数据来复跑自动测试。

P7-03：实际存储入口看 BrainRead、brain_writer 和 brain_events；页面区间查询由 brain_growth 负责，Dream 通过 dream_profile 返回明确的写入结果。复验使用一份合成的旧库和冷备，核对原文换行、锁、版本、历史证据及删除恢复；保留历史反馈读取只供冷恢复，真实冷恢复不依赖已退役热备。正式库不直接试跑迁移，付费和 P6 F 另验。

P7-02：首轮已在两临时角色和本机离线模型 HTTP 端点抓包。复验时启用网页及本地 stdio，对比普通聊天和工作指令；旧状态只读事实，任务来源、服务与角色开关决定实际权限。保留默认受管命令与显式 detach；P6 F、正式设备与付费仍独立待验。

P7-01：计费与切换复测用隔离角色，按请求 ID 核对 reserve / dispatch / settle，不以总余额代替。后台请求使用选中线路的快照；候选切换后重新核对图片及参数，任务暂停与宿主权限不属于选线。见 docs/ACCEPTANCE.md。

P6 工具收口待复验：看实际请求而非注册总数；普通聊天和明确工作各一份，常驻通用入口 8–10，另列陪伴与按需。操作映射至原有路径、日志与断点语义，旧动作不是可调用工具。详见 docs/ACCEPTANCE.md。
- **P6 v7 宿主修复候选**：已修 Windows 正常退出会杀死明确保留的应用/服务（新增 `run_command.detach`；默认受管任务与超时/停止仍整树清理）；子 Agent 显式相对 `cwd` 按项目目录解析；`subagent`/`mcp_local` 的发现不再依赖配置里存在 `lab`，权限边界不变。已补本地回归，未做付费模型复验，F 仍未签收；未部署、未改正式 Peter 数据。

- **P6 v7 E 候选** 已用隔离 Chat.send、脚本化模型和真实 Windows 子进程跑通接入与调用。合入后由 F 用获准的真模型盲测一句目标，检查工具回执与重启后的调用。

- **P6 v7 D 已合入 #632**：新增并行子 Agent 能力（[subagents.py](veil/tools/subagents.py) + 在 Lab 分组按需展开的 `subagent` 工具），复用 A/B 的宿主命令、真实文件、联网/MCP、后台任务、单次完成通知与共享预算；旧只读 `delegate_agent.py`、`delegate` 工具与 `build` 分组已彻底删除（保留模型页可选 `delegate` 槽位，空值跟随聊天模型）。已在隔离数据 + 真实 `web_agent` HTTP + 真实 `deepseek-chat` 验证并行派单、中途闲聊、单停查资料、另一子 Agent 修复真实 Windows 项目并自动回传测试结果及权限不扩权。

## 当前接手

- **从哪起步**：先看 [STATUS.md](STATUS.md) 的正式运行基线，再看 [ACCEPTANCE.md](docs/ACCEPTANCE.md) 的待验行为。主线、正式服务和真机体验分别记录。更新版本时，核对正式源码提交、服务重新启动和健康结果；只更新代码或 CI 通过，不记为正式已运行。
- **P6 平台 v7 · A → B → C1 → C2 → D 交接**：通用宿主命令与进程树原语在 [host_execution.py](veil/tools/host_execution.py)，真实路径文件与 `read_image` 视觉读图在 [host_files.py](veil/tools/host_files.py)，后台任务与完成通知在 [host_jobs.py](veil/tools/host_jobs.py)，并行子 Agent 在 [subagents.py](veil/tools/subagents.py)。旧工作台/Lab/maintenance（C1）、旧 `windows_files`/固定清单审批链（C2）和旧只读 `delegate`（D）均已清退；E 所需工具注册与热加载基础保持完整。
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
