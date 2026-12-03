# HANDOFF

> M5 停点：旧 P7 磁盘配置保留但不生效；纯历史读取、删除/撤销/永久清除与备份防复活逻辑保留。新 Dream 请求仅带经历、认知与历史锚点，仍兼容旧版待落盘结果。

> M4：短闲聊、相关问句、点名搜索、少候选与自主醒来使用虚构离线样本。Windows 暂离线，云端验证源码、现有数据库夹具与聊天入口；不将假向量的效果或延迟当作真实模型体验。现有关系边和叙述保留，未验证有净收益的第二套情绪检索不接入。

> #518 复审停车点：沿用 M2 的事件事务合并，替代本单逐步 move_stage 写法；Brain Sidecar 回读复用现有时间列识别 Lan 编辑。自动 Dream 用现有日终开端 8 小时，手动与零费用断点恢复不受该窗口限制。未部署。

> 第四阶段 M3 停点（2026-12-04）：独立工作树 `worktrees/phase4-m3-dream`，分支 `fix/phase4-m3-dream`，基线 `origin/main f7ad08c`（含 #517）。复用 `CognitiveConsolidator` 调度与预算，按 `experience.day_end` 划分自然夜每晚给一次 Dream 整理机会；[veil/prompts/defaults/memory.consolidation.prompt.md](veil/prompts/defaults/memory.consolidation.prompt.md) 交还决定权，主动不改记为正常 `completed` 不重跑，`MAX_INPUT_TOKENS` 字节上限由 `16_000` 调至 `24_000` 以适配真实提示词与满区认知快照；新增 `attach_memory`（经 `move_stage` 接入旧事件）与 `close_event`（`status='closed', closed_reason='finished'`，保留正文/阶段/时间线且不归档，`Memory.context` 自动召回与开场跳过 `cold`、`breath_search`/`memory_read`/`memory_timeline` 仍可点名查回）；`closed`/冷存/按需回查字段约定已写入 [docs/phase4-memory-plan.md](docs/phase4-memory-plan.md) 供 M4 使用。定向回归 336/336、`compileall` 与 `git diff --check` 通过；隔离 VEIL Lab（`peter-20261127T170245/r15` 副本 `p4-m3-mock-20261204T025720`，离线 mock，正式 Peter 与数据未动）`run verify` 通过且三条场景与失败恢复实测通过。下一步等待 PR/CI 与 Lan 确认后由 Lan 决定合并，不提前做 M4–M6、不合并、不部署。

> 第四阶段 M2 停点（2026-12-04）：独立工作树 `worktrees/phase4-m2-memory`，分支 `fix/phase4-m2-memory`，基线 `origin/main 58c3bf0`（含 #516）。完成经历整理去掉 `_quotes` 逐字硬拦截（保留 `SECRET` 与来源记录）、认知巩固 `section_capacity` 补齐 `relationship` 以配合 `profile_replace` 满额先压缩再新增、事件故事放通 `revise`（去掉 `missing_facts` 硬拦截）与 `hold(target_id, merge_ids=...)` 重复项合并（保留锁/版本冲突/closed 与原阶段/旧版本回查）、3 份后台记忆提示词去冲突禁令及 `P7_PAUSED = True` 暂停 P7 独立提醒注入与反馈处理（保留历史与原有设置，代码裁撤留到 M5）。定向回归 561/561（29 项活跃 P7 测试按 M2 暂停标记跳过）通过；隔离 VEIL Lab（`peter-20261127T170245/r15` 副本 `p4-m2-mock-20261204T012846`，离线 mock）`run verify` 通过且实测 `enabled=True` 旧配置不再注入 P7。下一步等待 PR/CI、Lan 决定是否需要付费 API 实测及确认后合并，不提前做 M3–M6、不合并、不部署。

> #517 复审补修：提交前已在隔离 SQLite 验证归档失败全量回滚、成功后聊天使用新理解及事件时间线仍保留旧阶段；满额成长区的后台整理已走通原有定时入口。P7 的旧配置和历史保留，暂停时不补跑旧反馈结算；手动删除仍生效，也不触发其他反馈结算。

> 第四阶段 M1 停点（2026-12-04）：独立工作树 `worktrees/phase4-m1-budget`，分支 `fix/phase4-m1-budget`，基线 `origin/main f1a2b16`。完成公共 `Budget.reserve` 按实际请求输入估算（含 `chat`/`autonomy`/`glance`、工具循环、`experience_memory`、`cognitive_consolidation`、`recall_judge`、`event_memory`、`delegate_agent`、`calendar_agreements`）、三态结算（`RequestNotSent` 清零 / 已发未知保守结算 / 实际用量结算）、认知巩固默认日预算调至 `¥1`（保留已有配置）及 `budget_exhausted` 退避+调高预算自动恢复，并核验 `#512` 已有错误落盘无需重复建设。离线受影响回归 628/628（1 项既有跳过）通过；隔离 VEIL Lab（`peter-20261127T170245/r15`，不动正式 Peter/数据）mock `run verify` 与授权 DeepSeek 实调（预算 ¥5 内实耗 ¥0.02464304，待结算 0）均通过。下一步等待 PR/CI 与 Lan 确认后由 Lan 决定合并，不提前做 M2–M6、不合并、不部署。

> 第四阶段 · 记忆系统优化专项启动（2026-12-03，基线 `main 8af0c24`）：M0 开工前只读核查已通过并结案，总案、八条维护与减法原则、M1–M6 边界、P7 裁撤决策（M2 关停、M5 裁撤）及 **M1 最小施工范围**已写入 [docs/phase4-memory-plan.md](docs/phase4-memory-plan.md)。新窗口可直接基于最新 `main` 建独立 worktree 开工 **M1（公共预算预留与后台运行修复）**，严格按该文档范围执行，不提前改动 M2–M5、不触碰正式运行数据。

> 4.1–4.2 停点（2026-12-03）：独立工作树 `worktrees/4.1-4.2-context-cache-search`，分支 `ticket/4.1-4.2-context-cache-search`，基线 `origin/main 8af0c24`。仅把近期经历笔记从历史前移到每轮历史后，更新相关测试及 [B-36](docs/ACCEPTANCE.md)；100K 输入上限保持。`veil-lab` 快照 `peter-20261127T170245/r15` 的两路干净副本 `p41-ab-before-clean-20261203T225310` / `p41-ab-after-clean-20261203T225326` 均 verify 通过，三轮同模型/API 真实对照已记录；更新事件只写入两份实验副本。现有官方 `web_search` 隔离实调返回 2 个可核查来源并按 ¥0.005 结算，Lan 确认不重复接 Flash 工具。定向 383/383 通过；下一步推单一 PR、等 CI，再由 Lan 决定合并和部署。正式 Peter、正式记忆与运行配置未改，Lab 私有内容不要提交。

> #513 首次部署（待 Lan 授权）：旧版 `update.bat` 会先拉代码，无法自行清掉已知的本机打包改动。确认 #513 已合入远端 main、正式目录在 main，且 `git diff --cached -- desktop/package-desktop.cjs` 为空、`git diff -- desktop/package-desktop.cjs` 只有删除 `--tmpdir=.build` 一行。先另存该文件作为回退，再用 `git restore --worktree -- desktop/package-desktop.cjs` 只恢复它，接着正常走 `update.bat` 备份与升级。遇到不同改动就停止核对，不整库 stash/reset。复审代码已取消往正式安装目录直接复制，及阻止更换中转站地址时隐式复用旧 Key。

> 4.0 停点（2026-12-03）：独立工作树 `worktrees/4.0-daily-fixes`，分支 `fix/4.0-daily-fixes`，基线 `origin/main ad56789`（含 #511、#512）。完成 Windows 一键更新旁路打包与失败回滚/重试、预算修改与 `0E-8` 修复、预算及诊断页信息层级整理与折叠、M1 中转站拉取筛选与独立模型参数运行时生效修复，以及实测定位的拉取提示 `[role="status"]` 被 CSS 隐藏和默认 `output_limits` 对比误拦截两处缺陷。开发侧隔离验收已全部跑通（隔离打包升级/保旧重试、Playwright + mock OpenAI 端到端、VEIL Lab `acc40-worktree-20261203T213201` mock `run verify` 与 `run chat`）；正式目录与真实 API 未触碰（注意正式目录 `veil-agent/desktop/package-desktop.cjs` 本机原有未暂存 `--tmpdir=.build` 改动保留未动，本分支已正式吸收该修复，更新前请确认工作树冲突策略）。下一步等待本 PR 远端 CI 全绿及 Lan 在 [B-35](docs/ACCEPTANCE.md) 核验后合并，不自行合并或部署。

> 第三阶段 S2 停点（2026-12-03）：PR #512，独立工作树 `worktrees/p3-s2-dev-maintenance`，分支 `ticket/p3-s2-dev-maintenance`，基线 `origin/main 35d70bf`（含 S1 #511）。完成模块实时/历史状态区分与依赖联动、MCP 错误原始时间戳与自动重连记录、健康调度器与后台整理/巩固异常收集、崩溃脱敏栈帧、自动恢复与待人工处理区块、模块×模型×Token 明细筛选、日志时间窗/模块查询与加强脱敏。隔离验收已由开发侧通过：Playwright Chromium 连接真实隔离服务端跑通 B-34 全部 5 步（0 控制台/页面报错），并修复 `setPage('diagnostics')` 未触发加载与 `cognitive-consolidation-state.json` 文件名两处实测缺陷；VEIL Lab（`peter-20261127T170245/r14` mock run）`run verify` 与诊断核查通过。正式目录、正式数据与真实 API 未触碰；下一步等待 PR #512 远端 CI 全绿及 Lan 确认合并，不自行合并。

> #511 复审三项补修已完成并通过 280 项定向离线回归；不新增模型档位、配置入口或账本，后续只等此版 CI。

> 第三阶段 S1 停点（2026-12-03）：PR #511，独立工作树 `worktrees/p3-s1-global-settings`，分支 `ticket/p3-s1-global-settings`，基线 `origin/main 39ca8fc`。完成设置入口、高级模型参数/预设、内置模型全部用户可操作参数与独立输出上限、聊天模型实际生效状态、提示词恢复默认、总额及自主活动/瞄一眼/经历整理/认知巩固预算编辑。内置模型参数覆盖保存在现有 `models.json`，API Key 只写现有 `.env`，不修改 `character.toml`；即时请求、预算预留及重启读取共用保存值。隔离 fake HTTP 和模型请求验证参数实际发送，同步 #510 后 Python 372/372、桌面 83/83；Electron 虚构后端脚本检查设置导航。首轮 CI 报显式输出长度从 777 被压到 50，已修正且上一轮 CI 全绿；本次内置模型补充待新 CI。无正式数据、正式服务、付费模型操作。下一步仅等待 S1 PR 的 CI/复审与 Lan 按 [B-33](docs/ACCEPTANCE.md) 在隔离副本体验；不要把自动测试算作真实供应商兼容或正式部署。S2 需另从最新 main 开独立分支。

> #506 同步最新 main：保留 #505 隔离收尾、语音未知时长及回归，并保留 C1-UI 头像、收藏、气泡和虚拟卡片改动；统一未知时长为 `--:--`，保留时长更新。合并冲突处理后待 CI 与 Lan 体验验收。

## 当前停点（2026-12-03 · P2 聊天与记忆隔离收尾）

- 从这里读当前结论：[P2 隔离收尾总表](docs/ACCEPTANCE.md)。#502、#503、#504 均已合并，旧条目里的“未合并／等 CI／等批准再模拟”已经不是现状。
- 七天文字和逐日冷启动已完成，工具追问、两次唤醒、两次模拟瞄一眼分别验证。本单保留两处功能修复：旧失败挡住新请求的重复保护、语音加载时的假 0:00。撤下了每轮自动塞旧聊天短摘的实验方案，旧消息继续按需回查。验收证据和未通过项统一放在总表。
- 接话已按 Lan 口径由小蛙抽看五段真实聊天，四段没有抢话题，达到通过线；最新隔离版本也复测了倒水、晚安、换话题、续梗和追问，旧事按需能查。真机列为独立观察，本轮不等，也不冒充通过。
- 下面是历史施工记录，保留当时的失败与限制供溯源，不作为当前开工或验收清单。


## 当前停点（P2-6｜插话、中断、失败与会话一致性）

- **关系证据补修**：沿用已有引用长度及数量边界；插话后同步更新关系采集提示。定向假模型回归核对请求实际收到两个按序来源。

- **小蛙复查修补**：纯聊天首泡前复用现有队列和召回刷新，旧稿照实结算、重算再单独预留；达到边界只保留输入并提示。工具最后一步同样拦旧稿，不消费排队的控制动作。纯聊天空回复沿用失败日志；Web 回归覆盖重开后展示失败并请求回复，不重存用户消息。

- **最后一条 CodeRabbit 评论**：`/new` 后不能从全局处理日志复活旧失败；恢复目标现以当前历史最后请求为准，旧失败不匹配时既不续接也不误标为已回复。新增“失败→新对话→请求回复”回归；已有同会话续接保持通过。定向 29/29、Web 恢复组合 16/16（有重叠）通过。
- **获授权的 Lab 验收**：快照 `peter-20261127T170245/r14`；独立 run `p502-live-acceptance-20261203T012255`，钉住任务分支及本次续接修复代码，模块 verify 通过。冻结代码离线 46/46；实际聊天 HTML/JS 在无界面 Chromium 中连接独立假服务，连发、挑表情包暂缓、刷新不重送、失败可见并请求回复 4 项通过，页面错误 0。真实 DeepSeek 准备期间连发仅 1 次聊天调用；生成中补充 2 次、只送新答；重开后重生成 1 次、原表达完整。Gemini 首次图片调用超时，恢复后一答未回答颜色，重开后明确追问保留历史原图并准确答左红右蓝；前两次未通过记录不抹掉。
- **费用与交付边界**：模型与原配置召回服务均获明确授权，费用上限 ¥1，16 次模型调用含召回判官；账本保守合计 ¥0.76178020，usage 结算 ¥0.27600420，失败恢复估算 ¥0.485776，未结算预留 0。所有费用和私人请求只在 run 内；实验报告为 `reports/acceptance-summary.md`，不要将私人 JSON/原话/快照提交 PR。正式目录指纹核对未变化。原生 Electron IPC、真实麦克风与 Windows 文件选择器、真实外部账号动作和七天模拟未验；已测功能可用隔离证据收口，不要求在正式 Peter 重复机械场景，角色表达仍由 Lan 判断。

- **PR #502 审核补修**：发车前循环收齐刷新召回期间到达的输入；队列暂空时打字/composing/转写状态仍参与等待。重生成恢复原轮所有有效用户气泡及图片，原表达不重复留在历史；工具日志复用 `regeneration_parent_message_id` 和规范工具名关联不同版本，以原参数哈希核查已确认及未知操作，重启后也不重做。未新增模块、配置、账本或付费调用。P2-3 CI 旧断言改为丢弃未送达草稿，同时保留已送达后用户明确要求重说的验证。
- **补修验证**：受影响组合 307 项通过；CI 原失败场景单独通过；完整离线入口收集 2624 项（29 跳过），暴露自主工具入口未初始化重生成字段的 3 项错误，已修复并连同 P2 定向/长任务回归 96/96 通过；桌面 79/79 通过，编译及差异空白检查通过。完整入口另有未修改路径的 3 项未通过：本机缺 `python-docx`、已安装 OpenCode 的真实集成未生成文件、备份用例自动带入本机 desktop-data 后与固定清单不符；未宣称本机全量通过，未为这些环境项扩大本单施工。最新远端 CI 与审查结果留待 Lan 等待。
- **模拟前逐单收口**（前序合并状态已核对远端；体验状态沿用 ACCEPTANCE，不将本次单测当成用户验收）：

  | 工单 | 已交付 / 既有通过记录 | 待验证 / 决策 |
  | --- | --- | --- |
  | P2-1 | #490/#493/#494/#495 已合并；多图、原始顺序、自然拆泡已有 Windows 使用记录（B-24～26） | 本单新增的准备/生成期间连发、空队列输入状态、重生成图文待联合体验 |
  | P2-2 | #496 已合并；实时上下文、来源与指令编辑已有 Windows 使用记录（B-27） | 用本单实际请求快照核对连发与重生成的有效输入；不重复整页验收 |
  | P2-3 | #497 已合并；工具事实、自然收尾及捕获分享已有 Windows 使用记录（B-28）；#499 补图片体验 | 本单回归确认首泡前不发旧草稿、首泡后保留真实送达及副作用；补修 CI 待运行 |
  | P2-4 | #498/#499 已合并；近期经历与历史图片已有 Windows 使用记录（B-29）；冗余小旅行包已移除 | 真实视觉、跨午夜和多模型长对话继续按原交接观察，未冒充本次验收通过 |
  | P2-5 | #500 已合并；提示词减法及收尾补修已交付 | 隔离真实 A/B 的多步行动后空回复仍待复验，表达效果未通过（B-30）；付费复验须批准模型/次数/预算 |
  | P2-6 | #502 定向假模型、Web、历史/断点、版本及本地 Lab 真实模型限定场景；详见上方最新验收 | 最新提交 CI/复审、原生设备与模型首次图片回答质量仍按 B-31 保留；不自行合并 |

  七天模拟仍是独立收尾：上述未通过项先收口，再由 Lan 决定合并、部署到隔离副本和真实模型预算。本单不启动模拟、不修改正式环境。

- **基线与分支**：`origin/main 23284d6`（含 #500），`ticket/p2-6-conversation-consistency`。正式 main、源码、配置、数据与运行实例未改动。
- **实现**：`veil/server/web_agent.py` 在首次模型发送前收齐排队文字/媒体，补充等待复用 composing 并允许本轮 stop 打断；`veil/core/veil_agent.py` 复用 `accept_steer` 保留原图、消息顺序、实际到达时间和去重落盘，按完整表达刷新输入相关召回/背景而不重跑全套准备；首泡前补充丢弃未送达草稿及未执行工具，首泡后保留已经送达和执行的事实。原始输入一旦持久化就先确认界面，防止新增媒体抢到原消息前面。
- **恢复与版本**：失败原因和请求关联复用 `message-processing.jsonl`，重启恢复最近仍有效的失败提示；“请求回复”仅续接与当前请求相符的失败断点，不重发用户消息或复活无关旧任务；复用 `InvestigationCheckpoint.resume_guard` 为重试和匹配原请求的重新生成拦截已有确认/未知副作用，重生成后刷新有效历史及 learned-context 证据缓存。
- **参考取舍**：核对 LangGraph interrupts 的 checkpoint/副作用恢复边界与 SillyTavern 的编辑、swipe 和可见历史说明，只复用 VEIL 已有断点、队列和回复版本。Letta 原消息文档在本轮不可访问，未据其添加新实现；未引入框架、数据库或新调度状态机。
- **隔离证据**：Lab `peter-20261127T170245/r13`，独立 run `p2-6-consistency-20261203T001049` 使用本分支代码；`reports/latest.md` 模块核验通过，mock chat 通过。`reports/p26-scenarios.json`：准备期间补充仅 1 次模型调用；生成期间补充需 2 次调用但旧草稿未送达，完整表达刷新真实离线 Memory 召回查询，外部调用 0。快照与私人资料只留本地，不提交 PR。
- **验证**：新增定向测试覆盖准备窗口合批、原生图片与顺序、未送达草稿/未执行工具替换、首泡后插话、stop、控制动作保序、失败续接和重生成防重放；Python 受影响组合 280/280 通过；补充 HTTP 恢复用例及最终收尾定向 17/17 通过；桌面 79/79 通过，差异空白与改动 Python 编译检查通过。
- **未验证**：真实模型自然表达和实际 Windows 长对谈时序；本轮无付费调用、无七天生活模拟。不要把 mock 或测试通过写成 Lan 体验通过。
- **模拟前剩余**：P2-5 的真实表达 A/B 尚有未通过项，需保留原结论；P2-6 待 PR/CI 与 Lan 验收。前序状态、未完成复验与预算批准均收口后再执行总工单的七天模拟，不开新一轮全仓审计。

> 更新：2026-12-02 · P2-5 在 `ticket/p2-5-prompt-agency` 收口实际生效的压制性默认提示和 Codex 提醒语言，基于 `origin/main 0a0ae83`；未修改本地覆盖或正式数据。定向回归 240/240。隔离 Lab DeepSeek A/B 发现一组多步行动后空回复，已由 PR 分支后续提交补收尾；仍待复验；P2-6 继续处理首泡前补充与插话。

> 更新：2026-12-02 · P2 阶段收口修复单（`fix/p2-cleanup-and-image-view`，基于 `origin/main 0a0ae83`）完成：移除冗余 `travel_pack`、为桌面图片附件加点击放大灯箱并去掉大框套小框、简化花园 PNG 卡片边框、浏览器截屏前等待样式加载，并对照本机实机使用痕迹更新 `docs/ACCEPTANCE.md`。下一步进入 **P2-5（提示词主动性收口）** 与 **P2-6（准备窗口并批/首泡前重算/插话恢复）**。

> 更新：2026-12-02 · P2-4 在 PR #498 已合并至 `main 0a0ae83` 并部署实机运行。

## 当前停点（P2-4｜聊天、自主醒来、瞄一眼与花园的近期经历投影）

- **改动文件**：`veil/brain/recent_experiences.py`（统一只读近期经历投影、瞄一眼-弹幕因果关联 `said_because_of_glance`、非消费式自主/花园/未送出念头投影与 `travel_pack_context` 小旅行包）、`veil/core/veil_agent.py`（取消一次消费交接与自主三条消息上限、接入 `recent_experiences` 与 `travel_pack`、支持瞄一眼短暂图片 `transient_images`、取消 `HISTORY_PHOTO_TURNS = 3` 改为多批次历史图片+按模型 `image_tokens_for_provider` 预检+预算压力先降级最旧图片+非视觉模型历史图降级占位、工具事实与自主 p.s. 本地时间统一）、`veil/autonomy/autonomy.py`（移除 `autonomy.wake.protocol` 与强制四行解析、记录自然 `note`、打通真实视觉瞄一眼与 `visual_status`）、`veil/windows/windows_observer.py`（新增银行/支付/无痕窗口标题硬拦截、瞄一眼显式允许普通浏览器短暂截屏）、`veil/life/life_state.py`（`time_separator` 覆盖跨午夜短间隔、`local_time_label` 统一本地时间与今/昨表达）、`veil/life/life_records.py`（每日待办按本地日历日重置）、`veil/system/request_snapshots.py`（登记「小旅行包」与「近期经历」）、`veil/prompts/registry.py`、`veil/prompts/defaults/memory.recent_experiences.frame.md`、`veil/prompts/defaults/autonomy.previous.frame.md`、`veil/prompts/inline_feedback_allowlist.txt`、删除 `veil/prompts/defaults/autonomy.wake.protocol.md`、`desktop/chat.js`（兼容展示 `note`/`deferred_thought` 及历史 `current_focus`/`next_step`）、`tests/test_p24_recent_experience_and_continuity.py` 及受影响测试更新。
- **验证**：Python 受影响与新增回归 **369/369**（含 `test_p24_recent_experience_and_continuity`、`test_life_state`、`test_glance_continuity`、`test_windows_observer`、`test_autonomy`、`test_chat`、`test_p23_tool_facts_and_capture`、`test_request_snapshots`、`test_free_reply`、`test_prompt_registry`、`test_tool_budget`）、`test_web` **73/73**、桌面 `node --test` **79/79**、`compileall` 0 错误。全程隔离测试，未动正式 Peter、正式 `data/peter` 或付费模型。
- **跨工单边界交接**：提示词主动性收口归 **P2-5**；连发准备窗口并批、首泡前补充重算与插话恢复归 **P2-6**；真实视觉瞄一眼与多模型长对话手感需在 Lan 授权后的隔离实测或真机体验中最终确认。

> 更新：2026-12-02 · P2-3 在 `ticket/p2-3-tool-facts-and-capture` 完成（基于 `origin/main 113d1b0`，含 #496）；独立 PR，等待 CI、CodeRabbit 复审与 Lan 体验，不合并、不部署。

## 当前停点（P2-3｜工具执行事实跨轮留痕、自然收尾与自主浏览捕获分享）

- **改动文件**：`veil/prompts/store.py`（兼容剥离旧版 `chat.send_message` / `voice.frame` 本地覆盖中的过期逐泡协议句同时保留用户定制）、`veil/prompts/defaults/chat.send_message.md`、`veil/prompts/defaults/tool.facts.frame.md`、`veil/prompts/registry.py`、`veil/tools/tools_agent.py`、`veil/system/request_snapshots.py`（登记 `tool_facts` 来源与标题）、`veil/chat/attachment_utils.py`（`CapturePayload`/`CaptureToolResult`、无 JS/断网静态 HTML→PNG 卡片渲染与 base64 图片校验）、`veil/integrations/mcp_services.py`（`mcp__galatea_garden__get_thread` 的 `capture`/`capture_floor`）、`veil/integrations/browser_tools.py`（`browser` 的 `capture` 动作）、`veil/integrations/xiaohongshu_tools.py`（`detail` 的 `capture`/`capture_index`）、`veil/core/veil_agent.py`（`tool_activity_metadata`、`recent_tool_facts_context`、请求内 `_turn_captures` 注册/清理、`send_message(capture_ref=...)` 与 `capture_source` 持久化/历史还原/撤回清理、`_filter_delivered_restatement` 与纯 `send_message` 自然结束单轮推理）、`tests/test_p23_tool_facts_and_capture.py` 及受影响测试更新。
- **12 月 2 日双次无工具模型调用取证与 P2-6 明确交接**：
  - 核查本机 12 月 2 日三次真实快照与请求时间线（`tools.jsonl` 均无工具调用，`01.json` 均为 `sent=False` 预检，`02.json` / `03.json` 为 `step 0` / `step 1` 两次真实 `sent=True` 调用）：
    1. **11:59**（`request_id: 69457b9b0bb348c5bcc2edb9fb8669ff`）：首条消息于 `11:59:05.891` 进入 `processing`/`step 0`，在模型尚未返回前的 `11:59:09.129` 收到用户第二条补充；`step 0` 于 `11:59:10.378` 返回普通正文后，`_tool_chat` 在 `lan_wrote_meanwhile(0)` 立即放出 3 泡并通过 `claim_steer` 触发 `step 1`（再回 2 泡）。
    2. **12:06**（`request_id: ce8e41e0a8a746b8b7a1f87f4c84420b`）：首条消息于 `12:06:11.880` 入队，随后表情包于 `12:06:19.280` 入队——**比该批在 `_send()` 中真正完成准备并标记 `processing`/发出 `step 0`（`12:06:26.997`）早 7.7 秒**。根因是 `web_agent.py` 的 `_wait_for_complete_expression()`/`_chat_batch()` 在进入 `_send()` 前已完成一次出队，随后 `_send()` 耗费 ~8 秒做记忆召回/判官/经历与上下文组装，期间新进 `inbox` 的表情包没有在 `step 0` 发车前合入同一轮请求，只能等到 `step 0` 返回后才走 `claim_steer` 触发 `step 1`。
    3. **13:02**（`request_id: 5ff764b57117464193af0e650e2edc39`）：两段文字合并后，第三条补充文字于 `13:02:22.423` 入队——同样**比 `step 0` 发车（`13:02:28.300`）早 5.9 秒**，触发完全相同的 `step 0` + `step 1` 两次推理。
  - **归位结论**：发送收尾与未重复补话已在本单（P2-3）闭环；上述“进入 `_send()` 前置上下文准备窗口期间新到达的连续输入未合入首轮表达”及“模型尚未送达首条气泡前的并发插话在安全点重算”，严格按 `veil.md` 边界交由 **P2-6** 处理。
- **跨工单边界确认**：时间与跨日/历史图片长期描述/取消 `autonomy.wake.protocol` 归 **P2-4**；压制主动性提示词收口与真实请求盘点归 **P2-5**；连发前准备窗口并批、第一泡前补充重算与完整插话恢复归 **P2-6**。本单均未顺带修改，已在 `veil.md` 与本文明确归位，保证七天模拟前完整收口。
- **未验证与风险**：真实付费模型长对谈手感、真实在线 Galatea Garden / 公共网页 Playwright 真渲染视觉美观度需在隔离验收环境中通过 Lan 体验确认（单测以假模型与可注入 HTML→PNG 渲染函数验证隔离闭环）。正式 Peter、正式 `data/peter`、`persona/instructions/` 均未改动。

> 更新：2026-12-02 · P2-2 在 `ticket/p2-2-context` 完成，基于 `main f691399`；独立 PR，等待 CI 和 Lan 确认，不合并、不部署。

## 当前停点（P2-2｜实时上下文、来源与可编辑指令）

- **核查**：#489 的总工单已合并；#490–#495 已在基线。KI-CO 只参考 README 的人格核、生活线、状态卡与 Prompt/Cache Awareness 分层，不复制页面、存储或双模型架构。
- **真实根因与修复**：指令加载原先只挂旧侧栏点击，新导航与独立窗口没触发；失败后正文仍留“读取中”。现移至统一页面入口，读取结束有内容、空状态或错误；实时上下文页直接复用已有快照视图。独立上下文只增加快照读取权限。
- **追源/编辑**：新快照记录当时来源、原始大小、完整内容指纹及可编辑指令编号；旧快照不凭当前文件反推来源。对比同类上一轮请求，标新增/变化/未变/未发送项；失败原因复用现有 provider-errors。编辑仍经既有 registry、PromptStore 与 API，旧快照不改写；记忆及运行事实只读。
- **检查与证据**：最终聊天/快照/指令/Web/诊断组合 **282/282**、桌面 **79/79**、Electron 假服务完整场景通过（含十轮切换、编辑生效、空/错状态、独立上下文与指令窗口）。Lab 从最新只读快照建独立副本，使用本分支代码，verify 通过并完成 mock chat；常规启用模块都实际进入请求，未使用付费模型。普通长模块取消 12,000 字符裁剪后，Lab 不再报告该次 memory.recalled 诊断裁剪。
- **下一步**：CI 后由 Lan 按 B-27 体验；后续子工单继续沿真实快照做注入断言。正式 Peter、正式数据、正式进程未修改。

> 更新：2026-12-02 · P2-1 自然聊天气泡补修完成代码与定向回归，分支 `fix/p2-1-bubble-split-natural`，基于最新 `main 4b49019`（含 #493/#494）。普通回复不再由程序判断句读：Peter 按一次回车就是一次气泡，2/6/10 行分别显示 2/6/10 泡，不设上限、不合并短句、不看总字数；代码围栏整块保留、连续引用行整块保留，其余普通行照常分泡。`send_message` 工具为保护单轮发送条数，仍保留 4 泡上限并把余量并入最后一条。待 CI 与 Lan 体验验收，不自行合并。

## 当前停点（P2-1 自然聊天气泡补修）

- **改动文件**：`veil/chat/bubble_split.py`（改为按行分泡，代码块/引用块整块保留）、`veil/core/veil_agent.py`（`MAX_BUBBLES` 更名为 `MAX_TOOL_BUBBLES`，仅 `send_message` 使用；普通回复 `split_bubbles(reply)` 不传上限）、`tests/test_bubble_split.py`、`STATUS.md`、`HANDOFF.md`、`docs/ACCEPTANCE.md`。
- **验证**：定向 `tests.test_bubble_split` 20/20、`tests.test_free_reply` 36/36、`tests.test_chat` 123/123、`tests.test_web` 73/73 通过；刷新一致性由“重新打开 Chat 后按存储行读取”覆盖。
- **未验证**：真实模型输出中使用换行的自然程度，以及桌面端真实刷新的肉眼效果，需 Lan 体验。
- **边界**：未触碰正式 Peter、正式 `data/peter`、正式进程、付费接口；未改气泡视觉样式。

> 更新：2026-12-02 · PR #494（`fix/p2-1a-history-photos`，基于最新 `main 1ed1f36`）修复 PR #490 遗留的两个历史图片 Bug：不同 `request_id` 的同组多图按连续 `user` 表达关联；最近可见轮数设为 `HISTORY_PHOTO_TURNS = 3`（连续 3 轮内可见同组原图，第 4 轮起退回占位文字）。待 CI 与 Lan 确认合并，不自行合并。

## 留给 P2-4 的历史图片长期描述约定

- **背景**：过期图片目前退回 `[Lan sent a photo]` 占位文字，仅靠前 3 轮对话上下文无法满足跨天或隔很久再问“之前那张图里是什么”。
- **原则**：归入 `P2-4` 近期经历投影范围，**不提前增加后台额外视觉摘要任务**。优先复用原有聊天文字与 Peter 看图时实际形成的描述（必须有实际视觉依据、讨论来自真实聊天，不得让程序猜图）；只有验证发现现有记录无法保留必要画面细节时，再考虑一次性的简短视觉描述。

> 更新：2026-12-01 · P2-1b（普通回复退出 `send_message`、程序自然拆泡与 `composing` 时暂缓自主发言）已完成并验证，分支 `ticket/p2-1b-bubble-and-autonomy`，基于最新 `main 1ed1f36`。待推送、CI 与 Lan 确认合并；不自行合并。

## 当前停点（P2-1b｜普通回复自然拆泡与 composing 暂缓自主发言）

- **改动文件**：`veil/chat/bubble_split.py`、`veil/core/veil_agent.py`、`veil/server/web_agent.py`、`veil/autonomy/autonomy.py`、`veil/prompts/defaults/chat.send_message.md`、`veil/prompts/defaults/voice.frame.md`、`prompts/inline_feedback_allowlist.txt`，及对应回归测试（`tests/test_bubble_split.py`、`tests/test_autonomy.py`、`tests/test_free_reply.py`）、`STATUS.md`、`HANDOFF.md`、`docs/ACCEPTANCE.md`。
- **边界**：未触碰正式 Peter、正式 `data/peter`、正式进程、付费接口；未修改气泡视觉样式。

> 复审修复：巩固保留完整 replace_old_text，长段落替换不残留旧尾巴；记忆正常演化放行前核对现有 write_journal 的正文哈希，历史操作原因不再为后续无账本改写放行。定向 32 项测试通过；待接入 #491 与最新 main 后联合复验。

> 更新：2026-12-01 · 记忆系统闭环修复（第二批）已完成并验证，分支 `fix/memory-closure-batch2`，基于 `fix/memory-closure-batch1`。待推送、CI 与 Lan 确认合并；不自行合并。

## 当前停点（记忆系统闭环修复 · 第二批）

- **复查补漏**：经历整理优先用消息身份和同批锚点恢复，旧记录缺锚时回到最近可辨认的位置；删除用户消息时复用现有关系证据核验。不主动清掉独立记忆或 Lan 自己锁定的约定。

- **改动文件**：`veil/brain/experience_provider.py`、`veil/brain/event_memory.py`、`veil/brain/cognitive_consolidation.py`、`veil/brain/learned_context.py`、`veil/prompts/defaults/memory.event.group.md`、`veil/prompts/defaults/memory.consolidation.prompt.md`，及对应回归测试（`tests/test_p7_s1_experience_provider.py`、`tests/test_event_memory.py`、`tests/test_p7_s5_growth_loop.py`）、`STATUS.md`、`HANDOFF.md`。
- **边界**：未触碰正式 Peter、正式 `data/peter`、正式进程、付费接口；可按先 `batch1` 后 `batch2` 顺序合入 `main`。

> 复审修复：近期经历每轮读取当前正文，编辑/删除无需等整理或跨日；自主送达按发送结果结算，不受随后中断影响。新增回归覆盖编辑生效、删除生效和中断后的已发送消息。

> 更新：2026-12-01 · 记忆系统闭环修复（第一批）已完成并验证，分支 `fix/memory-closure-batch1`，基于最新 `main f3b5b6d`。待推送、CI 与 Lan 确认合并；不自行合并。

## 当前停点（记忆系统闭环修复 · 第一批）

- **改动文件**：`veil/brain/experience_memory.py`、`veil/brain/cognitive_consolidation.py`、`veil/brain/experience_provider.py`、`veil/brain/experience_feedback.py`、`veil/autonomy/autonomy.py`、`veil/brain/p7_console.py`、`veil/brain/memory_native.py`，及对应回归测试（`tests/test_experience_memory.py`、`tests/test_p7_s2_cache_governance.py`、`tests/test_p7_s1_experience_provider.py`、`tests/test_p7_s4_console.py`、`tests/test_autonomy.py`、`tests/test_event_memory.py`）、`STATUS.md`、`HANDOFF.md`。

## 当前停点（P2-1a｜完整用户表达、多图与历史图片）

- **范围**：只做 `veil.md` P2-1 的第 1–5 项与对应验收场景；第 6、8 项（普通回复退出 `send_message`、程序拆泡、composing 时暂缓自主发言）按工单拆单边界留给 P2-1b，P2-1a 验收通过后再开工。
- **改动文件**：`veil/server/web_agent.py`（批次合并、composing 状态与 `/api/composing`、等待条件、批次气泡先于回复发布）、`veil/core/veil_agent.py`（`_user_content` 有序 parts、`_visible_history_photos` 只跟随最新一次带图表达、删除已无调用的全局折叠）、`desktop/chat.js`/`chat.html`/`chat.css`/`main.cjs`（多图选择与逐张发送、composing 上报与失败重试、选图窗口、取消/重试载荷锁定、表情包发完收面板、待发缩略图样式、接口白名单）、`tests/test_free_reply.py`、`tests/test_chat.py`、`tests/test_desktop_composer_contract.py`。
- **复审修复（同一 PR #490）**：composing 同步失败会重试且不缓存为已发送；语音上传、语音转写、录音失败/取消、选图窗口都正确进出 composing（且 `composing` 超时自动清理、页面首次连接同步）；图片首次发送在网络未确认时锁定 request id 与完整载荷，服务端明确拒绝时允许改配文/增删图且保留 `media_storage` 错误提示；取消的图片不上传不提交，说明文字跟最后一张真正发出的图；`_user_content` 非视觉降级不丢图占位；最新一次带图表达在发新图前追问均可见，发新图后旧图退回占位文字。
- **验证**：定向 `tests.test_free_reply`、`tests.test_chat`、`tests.test_web`、`tests.test_desktop_composer_contract` 共 **235/235** 通过；桌面 `node --test` 78/79（`backend.test.cjs` 1 例受沙盒本地端口限制，CI `Windows desktop` 已过）。
- **未验证**：真实模型的多图理解、“打开表情包面板停留数秒再发送”的真实时序。
- **下一步**：推送分支、开 PR、跑 CI，等 Lan 在真实聊天里按 `docs/ACCEPTANCE.md` B-24 验收；只有 Lan 明确同意才合并。合并后另开 P2-1b 分支，从最新 `main` 起。
- **边界**：未触碰正式 Peter、正式 `data/peter`、正式进程、付费接口；未改权限、预算、记忆与审批。

> 更新：2026-12-01 · 第二阶段总工单 `veil.md` 已在独立文档分支 `docs/phase2-chat-continuity-master-ticket` 提交，待 PR 审核；本次没有修改运行代码、正式 Peter 或验收状态，不自行合并。后续子工单开工先核对最新 main 和实际实现。

> 更新：2026-12-01 · PR #488 已接入最新 `main 455562d`，文档冲突保留双方内容；记忆修复复查新增自主活动失败时的工具归属修复，定向 439/439 通过。待推送及 CI，不自行合并。

## 当前停点（PR #488）

- **分支**：`ticket/memory-leftover-bugs`；接入 #487 后保留其上下文及工具修改，记忆修复不碰正式 Peter。
- **复查补漏**：失败的自主活动没有本轮快照时，不再用并发聊天共享工具列表冒充本轮结果。
- **验证**：自主活动 55/55，其余记忆与相邻模块 384/384；正式数据、进程与付费接口未触碰。等 CI 和 Lan 体验验收，未经同意不合并。

> 更新：2026-12-01 · 第二阶段第一张施工单定向收尾 · 分支 `ticket/phase2-context-tools` · 已合入 `main ebdeca0` · PR #487 更新中，不自行合并。

## 当前停点（2026-12-01 · 第二阶段第一张施工单 · 第二轮）

- **分支/基线**：`ticket/phase2-context-tools`，已合入 `main ebdeca0`；同一个 PR #487 更新，不自行合并。
- **本轮已做（用户已确认继续）**：① `ALWAYS_ON` 46→33，13 个低频工程工具按聊天/自主实际用量移入新组 `lab`(9)/`self`(3) 与 `desktop_control`(1)，`lab_file_digest`/`windows_observe` 保留常驻并写明理由；② 46 个工具描述改回自然英文（保住正式角色英文聊天习惯），常驻工具定义 33,974→27,489 字符；③ 23 个提示词模板去压制/去重（保留 safety.untrusted_*、预算、授权、来源真实性、用户主权），`Never report waking.` 保留；④ 最近瞄一眼前言 1,160→502 字符，时间/预算账本与生活状态改紧凑 brief，删除已无调用的 `life.time_gap.last`；聊天每轮约 −2,000~2,080 字符，自主 wake 每次约 −2,167。
- **验证**：全仓 2,519 用例，4 项与干净 main 相同的环境依赖失败、0 新增回归；Lab 正式角色设定 A/B 各 10 轮：英文占比 0.997/0.999，均 10/10 EN；C 组恢复真实工具表后，模型在“记忆目录”请求下自发 `expand_capability(memory_admin)` 并真实执行 `memory_catalog`（231 条记忆/真实日期 ID），通过；另有 `self` 组未自发展开的负结果与一条 Lab 环境异常，已如实记录。费用本轮 ¥0.666，今日累计约 ¥2.13（预算 ≤¥3）。
- **审查修复**：生活状态紧凑文本补回 `waiting_for`、暂停/阻塞状态与日期、每日待办、日历写入人和最近三项完成标题。定向 run 曾为固定样例在 `system.facts` 追加语言、禁句、旧任务、行动尺度和交付话术，复审后全部撤回。程序只负责把 Lan 自己写的用户设定作为有效长期偏好/边界放进 system 位置，当轮消息可更新或覆盖；真正的“输出上限+空文本”故障仍由程序重试/报错。真实证据口径改为 **B/D 通过、A/C 部分通过**，不再宣称四项全过。
- **未动**：判官、P7 经验注入、经验整理管线、一般跨场景连续性、连发合并/插话、气泡切分与延迟、正常完成轮的长期工具历史、记忆/预算/权限/审批/幂等/备份边界、正式数据与正式进程。
- **下一步**：更新 PR #487 与验收清单、等 CI/CodeRabbit，Lan 用真实聊天按 ACCEPTANCE B-22 验收；合并由 Lan 决定。

## 上一停点（2026-12-01 · 记忆审计 TD 修复）

- **分支/基线**：`ticket/485-memory-td-fixes`，基于 `main 0edb9dd`（#484 已合并）；PR 待开、不自行合并。
- **本 PR**：TD-03/04 送达重试队列截断与静默失败；TD-07 聊天编辑/删除/撤回后不失效 learned-context 证据缓存；TD-10 关闭自动重要度重评默认与后台触发（保留手工重要度、送达记账、排序与桌面手工入口）；TD-09/TD-11 只做定向核查并登记/引用证据，不改代码。
- **验证**：只跑受影响模块；不重跑七天模拟；不含真实记忆/人设/聊天/密钥。
- **下一步**：推送开 PR、等 CI 与复审，Lan 明确同意后再合并；合并后 P8 记忆系统建设阶段按既定条件收尾。
- **观察项**：TD-08 learned-context 证据缓存重启重建耗时；TD-09 送达账本长期增长（已有裁剪，继续观察）。

## 上一停点（2026-12-01 · P8 真实 API 模拟后的定向修复）

- **分支/基线**：`ticket/484-p8-live-fixes`，基于 `main daaec3e`；PR 待开、不自行合并。
- **已完成**：隔离 Lab 真实 API 七天压缩生活模拟（deepseek，记录费用 <¥1，外部工具被 Lab 拦截）跑通；闭环成立，报告/对话/逐日证据/run/r10 快照只留本地作下一阶段对比基线。
- **本 PR 修复**：① 经历整理 event story/grouping 费用结算 TypeError（CacheUsage/None 被 int() 强转）→ 原样交给 Budget.settle，invalid usage 走 settle_estimate；② 认知巩固输出上限被普通聊天 1024 截断 → 模块独立上限 2048、预留/结算同口径、失败记录 stop_reason，普通聊天额度不变；③ 召回判官 H-8 日志显示 116 次失败中 90 次 timeout/model（4.0s；成功 p99 4.3s）→ 默认超时 6.0s，不加重试/降级，Embedding APITimeoutError 列为观察项。
- **验证（只针对修复项）**：affected 模块测试 + 定向 live 验证；不重跑七天模拟，不新增报告/工单文档。
- **下一步**：推送分支开 PR，等 CI 与复审；只有 Lan 明确同意才合并。合并并完成必要体验验收后，结束 P8 记忆系统建设阶段；后续问题按正常使用 Bug 单独处理。
- **阶段收尾提醒**：本次 Lab 产物含真实记忆/人设/聊天/密钥，只允许本地保存，禁止提交、打包外发或写进 PR/工单正文。

## 当前停点

- 首轮 `Tests`：[46433872163](https://github.com/yecays-ai/veil-agent/actions/runs/46433872163)，PR 事件唯一触发；墙钟 16:39、runner 作业 20:23，四个必需矩阵状态全绿，浏览器、桌面与依赖安全扫描通过。
- 第二轮 `Tests`：[46437787913](https://github.com/yecays-ai/veil-agent/actions/runs/46437787913)，墙钟 14:33、runner 作业 18:21；pip/Chromium 缓存命中，Windows 3.12 14:14，全仓 2514 用例（2483 通过、31 跳过）。
- 第二轮是 STATUS/HANDOFF 的 Markdown-only 提交，但 PR 总差异仍含 workflow 文件，所以完整回归正确重跑；它不是纯文档 PR 的快速路径实测。未来纯文档 PR 的快速检查是 Windows 3.12 必需状态内的 `git diff --check`。
- 分支保护原四个矩阵状态与 `audit`、`scanner-report-smoke` 状态名不变；保护设置已读，不需 Lan 修改。

## 下一步

1. 最新 CI 全绿后等待 Lan 确认合并；不再为耗时记录追加提交。
2. 合并后恢复 P8 隔离真实 API 生活模拟（下方交接）。

## 当前停点（工单 479）

- 已完成：客观缺陷修复；经验资格、关系语义、召回联想、故事重写和短期便签的最小减法；桌面/配置/提示词/测试同步清理。
- 保留硬边界：来源真实性、敏感过滤、Lan 否决/锁定/删除、预算、权限、送达确认、幂等和恢复。
- 兼容处理：旧经验/反馈/便签数据不迁移不删除；旧试用账本可读但没有生产调用入口；调度器已抽为通用后台 tick，仍服务经验整理和向量维护。
- 当前验证：Python 受影响组合 **883/883**，桌面 **79/79**，compileall 通过。Lab `peter-20261127T170245/r9` 的 run `p8-memory-closure-final-20261130T194006` `verify` 通过并完成 mock chat；报告为 `veil-lab/runs/p8-memory-closure-final-20261130T194006/reports/latest.md`。
- 未执行：正式数据操作、ACL 调整、付费 API、正式进程启停/部署。

## 下一步（工单 479）

1. PR #482 已合并；本 CI 优化 PR #483 合并后，复用 VEIL Lab 准备 P8 多日真实 API 生活模拟，先确认方式与费用预算，由 lan 授权后运行。
2. 正式数据恢复、ACL、正式进程重启/部署与付费 API 仍需单独授权。

## 上一停点（工单 478）

- **A-05 结案已撤销**：`docs/ACCEPTANCE.md` B-3 改为“原结案已撤销 · 待恢复授权”；原 `out_len=0` 只统计 `output`，漏掉 7 条 `draft`。
- **代码修改**：
  - `veil/brain/experience_memory.py`：事实感知逐字门（`_mask_facts` / `_ascii_word_grams` / `_cjk_prose_windows`）、一次格式修复重试、`manual-review`/`update-pending-review` 的 `recovery-state` 持久账本、`_ensure_recovery_ledger` 旧草稿保全、`_recover_pending`/`_recover_item` 自动消费、覆盖判定与幂等。
  - `veil/brain/event_memory.py`：`missing_facts()` 供事实修复复用。
  - `veil/brain/brain_health.py`：H-8 显式保留窗口/上限、判官原因分组、`degraded`、旧 schema 不可考、恢复积压分离；H-9 读最近一次整理、待处理/已恢复/已覆盖、运行代码与进程启动时间。
  - `veil/prompts/registry.py` + `veil/prompts/defaults/memory.experience.format_repair.md`：格式修复提示词入注册表。
  - `scripts/p6_s2_recover_history.py`：`audit_recovery()` 读取同一份恢复账本，`--audit` 一并输出。
- **审查修复**：拒绝草稿不再绕过质量/密钥门；同批条目保留原始稳定序号；更新审核与恢复状态统一键；旧失败日志每轮幂等补账且读取失败不落永久完成标记；格式修复按调用结构返回并受每日预算约束；H-8 补齐嵌套回退/旧 failure/运行失败，H-9 按恢复时间关闭已解决告警，运行版本钉在进程加载时。
- **验证**：工单原定 8 模块 **175/175**，受影响组合 116/116，备份/Brain/P7 42/42，compileall 通过。修复前 VEIL Lab run `a05-chain2-20261129-20261129T213526`（快照 r5、mock、正式数据 0 改动）保留为旧证据，不作为审查后链路通过声明。
- **未执行**：正式数据恢复、正式进程重启、部署、结案；PR #479 已合并，正式操作仍需 Lan 授权。

## 下一步（工单 478）

- PR #479 已合并；正式数据恢复/重启前单独申请授权。判官 timeout 留待实际验收观察。

## 独占文件（工单 478）

`veil/brain/experience_memory.py`、`veil/brain/event_memory.py`、`veil/brain/brain_health.py`、`scripts/p6_s2_recover_history.py`、`veil/prompts/registry.py`、`veil/prompts/defaults/memory.experience.format_repair.md`、`tests/test_a05_experience_recovery.py`、`tests/test_experience_memory.py`、`tests/test_p5_health_period_orphans.py`、`tests/test_p6_s2_write_and_recovery.py`、`docs/tickets/478-a05-experience-recovery.md`、`docs/reports/a05-experience-recovery-audit-20261129.md`、`STATUS.md`、`HANDOFF.md`、`docs/ACCEPTANCE.md`。

## 上一停点（工单 475 · P7-S4）

- PR #478 已合并为 `9194ed2`，未部署、P7 默认关闭；正式运行目录仍为 `d7fe9ec`。详见 `STATUS.md` / `docs/ACCEPTANCE.md` B-19。

