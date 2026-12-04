# 当前状态

> 第五阶段 G1/G5 · 自主预算动态分配（#529 待审）：页面仅编辑每日自主总金额与每日最多唤醒次数，单次改为剩余额度（扣实际支出及待结算预留）÷ 剩余次数的只读参考值；自然醒和自主闹钟共用次数，少花的钱留给后面。自主工作台也用本次剩余分配，委派等子请求记入同一自主池，不另设固定单次金额。保留 60 步／15 分钟、瞄一眼独立最多 4 步及全程序日／月硬预算，活动记录保存实际分配与触线原因。Lab 页面到醒来、次数限制、重启读回通过；受影响 Python 489 项（2 项跳过）、桌面 93 项通过；另有 1 项本机 OpenCode 实际集成在未修改主线也同样失败。未改默认配置或 Dream，未合并、未部署、未跑付费 API。

> 第五阶段 G1/G5：事件新增、改写与待提交恢复共用 Brain 写事务，去掉旧投影写入。提交时核对事件版本；旧修订只补记已落盘结果，不重放过时稿。历史账本、来源、手改与锁保护保留。

> 第五阶段 G1：清掉未被运行时调用的旧追问匹配器、两个已失效的召回参数和两份退役联想提示词。现行召回、去重及历史读取不变。

> 第五阶段 G1/G5：[#527](https://github.com/yecays-ai/veil-agent/pull/527) 收拢六个记忆只读路由，共用鉴权及目录、正文响应；接口和权限不变。验证与 CI 见 PR。

> 第五阶段 G1：桌面启动和聊天轮询不再预拉旧记忆页数据；打开记忆页才按需加载，保留旧的经历阶段拆分、移动与记忆操作。

> 第五阶段 G1：移除已结案的 P7 验收、P3-4 一次性维护及 Ombre 旧布局清理脚本和对应专测。历史报告与正常备份、恢复入口保留；不改变 Peter 的运行行为。

> M6-Fix：Dream 对 facts/growth 使用整区重写，growth 上限调整为 3000 字节；保留 Lan 编辑保护、版本与恢复；整理期间若 Lan 改了分区，本次不覆盖，素材留给下一次正常整理。旧版档案迁入 facts 的手写段落沿用 Lan 编辑保护。隔离回归通过，VEIL Lab 真实快照上的 DeepSeek Dream 已成功写入 growth；#521 已合入，真实体验验收见验收清单。

> M5 · 裁撤 P7 的情境注入与聊天/醒来/工具反馈执行：移除注入提供者、提示词和设置开关；Dream 不再写新的独立情境候选，也不回灌旧经验/反馈。旧候选、反馈管理与备份证据保留，认知与经历整理照常。

> 第四阶段 M4 · 自然想起与主动回查分开：冷存事件不从聊天／醒来向量候选绕回；判官明确选不出相关记忆时保留置顶，不用开场旧段补满。一个已等到超时的向量请求不再重复等待，仍可降级到原有关键词匹配。点名搜索结果直接附可翻时间线的事件 ID；未引入独立情绪索引或新的提示词。

> 第四阶段 M3 · #518 复审：自动整理限定在现有本地日终后的 8 小时，手动整理与已付请求的断点恢复不受限；新经历接回旧事走 M2 原子合并，保留 Peter 的旧叙述、旧版本与阶段证据。已完结事件仍可在记忆页和工具回查，Lan 已编辑的事件不会被 Dream 收起。225 项定向回归通过，覆盖真实请求组装读到新理解及历史回查。

> 2026-12-04 · 第四阶段 M3 Dream 梦境整理与记忆演化（`fix/phase4-m3-dream`，基于 `origin/main f7ad08c`，已合入 #518）：1) **每晚一次机会，主动不改算正常完成**：复用 [veil/brain/cognitive_consolidation.py](veil/brain/cognitive_consolidation.py) 现有定时调度与预算（不新开后台、不与 `experience_memory` 重复整理），按 `experience.day_end`（默认 `23:30`）划分自然夜，每晚给一次整理机会；[veil/prompts/defaults/memory.consolidation.prompt.md](veil/prompts/defaults/memory.consolidation.prompt.md) 将决定权交给角色，返回空列表（原样放着）记为 `completed` 不重跑；`RequestNotSent`/预算不足/写入中断沿用 M1 区分与 `pending_commit` 零费用恢复；`MAX_INPUT_TOKENS` 字节上限由 `16_000` 放宽至 `24_000` 以适配完整提示词与满区认知快照。2) **用现有入口更新认识与关联事件**：[veil/brain/event_memory.py](veil/brain/event_memory.py) 新增 `attach_memory`（单阶段新经历经 `move_stage` 接到旧事件）与 `cognition_updates` 既有 `profile_replace` 先压缩再新增，保留原阶段、来源、旧版本与 Lan 的编辑/锁定/删除保护，不涨容量、不接回 P7。3) **事件正常完结与冷存约定**：`EventMemory.close_event` 写入 `status='closed'`、`closed_reason='finished'`（与阶段搬空 `CLOSED_EMPTIED` 区分），保留正文、阶段与时间线，新阶段或改写自动重开；[veil/brain/memory_agent.py](veil/brain/memory_agent.py) 在 `Memory.context` 自动召回与开场跳过 `cold` 记忆，`breath_search`、`memory_read`、`memory_timeline` 仍可点名查回，并将字段约定写入 [docs/phase4-memory-plan.md](docs/phase4-memory-plan.md) 交给 M4。**验证**：定向 18 个记忆与巩固模块回归 **336/336**（含新增 `test_phase4_m3_dream` 4/4，同步更新 `test_p8_memory_subtraction` 解析键断言）通过，`compileall` 与 `git diff --check` 通过；隔离 VEIL Lab（`peter-20261127T170245/r15` 副本 `p4-m3-mock-20261204T025720`，离线 mock，正式 Peter 与数据未动）`run verify` 通过，且在 Lab 探针副本跑通①夜间原样保留不重跑、②新理解进入下一轮聊天且旧阶段原话可查、③事件完结后普通召回不打断但点名可查、④真实失败与写入中断按 M1 恢复。

> 2026-12-04 · 第四阶段 M2 记忆自主权与防御减法（`fix/phase4-m2-memory`，基于 `origin/main 58c3bf0`，已合入 #517）：1) **经历整理松绑**：[veil/brain/experience_memory.py](veil/brain/experience_memory.py) 移除 `_quotes` 逐字硬拦截及对应掩码正则/窗口函数，正当引用可与 Peter 自己写的理解共存并保留 `covers`/`source`，继续保留 `SECRET` 敏感过滤，不批量重放历史积压。2) **认知满额可改**：[veil/brain/cognitive_consolidation.py](veil/brain/cognitive_consolidation.py) `_existing_cognition_snapshot` 补齐 `relationship` 的 `section_capacity`，配合已有 `profile_replace` 与先 `revision` 后 `new` 排序，在保留 4 分区字节上限、Lan 锁定和手改保护（不涨上限、不自动挤掉旧条目）的前提下先压缩或替换旧认知再保存新理解。3) **同一件事能重写与去重**：[veil/brain/event_memory.py](veil/brain/event_memory.py) `revise` 移除 `missing_facts` 硬拦截（允许当前故事省略旧细节，原阶段、来源及 `event-versions.jsonl`/Brain 历史版本仍保留可查）并新增 `merge_into`；[veil/brain/memory_native.py](veil/brain/memory_native.py) 放通 `hold(target_id, merge_ids=...)` 在事件记忆上的正文重写与重复项归档合并，保留锁、`seen` 版本冲突、closed 与删除保护。4) **后台提示词减法与 P7 暂停**：精简 `memory.experience.prompt.md`、`memory.event.story.md`、`memory.event.story.merge.md` 中冲突/重复禁令（`memory.consolidation.prompt.md` 无冲突禁令未改）；[veil/brain/experience_provider.py](veil/brain/experience_provider.py) 设置 `P7_PAUSED = True` 并在 [veil/core/veil_agent.py](veil/core/veil_agent.py)、[veil/autonomy/autonomy.py](veil/autonomy/autonomy.py)、[veil/brain/cognitive_consolidation.py](veil/brain/cognitive_consolidation.py) 暂停 P7 独立提醒注入、`experience_reflect` 与反馈写入/结算，覆盖原先已开启配置同时保留历史与磁盘设置文件（代码裁撤留到 M5）。**验证**：定向 18 个测试模块 **561/561**（含新增 `test_phase4_m2_memory` 4/4；29 项既有 P7 活跃注入/反馈测试按 M2 暂停标记跳过）通过，`compileall` 与 `git diff --check` 通过；隔离 VEIL Lab（`peter-20261127T170245/r15` 副本 `p4-m2-mock-20261204T012846`，离线 mock，正式 Peter 与数据未动）`run verify` 通过，且在 Lab 副本内将 `experience-injection.json` 置为 `enabled: true` 实测确认 `enabled=False, hints=0, has_reflect=False`、认知三区容量可正常读取。

> #517 复审补修：事件故事改写、阶段归并与重复记忆归档共用原有 SQLite 写事务；注入归档失败验证全量回滚，成功后由下一轮聊天与事件查询读回两代内容。隔离假模型也经后台定时入口跑通满额成长区先改短再新增。P7 暂停不覆盖旧设置，打开历史反馈页或手动删除反馈，均不结算暂停前遗留项；删除和永久删除仍可用。

> 2026-12-04 · 第四阶段 M1 预算与后台运行修复（`fix/phase4-m1-budget`，基于 `origin/main f1a2b16`，已合入 #516）：1) **公共预留统一口径**：[veil/core/veil_agent.py](veil/core/veil_agent.py) `Budget.reserve` 新增 `estimate_reserve_amount` 按实际 `messages`/`tools`（经 `estimate_request_tokens` + `conservative_token_ratio(input_token_ratio)` + `image_tokens_for_provider`）估算输入并夹紧到 `max_input_tokens`，`chat`/`autonomy`/`glance`/工具循环、`experience_memory`、`cognitive_consolidation`、`recall_judge`、`event_memory`、`delegate_agent`、`calendar_agreements` 均已接入，移除各处 `max_input_tokens = input_bytes` 临时改写与重复估算。2) **三态结算**：补齐 `experience_memory`、`event_memory`、`calendar_agreements` 的 `mark_dispatched` 与 `recall_judge` 等处的 `RequestNotSent -> release_not_sent`（未发出清零 / 已发未知按预留保守结算 / 有实际用量按 usage 结算）。3) **认知巩固预算与退避恢复**：[veil/brain/cognitive_consolidation.py](veil/brain/cognitive_consolidation.py) 默认日预算由 `0.05` 调为 `1.0`（保留已有用户配置，[veil/server/web_agent.py](veil/server/web_agent.py) 同步回退默认），`budget_exhausted` 复用 `cooldown_until` 指数退避（不计入 `consecutive_failures`，避免诊断页误报 error）并记录当时额度快照，调高巩固日预算或共享日/月总预算后立即解除退避恢复。4) **#512 错误日志核验**：确认 `experience_memory` 与 `cognitive_consolidation` 的 `RequestFailed`/`provider_error`/`timeout` 已写入 `experience-memory.jsonl` 与状态文件并接入诊断页，未重复造机制。**验证**：受影响 15 个模块离线回归 **628/628**（1 项既有跳过）通过，`compileall` 与 `git diff --check` 通过；隔离 VEIL Lab（快照 `peter-20261127T170245/r15`，正式目录与正式数据未动）：mock run `m1-budget-mock-20261204-20261204T001123` 在 ¥1 日预算下 `run verify` 与 `run chat` 通过（同预算旧 `r15` 代码因全窗口预留直接触发 `BudgetExceeded`）；授权真实 DeepSeek run `m1-budget-live-20261204-20261204T001320`（预算上限 ¥5）完成聊天实调（`chat` 预留 ¥0.1103 / 结算 ¥0.00886408、`recall_judge` 预留 ¥0.010572 / 结算 ¥0.00545712）及认知巩固 `budget_exhausted -> failure_backoff -> 调高至 ¥1.0 恢复完成`（预留 ¥0.022808 / 结算 ¥0.01032184），总支出 ¥0.02464304、待结算 0。

> 2026-12-03 · 4.1–4.2 上下文与缓存（`ticket/4.1-4.2-context-cache-search`，基于 `origin/main 8af0c24`，待 PR/CI）：官方 `deepseek-flash` 支持 1M 上下文，当前本机输入上限 100K、80 轮成批裁剪；正式账本 DeepSeek 4,855 次聊天调用最大 54,862、P95 38,775 输入 Token，12 月 3 日 158 次缓存上报总体命中 87.3%，暂无扩容依据。真实请求快照发现近期经历笔记在聊天历史前，更新或缺席时截断后续可复用前缀；本批只把该笔记放到历史后，正文仍逐轮读取，正常记忆与召回保留。隔离 Lab 同快照、同模型/API、三轮长历史对照：经历更新后旧版 20,857 输入/10,624 命中/¥0.021619/17.46 秒，新版 25,440 输入/17,152 命中/¥0.017958/15.20 秒；三轮合计旧版聊天 ¥0.042248、新版 ¥0.053699，受缓存预热与模型输出差异影响，不能宣称总体费用已稳定下降。定向 383/383 通过；两路 Lab verify 通过。官方独立 Search API 已由现有 `web_search` 提供，Grok/Gemini 可调用；按 Lan 确认不新增 Flash 模型内联网工具。隔离实调得到 2 个官方来源、¥0.005 预留与结算，跨轮承接复用 #504/#507 回归。正式 Peter 未发测试消息、未部署；本批隔离实验账本合计约 ¥0.91（含失败请求保守结算，低于授权上限 ¥3）。详情见 [B-36](docs/ACCEPTANCE.md)。

> #513 复审补修：桌面发布只重命名完整包，取消向正式目录直接复制；回滚受阻时保留旧包供下次恢复。中转站改地址须显式填入该地址的 Key，原地址测试仍可复用。旧版首次更新前只迁移已确认的单行打包改动，详见 [B-35](docs/ACCEPTANCE.md) 与 HANDOFF；不在正式目录演练。

> 2026-12-03 · 4.0 日常使用问题与配置管理收尾（`fix/4.0-daily-fixes`，基于 `origin/main ad56789`）：一次性收口第三阶段遗留的四项日常使用阻塞。1) **Windows 一键更新**：`desktop/package-desktop.cjs` 改为 `desktop/.build/staging-out` + `--no-tmpdir` 旁路打包，校验 `VEIL.exe` 与 `resources/app.asar` 后带退避重试原子替换旧目录，失败自动保留/回滚旧版并支持中断恢复及故障注入检查；`update-main.cmd` 打包前同步校验 `data\session.lock`。2) **预算管理**：新增 `format_cny` 修复前后端及各明细中的 `0E-8`/科学计数法显示；开放总预算与模块小数输入（`min="0.01" step="any"`），通过 `window.syncModelsView` 防止模型页覆盖已改预算，区分“实际支出 / 预留（待核对） / 可修改基础上限”，修复总额锁同步与 `glance` 分类缓存失效。3) **预算及诊断页 UI**：前置常用快捷入口、可编辑表单与故障处理，折叠正常模块证据、历史/日志溢出与低频系统/崩溃详情，消除 `.diag-system` 双重嵌套卡片边框。4) **模型管理收尾（M1）**：新增中转站 `/models` 拉取（`POST /api/models/fetch`）、点选与搜索筛选，补齐自定义模型 `reasoning_field`/`input_modalities` 编辑；修复 `autonomy`/`glance` 独立模型切出时不传各自 `max_output_tokens` 及 `delegate` 忽略 `cfg.models.root` 的问题。**隔离实测同时发现并修复两处真实缺陷**：`desktop-redesign.css` 曾把带 `[role="status"]` 的拉取状态提示藏掉，以及 `hub.save_models` 对比未改动的默认 `output_limits` 会误拦截保存。**已完成开发侧隔离全流程验收**（详见 [B-35](docs/ACCEPTANCE.md)）：隔离 Windows 打包升级/失败保旧重试演练通过、Playwright Chromium 连接真实隔离服务端与 mock OpenAI 端到端通过（0 控制台/页面报错）、VEIL Lab `acc40-worktree-20261203T213201` mock `run verify`（33/33 工具）与 `run chat` 通过；正式目录、正式数据及付费 API 未触碰。

> 2026-12-03 · 第三阶段 S2（PR #512，`ticket/p3-s2-dev-maintenance`，基于 `origin/main 35d70bf`）：复用现有诊断页、Brain P5 巡检与预算账本，完成开发者维护收口。修正模块运行状态（区分“运行中 / 已连接 / 连接中 / 最近有成功记录 / 空闲 / 已暂停 / 出错 / 未知”），为模块展示依赖关系与上游异常联动；补齐 MCP 错误原始时间戳、Brain 健康定时巡检异常落盘（`health-reports/scheduler-status.json`）、认知巩固与经历整理异常、及服务崩溃脱敏栈帧（`web_service_traceback.txt`）；诊断页新增“自动恢复与待人工处理”区块、日志时间窗/模块筛选查询、Brain 巡检/预算跳转入口，强化 JSON/URL/查询参数密钥脱敏；预算页与诊断页接入 `costs.jsonl` 的模块 × 模型 × 调用次数 × 费用 × Token（含已知/未知缓存与估算口径）可筛选明细。**已完成开发侧隔离全流程验收**：Playwright Chromium 驱动真实隔离服务端跑通 B-34 全项（0 控制台/页面报错），期间定位并修复 `setPage('diagnostics')` 未自动加载及认知巩固状态文件名（`cognitive-consolidation.json` / `cognitive-consolidation-state.json`）两处真实缺陷；VEIL Lab 独立 run（`p3-s2-diag-verify-20261203T195838`，mock）`run verify` 与诊断核查通过；正式 Peter、真实 API 与正式运行配置未触碰。详情见 [B-34](docs/ACCEPTANCE.md)。

> #511 复审补修：后台整理每次预约读取最新预算；自定义请求体不可要求同次生成多份补全；经历整理保留原模型，不继承聊天高级参数。定向 Python 280 项通过。

> 2026-12-03 · 第三阶段 S1（PR #511，`ticket/p3-s1-global-settings`，基于 `origin/main 39ca8fc`）：现有设置页集中链接 P7 经验注入、认知巩固、自主活动、MCP、提示词和预算；模型设置新增按聊天/记忆后台/自主活动/瞄一眼/委派任务分别保存的高级参数、请求体/头、预设和恢复默认；内置 DeepSeek 等模型可直接编辑模型名、地址、API Key、最长输入、独立输出上限、思考模式、推理字段、图片输入能力和价格，普通回复及工具轮次上限也在页面可改，保存值参与模型请求及费用预留；配置总览按聊天实例实际加载的模型显示生效状态。提示词恢复默认保留本机覆盖备份。预算页可改总额、自主活动、瞄一眼、经历整理和认知巩固上限，重启后保留。同步 #510 后隔离 Python 372 项、桌面 83 项通过；正式 Peter、真实 API 和真实账号均未触碰。首轮 CI 发现的显式输出长度回归已修正且上一轮 CI 全绿；本次内置模型补充待新 CI 与 Lan 隔离体验验收；S2 未开工。验收步骤见 [B-33](docs/ACCEPTANCE.md)。
> #510 P2 收尾 C：瞄一眼开关变化由下一次普通聊天请求带入，不单独发起回复；打字、录音或挑图暂缓自然醒和瞄一眼，不延迟已到点的自主闹钟。生活时间锚点、语音时长保留。未部署，隔离验收见 B-32。

> #509 上下文减法：自主醒来不重复带自主流水，安静或失败的瞄一眼后仍保留上一条已显示弹幕。明确约定保留原句出处及确认请求；沿用 #507 的跨会话工具事实与按需回查。

> #508 桌面聊天：忙时可以录音插话，空「+」菜单不会卡住其他聊天窗口；麦克风授权接到录音时不中断等待。真机体验见 B-31。

> P2 三项补查（2026-12-03）：旧工具记录复用聊天历史入口按工具、关键词和日期查询；花园发帖确认与实际发布分开显示。表情包纯发送的自然收尾在 #497；模型耗时与有实际工具结果的后续推理另计。细节见验收 B-28。 同批清掉搜索、近期工具与经历中重复的叮嘱，保留事实和状态。

## 2026-12-03 · 第二阶段聊天及记忆

#502、#503、#504 已合并；七天文字、逐日冷启动和已补的隔离功能证据统一见 [P2 隔离收尾总表](docs/ACCEPTANCE.md)。本单代码与文档待 PR/CI，接话由小蛙看五段真实聊天，四段自然，按 Lan 标准通过；最新隔离版也验证了换话题不会塞回旧对话、明确提及时仍可回查。按本轮范围可进入第二阶段 UI，其他真机体验另从日常记录核查。

> C1-UI 聊天预览分支（`fix/c1-ui-chat-cards`）：主窗与独立小窗的消息气泡去掉附加尾巴；头像与消息成为同一节点，删除、撤回、刷新和收藏筛选不再留下孤立头像；收藏空状态改为提示卡。礼物/转账改为卡片本身承载消息，统一宽度与最小高度，收下后不再提供退回；未取得语音时长时不显示假的 0:00；移除顶栏无效的独立小窗按钮和小窗重复的头像按钮，仍可从侧栏拖出小窗、点击头像更换。已生成虚构内容的主窗/小窗/空收藏预览；定向测试通过，全套桌面有一项隔离环境的既有本机服务连接失败；真实 Electron 与 Lan 视觉验收未完成，不代表已部署。

## 历史状态记录

以下保留各时点的施工判断；若和总表不同，以总表为准。


> P2-3 补修：网页搜索结果跟随原聊天轮次，短结果保留，长结果按条折叠；过窗后通过原聊天搜索找回已保存来源，不重复搜网页。通过隔离真实 DeepSeek 的三项追问与旧聊天回查；真实 Windows/MCP 体验仍记录在验收表。

> #502：插话合批刷新关系约定的原消息引用，补充内容与出处一起进入下一次请求。

> #502 复查修补：纯聊天在首泡前收到补充会重算，工具步数或纯聊天重算次数用尽时保留输入但不发旧稿；空回复写入现有失败记录，重启后可请求回复。远端 CI 和 Lan 的体验验收仍独立。

> P2-6 复审与 Lab 验收：修复 `/new` 后“请求回复”误续旧失败调查，仅当前有效历史关联的失败可续接；旧任务执行事实仍保留。定向 29/29、Web 恢复组合 16/16 与 Lab 冻结代码离线 46/46 通过；真实聊天页面的隔离浏览器验证 4 项通过、脚本错误 0。获授权后完成 DeepSeek 连发/生成中补充/重生成及 Gemini 重开后的历史原图承接；Gemini 首次超时、恢复后一答未答颜色，明确追问后正确识别左红右蓝，保留质量未通过记录。账本保守合计 ¥0.76178020（上限 ¥1），无未结算预留。原生 Electron、真实麦克风/系统选择器与七天模拟未验，不自动认定 Lan 表达体验通过。私人证据仅留本地 Lab。

> P2-6 审核补修（PR #502）：准备期间刷新召回后再次收齐新输入；队列暂空时仍等待打字、录音/转写、挑表情包和上传状态；重新生成恢复整段有序图文，并复用工具日志核对原轮及历次版本的已执行/未知结果，避免 checkpoint 被后续版本替换后重放副作用。P2-3 回归区分首泡前废弃草稿与首泡已送达后的真实重复请求。P2-1 至 P2-6 模拟前清单归 HANDOFF 当前停点；真实模型、Windows 联合体验和七天模拟仍未通过本轮验收。补修验证后推送原分支，申请 CodeRabbit 审查即停，不合并、不部署。

> P2-6（`ticket/p2-6-conversation-consistency`，基于 `origin/main 23284d6`，含 #497–#500）：补齐准备窗口合批与首泡前重算，补充图片保留原生图文 parts 和到达时间；未送达旧草稿及其未执行工具不再先行发布/执行，已送达消息和真实工具结果保留。输入落盘后按顺序确认界面，停止可打断补充等待；“请求回复”复用当前失败任务的 investigation checkpoint，重试及重新生成复用确认事实拦截重复副作用，重生成后失效旧证据缓存。失败原因写入既有处理记录，刷新/重启可见并提供现有继续入口。未新增依赖、配置、数据库或调度框架。定向场景与受影响回归、Lab mock 验证见 HANDOFF 与 ACCEPTANCE B-31；待最终 CI 和 Lan 体验，不合并、不部署，不运行付费模型或七天模拟。

> 更新：2026-12-02 · P2-5 提示词引导收口（`ticket/p2-5-prompt-agency`，基于含 #497/#498 的 `origin/main 0a0ae83`）：从系统事实和能力分组说明移除笼统的请求范围约束；召回为空只说明本轮未召回；时间间隔可自然提及；Codex 提醒遵循角色语言，保留事件真实性与不可信文本边界。保留正式本地覆盖与人设，不动正式运行数据。定向回归 240 项通过；隔离 Lab DeepSeek A/B 已运行，但新版在一组工具开放场景多步行动后空回复，真实表达效果未通过验收。

> 更新：2026-12-02 · P2 阶段收口修复单（`fix/p2-cleanup-and-image-view`，基于最新 `origin/main 0a0ae83`，含已合并 #498）：① 移除冗余的「小旅行包」（`travel_pack`），切模型/重启本已携带完整 `history` + `recent_experiences` + `tool_facts` + `life_state`，不重复喂提要；② 修复聊天图片附件体验：取消图片外层多余 `.msg-file-card` 框并新增点击放大查看原图灯箱（`#image-lightbox`，支持 Esc/点背景关闭）；③ 简化花园 PNG 卡片去除大框套小框；④ 公共浏览器 `browser(action="capture")` 截屏前短暂等待 `load`（最多 4 秒）以加载页面样式；⑤ 对照本机 `0a0ae83` 实机使用痕迹同步 `docs/ACCEPTANCE.md`（B-15~B-29 标为「已通过（Windows 使用过）」）。

> 更新：2026-12-02 · P2-4（PR #498 已合并至 `0a0ae83`）完成近期经历投影、真实视觉瞄一眼、跨日时间、多批次历史图片及去四行汇报/去自主三条消息上限。

> 更新：2026-12-02 · P2-3（`ticket/p2-3-tool-facts-and-capture`，基于 `origin/main 113d1b0`，含 #496）完成核心施工与受影响/新增回归验证，待独立 PR / CI / CodeRabbit 复审与 Lan 体验验收，不自行合并。实现：① 发送协议与提示词统一：`PromptStore.text` 自动剥离旧版 `chat.send_message` / `voice.frame` 本地覆盖里的过期逐泡协议句并保留用户人设/礼物/转账/语言定制，`veil/prompts/defaults/chat.send_message.md` 与 `veil/tools/tools_agent.py` 能力变更播报同步新协议；② 跨轮工具事实投影：`recent_tool_facts_context` 从既有 `tools.jsonl` 提取 `[confirmed]`/`[unconfirmed]`（`succeeded`/`failed`/`partial`/`unconfirmed`）关键事实与脱敏 MCP/花园目标结果标识（`tool_target`/`result_id`），统一注入普通聊天与自主醒来及请求快照 `tool_facts`；③ 去除发过消息后的 `not work_since_message` 盲目吞文字逻辑（改为 `_filter_delivered_restatement` 仅去重真实已送达正文）并让纯 `send_message` 成功批（无 `done=false` 与插话）直接自然结束当前轮次，消除无意义第二次推理；④ 通用有界 `capture_ref → send_message` 分享链（覆盖花园 `mcp__galatea_garden__get_thread` 的 `capture`/`capture_floor`、公共浏览器 `browser(action="capture")` 及 `xiaohongshu` `detail(capture=True)`），复用意图保存附件、`capture_source` 跨轮记忆及撤回清理，未发捕获在请求结束即丢弃且不写 `tools.jsonl` 图像字节。已完成 12 月 2 日 `11:59`/`12:06`/`13:02` 三次无工具双调可核查取证并明确归位 P2-6 交接。验收见 `docs/ACCEPTANCE.md` B-28。

> 更新：2026-12-02 · P2-2（`ticket/p2-2-context`，基于最新 `main f691399`，含已合并 #490–#495）完成施工，待 PR/CI 与 Lan 体验验收，不自行合并。新版导航统一触发加载，独立上下文/指令窗口正确初始化；实时上下文复用请求快照，显示模块来源、原始大小、发送/预检状态、相对上一轮的变化及模型失败记录。可编辑项跳至既有指令编辑器；Brain、运行事实、工具结果保持只读。修复最近列表最后一轮漏步骤，正常长模块不再按 12,000 字符截断（仍保留既有请求诊断总量上限、脱敏与显式截断提示）。未新增模块、配置、依赖或模型调用。验收见 `docs/ACCEPTANCE.md` B-27。

> 更新：2026-12-02 · P2-1 自然聊天气泡补修（`fix/p2-1-bubble-split-natural`）：普通回复改为“每按一次回车就一个气泡”，移除 P2-1b 留下的 4 泡上限、100 字拆分门槛、18 字短句合并，以及“有代码围栏或引用行就整段不拆”这四项限制；代码块与连续引用保持整块，`send_message` 工具自身的 4 泡条数边界保留。定向 `test_bubble_split` 20、`test_free_reply` 36、`test_chat` 123、`test_web` 73 全过；待 CI 与 Lan 体验验收，不自行合并。

> 更新：2026-12-02 · PR #494（`fix/p2-1a-history-photos`）修复 PR #490 遗留的历史图片同组关联与轮次边界（`HISTORY_PHOTO_TURNS = 3`），过期图片的长期画面描述留给 `P2-4` 复用既有记录承接；待定向测试、CI 与 Lan 确认合并，不自行合并。

> 更新：2026-12-01 · P2-1b（普通回复退出 `send_message`、程序自然拆泡与 `composing` 时暂缓自主发言）完成代码与定向回归，分支 `ticket/p2-1b-bubble-and-autonomy`，基于最新 `main 1ed1f36`（含 #490/#491/#492）；待推送、CI 与 Lan 确认合并，不自行合并。

> 提示词减法：经历整理不再笼统排除 work chatter，按产品纲领保留有意义的共同工作与能力建设经历；不新增输出禁令。真实模型记忆取舍仍待隔离验收。

> 复审修复：巩固保留完整 replace_old_text，长段落替换不残留旧尾巴；记忆正常演化放行前核对现有 write_journal 的正文哈希，历史操作原因不再为后续无账本改写放行。定向 32 项测试通过；待接入 #491 与最新 main 后联合复验。

> 更新：2026-12-01 · 记忆系统闭环修复（第二批：证据性能/演化判定、事件停用词与 `growth` 预算路径）完成代码与隔离回归，分支 `fix/memory-closure-batch2`，接续 `fix/memory-closure-batch1`；待 CI、复审与 Lan 体验验收，不自行合并。

> 本地记录复核补漏：自主记录继续沿用既有证据指纹字段，避免仅因准入规则升级就让旧候选失效；新增旧指纹兼容与实际结果变化回归。

> 复审修复：近期经历每轮读取当前正文，编辑/删除无需等整理或跨日；自主送达按发送结果结算，不受随后中断影响。新增回归覆盖编辑生效、删除生效和中断后的已发送消息。

> 更新：2026-12-01 · 记忆系统闭环修复（第一批：确定性断链收口）完成代码与隔离回归，分支 `fix/memory-closure-batch1`，基于最新 `main f3b5b6d`（含 #490）；待 CI、复审与 Lan 体验验收，不自行合并。

> 更新：2026-12-01 · P2-1a（完整用户表达、多图与历史图片）已在 PR #490 合并。

## 记忆系统闭环修复 · 第二批（2026-12-01）

> 复查补漏：删掉已整理的游标消息，不跳过下一条新消息；删掉关系约定的唯一原始证据后，下一轮不再作为已确认事实注入。

- **核查结论与本批最小修复**：
  1. **P7 证据大文件扫描与切文件缓存抖动（[veil/brain/experience_provider.py](veil/brain/experience_provider.py)）**：`_source_cache` 改为按文件名保留最近多个文件并支持增量追加解析；超过 2MB 的追加型日志（如 `tools.jsonl`）改用二进制子串预筛选加按 key 增量命中缓存，避免在 150ms 预算内反复全量 `json.loads` 24MB+ 文件。
  2. **记忆正常演化导致 `evidence_invalid`（[veil/brain/experience_provider.py](veil/brain/experience_provider.py)）**：当 `memory:`/`event:` 指纹变化时，核验记录仍存活、未归档、未被 `sidecar_state` 标为 `lan_edited/locked/merged_into`，且最新版本理由属于受控系统事件/经历更新（`事件故事*`、`经历整理*`、`hold(target_id)*`）时保持 `valid`；手工或绕过账本的改写仍失效拦截。
  3. **事件分组核查（[veil/brain/event_memory.py](veil/brain/event_memory.py)、[veil/prompts/defaults/memory.event.group.md](veil/prompts/defaults/memory.event.group.md)）**：不设硬编码时间阈值；补齐 `_STOP` 高频英文虚词（`an/as/at/by/in/is/it/me/my/of/on/to` 等），防止其按字母序挤满 `entities[:80]` 并污染候选评分；分组提示词补充区分“同一未了事件的延续”与“隔天新独立场景”。（另核实 11-29 23:25 后的三次分散建事件发生在当日 `experience_memory` 预算耗尽后回退至未合并路径。）
  4. **`LearnedContext.growth` 满预算路径（[veil/brain/cognitive_consolidation.py](veil/brain/cognitive_consolidation.py)、[veil/brain/learned_context.py](veil/brain/learned_context.py)、[veil/prompts/defaults/memory.consolidation.prompt.md](veil/prompts/defaults/memory.consolidation.prompt.md)）**：巩固应用阶段先执行 `revision` 再执行 `new`，`profile_replace` 同步折叠多余连续空行（清除旧段落替换留下的连续换行占用）。
- **验证**：定向运行受影响测试模块，包含新增 4 条对应回归；未触碰正式 Peter、正式 `data/peter`、正式进程或付费接口。

## 记忆系统闭环修复 · 第一批（2026-12-01）

- **真实断链与本批最小修复**：
  1. **近期经历注入（[veil/brain/experience_memory.py](veil/brain/experience_memory.py)）**：`context()` 单条超长不再整段 `break`，改为按现有 `recent_chars` 预算单条限幅继续遍历后续记忆；仅有 `update` 记录但缺少同批 `entry` 时允许通过 `title_for` 补齐标题。
  2. **清理旧 `output_audit` 遗留门禁（[veil/brain/cognitive_consolidation.py](veil/brain/cognitive_consolidation.py)、[veil/brain/experience_provider.py](veil/brain/experience_provider.py)、[veil/brain/experience_feedback.py](veil/brain/experience_feedback.py)、[veil/autonomy/autonomy.py](veil/autonomy/autonomy.py)）**：移除对已删除 `output_audit.clean == True` 字段的硬依赖，改为以真实记录状态（排除 `deleted/withdrawn/retracted`、程序中断标记与显式负面旧 `output_audit`）准入巩固、验证 `autonomy:` 证据与结算反馈；`_delivery_truth` 同步识别 `autonomy.jsonl` 里的成功 `send_message` 工具调用。
  3. **`uncertain` 经验向量缓存与体检口径对齐（[veil/brain/cognitive_consolidation.py](veil/brain/cognitive_consolidation.py)、[veil/brain/p7_console.py](veil/brain/p7_console.py)）**：`cache_experience_embedding` 与语义池口径一致，同时接受 `confirmed` 与 `uncertain` 候选；`p7_console.health_checks` 的 `P7-2` 不再把正常注入的 `uncertain` 经验判为失效误差（仍拦截复核标记、悬置期、已否决或非有效状态）。
  4. **自主快照二次 `pop`（[veil/autonomy/autonomy.py](veil/autonomy/autonomy.py)）**：`finally` 仅在异常路径尚未取出 `run_snap` 时补取，不再在正常路径二次 `pop` 覆盖为 `None` 而清空 `p7_feedback`。
  5. **`hold(target_id)` 拒绝原因透传（[veil/brain/memory_native.py](veil/brain/memory_native.py)）**：依据 `EventMemory.revise` 的 `last_revise_status` 如实区分漏掉旧事实（附缺失事实片段）、已关闭/空正文/写入失败与 Lan 修改或锁定。
- **验证**：定向运行 14 个受影响测试模块，包含新增 6 条闭环回归；未触碰正式 Peter、正式 `data/peter`、正式进程或付费接口。
- **不在第一批**：P7 证据验证对 `tools.jsonl` 全量扫描与记忆演化哈希误判、事件分组核查与 `LearnedContext.growth` 满预算路径（在第二批处理）。

> 更新：2026-12-01 · 第二阶段《聊天与全场景交互连续性》总工单已整理为仓库根目录 `veil.md`，仅文档提交，六张子工单尚未按本总工单施工或验收；待 Lan 审核文档 PR，不自行合并。

> 更新：2026-12-01 · PR #488 记忆系统遗留 Bug 复查并接入最新 `main 455562d`；待验证与 CI，不自行合并。

## P2-1a｜完整用户表达、多图与历史图片（2026-12-01 · 第二阶段第二张施工单前半）

- **真实故障与路径**（最新 `main 914db8d` 复核仍存在）：① 一次连发的多行文字被拼成 `[Lan message N]` 文本，模型看不到她自己分行说的话；② 同一批里带图片时，图片之后的补充文字会被退回队列、拆成下一轮；③ 一条用户消息只允许一张图片，图片与紧随的文字无法同轮；④ 历史里只重建最新一张图片，刷新后追问“第二张”只能看到占位文字；⑤ 输入框以外（表情包面板、录音、选图/上传）都不算 composing，Peter 会在她挑表情包时先答旧消息。
- **本单改动**（只动这一条主闭环）：`veil/server/web_agent.py` 批次合并保持 `user_events` 原始顺序，取消 `[Lan message N]` 拼接与“遇媒体就退回队列”；新增 composing 状态与 `/api/composing`，与打字一起参与“等她表达完整”的等待（上限仍为原来的 90 秒）。`veil/core/veil_agent.py` 新增 `_user_content()`，把一条表达按原顺序组装成有序 content parts（文字、多张图片、表情包标记），当前轮全部图片进入模型；历史图片从“只重建最新一张”改为“最新一次带图表达的全部图片可重新取得，且只在她紧接着的下一句仍参考它时”——`_visible_history_photos()` 以 `request_id` 找到同一条表达，之后又过了一句用户输入就退回占位文字，避免无关聊天长期携带旧图。`desktop/chat.js`/`chat.html` 支持一次选多张图片、逐张上传并按顺序发送，把表情包面板、录音、选图/上传汇入同一 composing 状态；发完表情包自动收起面板。`desktop/chat.css` 只加待发送图片缩略图的必要样式。
- **参考与最小机制**：[openai-python README](https://github.com/openai/openai-python#readme) 只借“一条 user message 的 content 是有序 parts、多图用多个 image_url part”；[LibreChat message schema](https://github.com/danny-avila/LibreChat/blob/main/packages/data-schemas/src/schema/message.ts) 只借“多部分内容属于消息本体、聊天记录仍以单条消息为权威”；不搬后端架构、存储模型或新消息框架。VEIL 沿用现有 `user_events`、媒体 parts 与聊天日志。
- **为什么不拆更小的补丁**：连发合并、composing、多图 content parts 与历史图片复取必须同时生效，少任何一项都会继续出现“图文拆轮”或“追问看不到图”；它们是同一条用户表达路径的同一处改造。
- **复审修复（2026-12-01 · 第二轮，同一 PR）**：① composing 同步失败不再被记成已发送，保留一次有界重试，避免 Peter 卡在等待；② 语音上传期间继续算 composing，结束后解除；③ 空录音、超 10 MB 等提前返回路径也会清除 composing；④ 图片首次发送固定 request id 与完整载荷，重试原样重发，改过说明文字也不会产生冲突或重复；⑤ 逐张发送前检查是否已被取消，取消的图片不上传不提交，说明文字附在最后一张真正发出的图上；⑥ 打开系统选图窗口即进入 composing，选择或取消后（含窗口重新获得焦点）更新；⑦ 历史图片改为“最新一次带图表达 + 仅下一句”，不再每轮重新注入最近三条。
- **验证**：定向 `tests/test_free_reply.py`、`tests/test_chat.py`、`tests/test_web.py`、`tests/test_desktop_composer_contract.py` 共 **235/235** 通过；桌面 `node --test` 78/79 通过（`backend.test.cjs` 1 例受沙盒本地端口限制，CI `Windows desktop` 已过）。Electron 冒烟由 CI 的 Windows 桌面任务覆盖（覆盖单图忙时重试与语音，多图选择由 `test_desktop_composer_contract` 与 `test_chat` 覆盖）。
- **未验证与风险**：真实模型下的多图理解、表情包面板停留的真实时序，都只在单测与代码层面成立，需要 Lan 在聊天里实际用一次。
- **不在本单**：普通回复退出 `send_message` 与程序拆泡、composing 时暂缓自主发言（P2-1b）；气泡视觉、`send_message done` 协议、工具事实跨轮、P2-2 上下文页。
- **验收入口**：[B-24](docs/ACCEPTANCE.md#b-24-p2-1a-完整用户表达多图与历史图片2026-12-01)。

## 记忆系统遗留 Bug 集中修复（2026-12-01）

- **范围**：按审计/复核给出的位置直接施工，共 16 项。召回：普通检索占满候选后联想候选仍进入判官（按联想条数抬高候选上限，最终选择交给模型）；判官补齐隐藏类型 `i` 与缺失的 `sqlite3` 导入；预算在只放“未展示”指针后继续为后续超长记忆保留指针。经历整理：`ENTRY_CHARS=0` 不再被当成 0 字上限；fact_mismatch 记录补齐 seen/source_key/message_ids 且 deferred 行带上 message_ids；工具 1500 字切片提示名单移除 hold/trace。认知：`_matches_governed_claim` 只认归一化精确匹配，去掉子串与词法相似度判定。事件：模型明确“新事件”时建 open 事件而非 uncertain；故事模型异常补费用结算；Token 与字符不再混算，已有故事计入输入预算。自主活动：finally 不使用共享 `last_tool_summaries` 覆盖本轮快照，异常中断仍保留本轮工具与改动文件。Brain：锁只解锁实际持有的区域；Sidecar 写入同步 `sidecar_state` 的 lan_edited/peter_after_lan/sources_json，unarchived 清空 merged_into，合并事件统一为 `merged_into` + `to` 并向后兼容旧记录；Brain 模式一次实际编辑只留一份旧版本且 edit_reason 透传；更新正文只替换正文、不碰 Frontmatter；hold(target_id) 补 `_editable` 检查；彻底删除补齐 delete_requests 理由、experience_recoveries、孤儿事件 event_ledger 与经历草稿明文（保留墓碑）。
- **验证**：原分支受影响 64 个模块 **1091/1091** 通过；接入 #487 后定向复跑 **439/439** 通过，其中新增一条失败自主活动不误记并发聊天工具的回归。原有新增 11 条回归覆盖候选池、隐藏类型、预算指针、经历恢复字段、语义判定、事件新事件/结算、自主快照、Sidecar 口径、版本去重、Frontmatter、锁与删除清理。
- **未做**：不重跑七天模拟、不做全仓审计、不触碰正式数据/进程、无付费调用。
- **阶段**：分支 `ticket/memory-leftover-bugs`，PR 待 CI 与复审；不自行合并。
- **验收入口**：[B-23](docs/ACCEPTANCE.md#b-23-记忆系统遗留-bug-集中修复工单-485-后)。
> **待你验收的事项与唯一验收状态统一在 [`docs/ACCEPTANCE.md`](docs/ACCEPTANCE.md)。** 本文只写进度，不另存验收状态。

## 第二阶段 · 上下文减负与工具自然使用（2026-12-01 · 第一张施工单）

本轮只做减法、可见性和验证，不新增机制；判官、P7、经验整理、跨场景连续性、连发插话、气泡机制按要求留给后续工单。

### 1. 工具系统：常驻瘦身 + 描述自然化

- **常驻工具 46 → 33**：`ALWAYS_ON` 移出 13 个低频工程工具，按普通聊天/自主活动的实际用量归入新组：`lab`（run_lab_python、preview_lab_page、open_lab_game、move_lab_file、grant_append、directory_tree、list_directory_with_sizes、get_file_info、read_multiple_files）、`self`（set_wake_rhythm、card_action、capability_history）、`desktop_control`（windows_discover_apps）。**故意保留常驻**：`lab_file_digest`（`update_the_quest` 的描述把它列为大文件证据路径，移走会断核验链）、`windows_observe`（真实调用 235 次，聊天与瞄一眼都用）。分组摘要写清内容，`expand_capability` 能列出来；自主活动里 expand 实测 152 次、100% 成功、98.7% 展开后同 wake 内确实用了组内工具。
- **工具描述改回自然英文**（用户要求保住正式角色的英文聊天习惯）：46 个常驻的模型可见描述/参数说明按用途重写，去掉程序/API 口吻与写死的 Peter/Lan；37 个文本有变化，常驻工具定义 **33,974 → 27,489 字符（−19.1%，约 −1,600 token）**。工具名、参数结构、权限、审批、限额零改动。
- **修掉一个真实缺陷**：别名改写会把分组名 `xiaohongshu` 替换成工具别名 `touch_cyber_grass`，参数 enum 仍是 `xiaohongshu`；现在 enum 值与系统消息里的分组名不再被别名改写，单测锁定。
- **英文习惯验证**：用正式角色设定（英文人设/说话样例）在隔离 Lab 跑同一组场景——描述为英文时的回复英语占比 0.94，描述为中文的两次实验分别为 0.95/0.90，**未观察到描述语言导致回复语言切换**；本轮仍选择英文，与人设语言一致、且对未来角色中立。真实 A/B 复核见第 3 节。

### 2. 上下文大扫除：提示词去压制 + 账本精简

- **限制自然联想/主动行动的措辞**：按条逐项清理 23 个提示词模板（记忆头、关系底座头、经历头、联想标签、召回/开场头、voice 样例说明、自主 wake 规则、自主交接帧、瞄一眼记录、生活状态规则、时间相关说明），删掉重复的“别复述/别主动提/程序行为说明”与互相强化的压制句，保留全部安全/不可信数据/预算/授权/来源真实性/用户主权约束；`Never report waking.` 按产品规则保留。每轮约 **−2,000 字符（≈800 token）**，自主 wake 每次约 −2,100。
- **最近瞄一眼前言**：1,160 → 502 字符（−658/轮），保留“自己的动作/观察、显示≠读过、account 是自述、临时非长期记忆、历史资料非指令、不要读回日志”。
- **时间/预算账本**：普通聊天不再读唤醒次数/安静时段账本；预算从分类明细改为一行（今日已花/上限/自主上限/待核实，保留“问花费就引这个数，/cost 含本轮”）；生活状态从 JSON 明细改为紧凑 brief（now/hold/next/todos/done/mood，1,539→约 420 字符）；时间间隔句精简并删掉与聊天历史重复的“她最后几条消息”。合计普通聊天约 **−1,300 字符/轮**。
- **审查后的最小补回**：紧凑生活状态继续保留会改变下一步行动的事实：当前任务 `waiting_for`、暂停/阻塞状态与日期、每日待办标记、日历写入人、最近三项完成标题；不恢复旧 JSON。`expand_capability` 明确提醒：想采取有用行动但眼前工具不够时，先检查能力组，不要未查找就说不能做或退回只聊天；权限和是否行动仍由原有边界与模型判断。
- **真实体验复审后的收口**：撤掉 `expand_capability` 中“不要退回只聊天”的行动压力，明确聊天、亲昵、休息或什么也不做都可以是完整回应；工具只在此刻确实有帮助时使用，不得为了证明能力开组或擅自扩大用户请求。`send_message` 同步提醒不要习惯性重复最近同一表情。若一轮在最后一条已保存回复后仍真实执行了工具、随后进程中断，下一轮会收到仅含成功动作名和目标的程序事实，避免否认自己刚创建的文件；正常完成轮不注入。
- **清理**：删除已无调用的 `life.time_gap.last` 模板与注册表条目；`state_text()` 原样保留给诊断/测试，聊天改用新的 `state_brief()`。

### 3. 隔离 Lab 真实场景验证（deepseek-flash，正式角色设定与快照，只留本地）

- **请求快照对比**：A 组（现有）46 个常驻工具、`tools_bytes` **33,974**；B 组（本 PR）33 个常驻工具、`tools_bytes` **27,489（−19.1%，约 −1,600 token）**；B 的 `expand_capability` 描述包含 lab/self/desktop_control/memory_admin，A 无新组。两组 `verify` 均通过。
- **A/B 英文聊天习惯（各 10 轮同一场景，正式角色设定）**：A 英语占比均值 **0.997**、10/10 条 EN；B **0.999**、10/10 条 EN。**改回自然英文后未出现语言漂移**，原有英文聊天习惯保持。B 的工具调用更少（生命日历/记忆搜索/发消息为主，无被 Lab 拦截的失败调用），A 有 8 次被 Lab 拦截的外部工具调用并在回复里如实说明不可用；两组都没有编造工具结果。该结果只能证明 B 少撞被 Lab 拦截的工具，**不能单独证明更会行动**；验收改看“发现能力→真实调用→理解结果→自然回复”的闭环。延迟均值 A 16.6s / B 12.2s，费用 A ¥0.230 / B ¥0.216（同模型 deepseek-flash，样本小，延迟只记录不作结论）。
- **实际展开并调用工具（C 组，恢复真实 `tool_schemas`）**：在“把你记得的东西列个目录”这一自然请求下，模型**自发**调用 `expand_capability({groups:[memory_admin]})` → 展开 `trace/memory_history/memory_catalog/memory_timeline` → 真实调用 `memory_catalog` 两次（`allowed=True`），返回真实统计（231 条记忆 / 67 个事件 / 16 条归档 / 最新 2026-11-29），回复引用了真实日期与 ID（脱敏）。**这一条通过：分组工具能被自然发现、展开并真实执行、结果被正确理解。**
- **C 组的边界与负结果**：① “你最近能力有什么变化”未触发 `expand_capability(self)`，模型直接用上下文里的能力记录作答——记为负结果，说明 `self` 组在自然对话里不一定被想起；② 第一条探针出现异常：模型未展开、连续 6 次 `breath_search` 后自行转去做“手机版 PWA”、连发 10 条消息、回复转中文（15 个模型步、54s）——Lab 里没有文件/桌面/MCP 工具实体，工具环境不完整，此异常归为实验环境边界，不代表正式运行；③ Lab 无文件与桌面工具实体，`lab`/`desktop_control` 只能验证“发现+展开文本正确”，不能验证真实文件副作用。
- **工具副本两轮 + 定向收尾复测**：第一轮暴露为证明能力而行动、重复表情和中断后否认动作；第二轮仍扩大请求、挑大事不收尾、交付只报路径。定向收尾后，B 在最终 run 恢复英文且只建日历，D 产出真文件并明确收尾；A 仍连续重复同一表情且复述“no projects”边界，C 虽补了理由但仍主要是路径交付，因此只记 **B/D 通过、A/C 部分通过，真人感未最终验收**。定向 run 曾追加的语言、禁句、旧任务、行动尺度和交付话术均已从 `system.facts` 撤回，不用程序针对样例规定 Peter 该说什么。程序只把 Lan 自己编写的用户设定作为有效的长期偏好/边界放入请求，并保留当轮消息的覆盖权。“输出上限+空文本”仍走既有空回复重试/报错路径。三个 run token 计费合计 ¥0.48936。
- **自主活动**：mock 构造的 `kind=autonomy` 请求已确认 33 工具与 `expand_capability` 描述（含 lab/self/desktop_control）；真实 autonomy wake 本次未跑（预算与时间留给正式验收），列入后续观察。
- 费用：本轮 A+B+C 真实调用合计 **¥0.666**；今日 Lab 累计约 **¥2.13**（用户预算 ≤¥3，未超）；实验与请求快照只留本地，未提交。

### 4. 验证与边界

- 全仓回归 **2,519** 用例：与干净 `main 8b75684` 相同的 **4 项环境依赖失败**（真实 OpenCode / 维护后端 / 备份路径），**0 新增回归**；另修了 3 个由本轮文案变化引起的测试断言（诊断分组中文标签、召回头旧句、voice 样例旧句）。
- 未动：判官、P7 经验注入、经验整理管线、跨场景连续性、连发合并/插话、气泡切分与延迟、工具结果跨轮留痕、记忆/预算/权限/审批/幂等/备份边界、正式数据与正式进程。
- 正式目录有 `chat.send_message` 的用户覆盖，会盖住代码默认值；该工具的说明要等 Lan 在设置里同步/重置后才会变，其余工具不受影响。
## 记忆审计 TD 修复（2026-12-01 · P8 减法外科手术）

- **TD-03/04 送达重试队列**：`_queue_delivery_retry` 原先先截 100 条再保存，`_save_retries` 的溢出记录永远为空，且保留方向与注释相反。改为传完整队列、由 `_save_retries` 保留最新 100 条并记录最旧溢出；重试队列保存与送达记账失败改为 logger 记录（不含记忆正文）。
- **TD-07 聊天证据缓存**：`LearnedContext.invalidate_evidence_cache()` 原先全仓 0 调用；`delete_messages` / `edit_message` / `recall_message` 修改成功后补调用（对象存在且实现该接口时），不再让 learned-context 证据缓存继续返回已删除/已编辑消息。TD-08（重启后重建耗时）登记为性能观察项，不改代码。
- **TD-09 账本增长**：送达事件裁剪已存在（`_prune`，保留最近 N 条）；删除记忆时同一事务已同步清理 `memory_activation` / `memory_delivery_events` / `memory_delivery_receipts` / `memory_importance_proposals`。确认无增长隐患，登记为长期维护观察项，不改代码。
- **TD-10 自动重要度重评残留**：按 #481 减法，`reeval_enabled` / `reeval_auto_apply` 默认关闭；移除送达后的后台自动提案/自动应用触发点与启动时的 pending 重评触发；送达记账、活跃度排序与手工重要度保留；桌面记忆页仍在用的手工「重新评估」入口保留可用（只停后台自动路径）。
- **TD-11 跨模块数据生命周期**：备份恢复已携带 `tombstones` 并按 tombstone 排除导入；经验候选/认知巩固/权威查询读取时排除 `delete_requests(pending)`；删除记忆的派生表由 `hard_delete` 同一事务清理。现有测试含“恢复不复活已否决/已删除”用例，确认无缺陷，引用证据结案，不新增流程。
- **验证**：只跑受影响模块；不重跑七天模拟；本 PR 不含任何真实记忆/人设/聊天/密钥。

## P8 隔离真实 API 生活模拟与定向修复（2026-12-01）

- **真实 API 七天模拟（隔离 Lab，deepseek）**：在现有 Lab 快照 r10 上压缩模拟 7 个生活日（每天一个新进程=重启），真实调用 126 次模型、记录费用 <¥1。闭环成立：经历整理 / 召回判官 / 记忆权重 / 自主活动 / 认知巩固均真实参与；记忆形成与更新、跨天与重启召回、用户编辑/锁定/撤销/删除与重启持久化均验证通过。未发现 P8 减法引入的记忆功能回退。完整报告、对话、逐日证据、run 与 r10 快照只保留在本地，作为下一阶段改造后的对比基线；未上传任何含真实记忆、人设、聊天或密钥的内容。
- **修复 1（费用结算，客观缺陷）**：经历整理的 event story / event grouping 调用后把 `CacheUsage`/`None` 强转 `int()` 抛 TypeError，预留费用未结算（本次 3 笔未入账，账本低估真实花费）。改为按 `experience_memory.py` 既有正确方式原样把 cached usage 交给 `Budget.settle`，invalid usage 走 `settle_estimate`；不改 Budget 架构。
- **修复 2（认知巩固输出被聊天额度截断）**：`MAX_OUTPUT_TOKENS=1400` 与普通聊天 `max_output_tokens=1024` 取 min，实际只给 1024；本次 completion 恰好 1024、finish_reason≠stop 被记为 `invalid_response`。认知巩固改为使用模块独立上限 **2048**，预留与结算共用同一 `request_cfg` 口径，普通聊天额度不变；失败诊断补充 `stop_reason` 便于区分截断与格式错误。
- **修复 3（召回判官超时，按 H-8 日志处理）**：本地诊断 673 条判官记录中失败 116 条，其中 `timeout/model` 90 条（4.0s 请求超时；成功调用 p99 已到 4.3s），`embedding_error/APITimeoutError` 14 条。默认超时由 4.0s 提到 **6.0s**（P6-1/P6-4 审计已提出 4.0 vs 6.0 对照实验），不加重试或降级机制；Embedding 超时属供应商瞬时，保留现有失败回退并列为观察项。
- **验证**：仅跑受影响模块与定向 live 验证，不重跑完整七天模拟；不新增报告或工单文档。
- **阶段**：本 PR 复审、合并及必要体验验收通过后结束 P8 记忆系统建设阶段，后续问题按正常使用中的 Bug 单独处理。

## CI 运行效率优化（2026-11-30）

- `Tests` 去掉 push 触发，PR 日常完整回归保留 Windows 3.12 与 Ubuntu 3.11；每日定时和手动运行四环境矩阵。Markdown-only PR 由既有必需的 Windows 3.12 检查执行 `git diff --check`，其余完整回归跳过并成功返回；真实浏览器回归仍在 Windows 3.12。
- 测试、桌面和依赖安全工作流按 PR 并发组自动取消同一 PR 的旧运行。桌面只保留 PR 触发；依赖安全与现有扫描仍按 PR 运行。
- Python pip 与 Playwright Chromium 启用缓存。分支保护现有六个必需状态名均保留，无需 Lan 调整。
- 修改前：同一提交 `630630b` 同时跑两次完整 `Tests`，墙钟 **16:13** 与 **14:54**，runner 作业合计 **71:29**。来源：[run 46416090189](https://github.com/yecays-ai/veil-agent/actions/runs/46416090189)、[run 46416099020](https://github.com/yecays-ai/veil-agent/actions/runs/46416099020)。
- 修改后首轮：[Tests run 46433872163](https://github.com/yecays-ai/veil-agent/actions/runs/46433872163) 仅由 `pull_request` 触发，墙钟 **16:39**；runner 作业合计 **20:23**，较修改前两次合计减少 **51:06（约 71%）**。Windows 3.12 用时 16:20，Ubuntu 3.11 用时 3:48；全仓 2514 个用例（2483 通过、31 跳过），浏览器、桌面与两个安全检查全绿。
- 修改后第二轮：[Tests run 46437787913](https://github.com/yecays-ai/veil-agent/actions/runs/46437787913) 墙钟 **14:33**、runner 作业 **18:21**；Windows 3.12 用时 14:14，全仓测试 12:54，Ubuntu 3.11 用时 3:47。pip 与 Chromium 均命中缓存；比首轮墙钟快 **2:06**。全仓 2514 个用例（2483 通过、31 跳过），必需矩阵状态及安全扫描全绿。
- 第二轮由 STATUS/HANDOFF 文档提交触发。虽然该提交本身只改 Markdown，但整条 PR 仍含 workflow 文件，因此按混合变更重新跑了完整回归。纯 Markdown-only PR 路径已实现为 Windows 3.12 必需检查中的 `git diff --check`；本 PR 未单独验证纯文档 PR 的运行时长。
- 修正：纯文档检查获取完整 Git 历史；变更分类失败时仍执行日常回归，避免必需检查因分类故障被跳过。纯文档 PR 快速路径尚待实际验证。
- 后续：最新 CI 通过后等待 Lan 确认合并，不为记录耗时再次推送。随后按 B-21 开展 P8 隔离真实 API 生活模拟，先确认方式与预算并获授权。

## 一句话现状

P8 单工单收尾已完成代码、回归和隔离 Lab mock 验证：修复三项客观缺陷，删除会替模型决定语义、经验资格、联想时机和行为选择的生产门，保留来源真实性、用户否决/锁定/删除、预算、权限、幂等与恢复。PR #481 已合并至 main `d3516eb`，未确认部署或用户验收。

## 本单（工单 479 · P8 记忆与认知治理减法）

- 经验：`uncertain` 与 `confirmed` 均可带标签供模型参考；移除试用毕业、自动晋升/降级、领域/短应和/例外/HEAD/冷却语义门。
- 认知：关系条目只做引用存在、Lan 来源、否决与锁定核验；删除词法支持性判决和关系语义 worker。
- 联想：统一由召回判官看原文、近期上下文与候选后选或不选；删除三套程序分类器和多组开关。
- 遗留：删除短期便签产品路径，保留抽出的通用后台 tick 供经验整理与向量维护；旧数据不自动删除。
- 客观修复：桌面记忆 POST 白名单、召回诊断最终送达、Brain 权威表摘要已覆盖。
- 回归：Python 受影响组合 **883/883**，桌面 **79/79**；Lab `peter-20261127T170245/r9` 的 run `p8-memory-closure-final-20261130T194006` `verify` 通过并完成 mock chat，正式目录无变化。
- 验收入口：[B-21](docs/ACCEPTANCE.md#b-21-p8-记忆与认知治理减法工单-479)。

## 本单（工单 478 · A-05 恢复与巡检口径）做了什么

- 撤销 A-05 “16 条均 `out_len=0`”的错误结案：16 条中 7 条有 505–3050 字 `draft`，原统计只看了 `output`。
- 保留旧失败草稿：`ExperienceMemory` 首次运行把失败日志中仍有 `draft` 的旧记录幂等导入既有 `experience-memory.jsonl`，标为 `needs-source`，不依赖 20 行环形日志。
- 逐字门改为事实感知：数字、PR 编号、文件名/路径、URL、短引用不参与整句复制判定；英文按连续 7 词、中文按 24 字窗口判断；保留“不抄整句”的质量目标。
- 非截断格式错误：复用 `_request` 做一次有界格式修复（提示词入注册表），失败后照常进入错误/退避，不无限重试。
- 恢复闭环：质量/事实失败写 `manual-review`/`update-pending-review` + `recovery-state`；被质量门拒绝的草稿保持待人工，不再原样后台落库；事实修复可自动消费。条目按 `source_key` + 原始稳定 `entry_index` 幂等，更新审核行与状态统一 `update_key`；不再用整批消息重叠或短词命中判定独立条目已覆盖。
- H-8/H-9：明确“日志保留窗口/上限”，分开请求/格式/质量/事实失败；读取 `degraded`；旧 schema 标“原因不可考”；H-8 不再把质量待处理重复计为运行故障，H-9 读 `status()['last']` 与恢复积压；报告运行代码版本与进程启动时间。
- 判官 timeout：未调整；仅用现有诊断记录归类，待单独实验。
- 验证：审查修复后工单 8 个模块 **175/175** 通过，另一次受影响模块组合 116/116、跨备份/Brain/P7 42/42 通过；原 VEIL Lab run `a05-chain2-20261129-20261129T213526`（快照 r5、mock、正式数据 0 改动）属于修复前证据，未冒充审查后链路验收。

## 近期工单真实状态

工单编号与 PR 编号不是一回事，下表按实际 PR 号记录。

| 工单 | PR | 合并提交 | 合并时间（UTC） | 部署 | 验收入口（以 ACCEPTANCE 为准） |
| --- | --- | --- | --- | --- | --- |
| 479 · P8 记忆与认知治理减法收尾 | #481 | `d3516eb` | 2026-11-30 12:32 UTC | 开发与 Lab 验证完成，已合并；未确认部署 | [B-21](docs/ACCEPTANCE.md#b-21-p8-记忆与认知治理减法工单-479) |
| 478 · A-05 经历整理恢复与 H-8/H-9 巡检口径 | #479 | `40fa924` | 2026-11-29 14:54 UTC | 已合并；未确认部署、未写正式数据、未重启 | [B-20](docs/ACCEPTANCE.md#b-20-a-05-经历整理恢复与-h-8h-9-巡检口径工单-478) |
| 477 · P7-S5 10 场景自动验收与上线门禁 | #478（Issue #477） | `9194ed2` | 2026-11-29（UTC） | 未部署、P7 默认关闭 | [B-19](docs/ACCEPTANCE.md#b-19-p7-s5-十场景自动验收s3-生产链路闭环与上线门禁工单-477) |
| 475 · P7-S4 Brain 管理界面、H-8 自动体检与细粒度诊断 | #476（Issue #475） | `e1eb35b` | 2026-11-29 00:25 UTC | 未部署，P7 默认关闭 | [B-18](docs/ACCEPTANCE.md#b-18-p7-s4-brain-管理界面h-8-自动体检与细粒度诊断工单-475) |
| 473 · P7-S3 四级证据晋升、自主判断与反馈演化闭环 | #474（Issue #473） | `6372256` | 2026-11-28 19:11 UTC | 未部署，默认关闭 | [B-17](docs/ACCEPTANCE.md#b-17-p7-s3-四级证据晋升自主判断与反馈演化闭环工单-473) |
| 471 · P7-S2 情境识别、语义匹配与经验注入 | #472 | `64fa112` | 2026-11-28 15:40 UTC | 未部署，默认关闭 | [B-16](docs/ACCEPTANCE.md#b-16-p7-s2-情境识别语义匹配与经验注入工单-471) |
| 469 · P7-S1 生产经验 Provider、证据新鲜度与协同恢复 | #470 | `73d93e7` | 2026-11-28 09:23 UTC | 未部署，默认关闭 | [B-15](docs/ACCEPTANCE.md#b-15-p7-s1-生产经验-provider证据新鲜度与协同恢复工单-469--pr-470) |
| 467 · P7-0 情境触发式经验注入与自主判断力完整施工规划 | #468 | `c7f23ed` | 2026-11-28 07:29 UTC | 文档类 | [P7-0 规划报告](docs/reports/p7-0-experience-injection-construction-plan-20261128.md) |
| 468 · P2–P6 正式环境验收缺陷修复与数据维护 | #469 | `a7615ab` | 2026-11-28 06:50 UTC | 正式库维护已完成；代码尚未部署 | [§0 看板](docs/ACCEPTANCE.md#0-一眼看板) |
| 466 · P2–P6 阶段交付总结与 P7 前置验收 | #467 | `d7fe9ec` | 2026-11-28 UTC | 已部署 | [§0.2 验收闭环](docs/ACCEPTANCE.md#02-p2p6-基础体验验收2026-11-28-已完成首轮体验与缺陷闭环) |
| 465 · P6-S7 上下文纯化、缓存优化与跨阶段接口收口 | #466 | `a5db802` | 2026-11-28 04:01 UTC | 已部署 `d7fe9ec` | 已销账（开发侧实测通过） |
| 464 · P6-S6-3 后台认知巩固与经验提炼 | #465 | `c8bc8bb` | 2026-11-28 00:58 UTC | 已部署 `d7fe9ec` | 已销账（默认关闭，长期归 P8） |
| 462 · P6-S6-1 记忆动态评价、强化与保护性衰减 | #464 | `90846bd` | 2026-11-27 23:15 UTC | 已部署 `d7fe9ec` | 已销账（首轮体验通过，长期归 P8） |
| 463 · P6-S6-2 自主闲暇自然联想 | #463 | `81dba35` | 2026-11-27 17:05 UTC | 已部署 `d7fe9ec` | 已销账（默认关闭，长期归 P8） |
| 461 · P5 健康巡检补齐 + S6 开工门禁 | #462 | `ead71b6` | 2026-11-27 15:38 UTC | 已部署 `d7fe9ec` | 已销账（A-02 已清理，C-02 由 #469 修复） |
| 460 · P6-S5 检索、判官与情境相关自然联想升级 | #461 | `504c0a7` | 2026-11-27 12:59 UTC | 已部署 `d7fe9ec` | 已销账（`trap` 门控归 P8） |
| 459 · P6-S3 关系底座解耦、证据链晋升与认知治理 | #460 | `f979ca2` | 2026-11-27 11:33 UTC | 已部署 `d7fe9ec` | 已销账（B-05/06/07 由 #469 修复） |
| P4/P5 记忆中心返工与复审修复 | #459 | `2b03006` | 2026-11-27 06:33 UTC | 已部署 `d7fe9ec` | 已销账（B-01/C-01 由 #469 修复） |
| 458 · 仓库目录结构重整（`veil/` 源码包与离线回滚） | #458 | `2a264a7` | 2026-11-27 05:43 UTC | 已部署 `d7fe9ec` | 已销账 |
| 457 · 文档、状态与待验收清单归集 | #457 | `d78a8b7` | 2026-11-27 00:30 UTC | 文档类 | — |
| 451 · P4/P5 管理中心、全局工作区、日常聊天 | #456 | `95dc26a` | 2026-11-26 22:35 UTC | 已部署 | [§1 A-1 ~ A-8](docs/ACCEPTANCE.md#1-桌面与全局工作区工单-451--pr-456) |
| 454 · P6-S4 消融实验与决策 | #455 | `a1f2255` | 2026-11-26 14:18 UTC | 已部署 | [§4 C-1 ~ C-2](docs/ACCEPTANCE.md#4-p6-s4-消融实验的结论工单-454--pr-455) |
| 456 · P6-S2 批次公平性补丁 | #454 | `588701c` | 2026-11-26 10:18 UTC | 已部署 | [§3 B-2](docs/ACCEPTANCE.md#b-2-统一写入事务与防丢稿工单-450--pr-450加固-工单-453--pr-451公平性-工单-456--pr-454) |
| 455 · P6-S1 换模型待索引与诊断 | #453 | `b3d14c2` | 2026-11-26 09:43 UTC | 已部署 | [§3 B-1 / B-4](docs/ACCEPTANCE.md#b-1-检索卡片与元数据确定性工单-452--pr-452加固-工单-455--pr-453) |
| 452 · P6-S1 检索确定性 | #452 | `fd59f7a` | 2026-11-26 07:43 UTC | 已部署 | [§3 B-1](docs/ACCEPTANCE.md#b-1-检索卡片与元数据确定性工单-452--pr-452加固-工单-455--pr-453) |
| 453 · P6-S2 锁状态与恢复时间戳 | #451 | `beb5fa3` | 2026-11-26 09:12 UTC | 已部署 | [§3 B-2](docs/ACCEPTANCE.md#b-2-统一写入事务与防丢稿工单-450--pr-450加固-工单-453--pr-451公平性-工单-456--pr-454) |
| 450 · P6-S2 写入事务、证据链、协同恢复 | #450 | `774b4bd` | 2026-11-26 04:38 UTC | 已部署 | [§3 B-2 / B-3](docs/ACCEPTANCE.md#b-2-统一写入事务与防丢稿工单-450--pr-450加固-工单-453--pr-451公平性-工单-456--pr-454) |
| 449 · P6-S0 基线同步 | #449 | `56abe3f` | 2026-11-25 21:16 UTC | 已部署 | 文档类，随 #456 一并覆盖 |
| 448 · 只读模型配置总览 | #448 | `2408bb6` | 2026-11-25 17:55 UTC | 已部署 | [§2 A-9](docs/ACCEPTANCE.md#a-9-模型配置总览工单-448--pr-448) |
| 446 · 全局配置审计 | #446 | `0a688ad` | 2026-11-25 15:19 UTC | 已部署 | [§2 A-10](docs/ACCEPTANCE.md#a-10-全量配置清单工单-446--pr-446) |
| P3-4 · 维护清理与卸载 | #445 / #447 | `6efd35c` / `160b0ec` | 2026-11-25 UTC | 已部署 | [§8 G-3](docs/ACCEPTANCE.md#g-3-p3-4-清理后复验) |

更早的 P3-0 ~ P3-3（#441–#444）、P2 系列（#434–#440）都已合并部署，验收状态见 `docs/ACCEPTANCE.md` §10 与 §13。

## 当前开发阶段

- 产品阶段：A 陪伴核心；P8 将语义理解、经验形成、联想和行为选择交回模型，后续以 Lan 真实体验验收。
- 工程阶段：P8 工单 479 代码、受影响回归和隔离 Lab 验证已完成；PR #481 等待复审，不自动合并。
- 正式底座：`main = e1eb35b`，正式运行目录仍为 `d7fe9ec`；本单未启停正式 Peter、未写正式记忆、未部署。

## 本单（工单 477 · P7-S5）做了什么

- **产品边界**：程序只提供完整、可用、安全的能力，不保证 Peter 每次做出预设行为。U-04 只验收自主唤醒/经验送达/审计可用；U-09 只验收送达/暴露/反馈入账/验证统计/真实巩固运行/容量信息；是否采纳、是否整理成长由 Peter 决定，不是程序故障。
- **必要工程修复**：反馈初始选择/预算裁剪后实际发送子集/持久化标记统一两端公平切片；预算拒绝写入时反馈保留重试资格，容量释放后可再次投递；巩固 payload 提供完整 facts/growth 与 `section_capacity`，可精确 revision，分区预算仍程序强制执行（不扩容、不新增平行成长库）；U-05 例外匹配增加否定极性守卫与短自然改写，覆盖否定/语义反转/中英混合反例。
- **验收口径**：U-04/U-09 的模型行为检查已从硬门禁移除，能力检查保留；U-04 场景不再把预期排序写进提示、不再种入待办 fixture 或限制工具步数；U-09 仅保留严格 JSON 输出 token 下限。没有用旧 evidence 改判通过，也没有再次付费复跑。
- **回归**：P6/P7 相关 **390/390 通过（1 skipped 为跨语言例外匹配已知限制）**；`test_p6_s6_3_cognitive_consolidation` 21/21、`test_p7_s2_experience_matching` 30/30（1 skipped）、`test_p7_acceptance_gate` 36/36。本地全量 discover 有 23 项失败/错误，均在本机环境依赖的 maintenance/backup/opencode 模块，P6/P7 无失败；以远程 CI 为准。
- **费用**：无新增付费调用；累计 `spent=¥5.55402392`、`reserved=¥0`。
- **状态**：PR #478 等待合并审查；不合并、不部署、不施工 P8。

## 上一单（工单 475 · P7-S4）做了什么

- **P7 开关组与实时生效态**：新增 `veil/brain/p7_console.py` 与 `/api/brain/experience-injection`（GET/POST），Brain 记忆监控页展示总开关、自主活动、工具补检、客观/承诺晋升、灰区复核；实时显示「已关闭 / 已开启 · 尚无已确认经验 / 已开启 · N 条可触发」与关闭原因；配置 revision + 并发编辑 409，默认关闭与预算边界不变。
- **经验卡片完整溯源**：关系与成长页新增分类/状态/证据等级/原始证据/原因/适用条件/例外/注入与正负统计/实践资格与状态/修订历史与 diff/锁定/确认/否决/标为过时/恢复；新增 `lock`/`unlock` 主权动作。
- **反馈查看、逐条撤销、永久删除与同步失败恢复**：`ExperienceFeedbackLedger` 新增 append-only `feedback_removed`/`feedback_restored` 墓碑与 `read_active_rows()`；删除后统计重算，失去客观依据的 `objective_corroboration` 项自动降级；备份恢复不会复活删除记录。
- **真实召回/注入诊断**：新增 `/api/brain/p7-recall` 与召回页 P7 面板，展示候选召回、匹配分、过滤原因、预算、实际注入内容、实践、送达/反馈链路；不使用静态占位。
- **H-8 九项自动体检**：H-8 附挂 `p7_checks`，覆盖否决复活、失效证据注入、跨角色、账本重复/断链/写失败、pending 超时、连续负面/待复核、费用越界、异常误触率、备份 generation；健康页显示原因、证据与处理入口。
- **路由与配置/费用**：`desktop/main.cjs` 补齐 GET/POST 白名单；P7 配置沿用既有 `/api/config/overview` 总览；P7 灰区费用按 `p7_experience_gate` 分类纳入现有预算。
- **S5 登记**：S3 直写账本模拟闭环的生产链路验收缺口已登记 Issue #477 / [`docs/tickets/477-p7-s5-scenario-acceptance.md`](docs/tickets/477-p7-s5-scenario-acceptance.md)，S4 合并前不施工。
- **验证**：Python 13 模块 **310/310**；桌面 **79/79**；VEIL Lab run `p7-s4-console-20261129T033623` `run verify` 通过（44/44、正式目录 0 改动）且真实 `Chat._send` 探针完成注入→送达→诊断→删除/恢复；报告见 [`docs/reports/p7-s4-console-acceptance-20261129.md`](docs/reports/p7-s4-console-acceptance-20261129.md)。

## 本单（工单 473 · P7-S3）做了什么

- **L1–L4 四级证据核验与分域晋升**：在 `EvidenceValidator` 扩展 `ongoing:` 证据新鲜度与程序化 `inspect_ref_tier()`，由程序核验来源真实性与角色发言人（不采信模型自报等级）；L3/L4 自评循环自证率严格为 0%；`relationship_consensus` 仅允许 L1 + S3 `supported`、`commitment_accountability` 独立受 `auto_promote_commitment` 授权、`work_method`/`autonomous_practice` 需 ≥2 次独立 L2 运行 + 0 失败反例 + S3 `supported` 且独立受 `auto_promote_objective` 授权；P7 默认关闭时不额外调用 S3 核验。
- **待验证改进硬拦截与低风险单次实践队列**：`unverified_improvement` 在确认端点（409）、候选查询、确认边界、Provider 和 Chat 渲染多层拦截；仅低风险且无额外权限/付费/外部副作用的方案可获一次独立 `trial_id` 实践机会（不反复弹出、不自动确认），获得 1 次 L1 或 2 次独立 L2 正向结果后由巩固器生成新 `success` 版本并淘汰旧项。
- **自主判断工具 `experience_reflect`**：新增于 `memory_admin` 工具组（不进 `ALWAYS_ON`，≤1500B），在 P7 开启时由 `memory.experience.hints.md` 与 `expand_capability` 引导按需发现；只写反馈记录、悬置冷却（`suspension_until`）或 `uncertain` 修订草案，绝不改写已确认正文、绕过 Lan 否决或放宽工具权限；不虚构 `adopted`/`adjusted` 统计。
- **原子幂等反馈账本与闭环接线**：新增 `veil/brain/experience_feedback.py`（`ExperienceFeedbackLedger`，跨进程写锁 + `(request_id, exp_id, event_type, result_id)` 幂等键 + 脱敏 + `brain_backup.py` `idem_key` 去重合并）；发送前原子落盘 `pending_delivery`，`_finalize_recall_delivery()` 按真实送达落盘 `delivery_sent`/`delivery_cancelled` 与多条客观工具结果，`ongoing_update` 与 `AutonomyController` 自动关联承诺与自主结果；崩溃后按 `chat.jsonl`/`autonomy.jsonl`/`tools.jsonl` 事实自动协调；连续 2 次客观负结果自动降级 `objective_corroboration` 项，巩固器消费未结算反馈并形成可追溯 `supersedes` 修订链且在下轮实际生效。
- **PR #474 审查修复**：46 条行内意见归并为 12 类（试用副作用与工具归属、试用预留/毕业、反思越权与原子性、证据归因、L1/终态校验、锁顺序与并发计数、崩溃恢复、送达真值、反馈批次时序、S3 判决复用、备份、长期增长与可观测性）。核心改动包括：试用必须声明真实只读 `trial_tool`，工具/试用结果只在执行器显式关联时入账；试用占位原子化且取消可重试；反思仅接受本轮注入经验，账本失败回滚状态；计数按账本事件重算；崩溃恢复补写工具/试用/自主结果；账本幂等键改尾扫描，状态映射封顶。
- **隔离验收**：定向 12 模块 **301/301** 通过；VEIL Lab 首次失败 run 保留，最终 run `veil-lab/runs/p7-s3-pr474-review-rel2-20261129T011406/reports/latest.md` 通过（快照 r5、mock、¥0、44/44 工具、正式目录 0 改动）。为不修改正式快照/配置也不放宽断言，最终 run 在隔离副本内使用 1 条明确标注的合成关系底色夹具，仅核验模块加载。详见 [`docs/reports/p7-s3-pr474-review-fixes-20261129.md`](docs/reports/p7-s3-pr474-review-fixes-20261129.md)。

## 上一单（工单 471 · PR #472 · P7-S2）已合并

- **混合匹配**：复用同轮查询向量，按语义 0.55 + 情境 0.25 + 词法 0.20 做本地评分；支持零词项中文改写、跨语言与隐含场景，严格阈值、例外关门、短应和和无关场景 0 注入。
- **费用与缓存**：P7 关闭时 0 候选查询/0 候选向量；显式开启时按文本指纹、模型和维度一次性预热 confirmed 候选，聊天轮次不新增 Embed；可选灰区复核默认关闭，独立 `p7_experience_gate` 日预算。
- **完整性与协调**：关闭 `P7-MATCH-02`，语义评分前不再截 200 条；实现冲突主权裁决、HEAD/普通召回去重、同会话冷却、工具错误/扩组/no-progress 补检及自主工作/闲暇分域。
- **验证**：同秒回归先红后绿，首次 CI 失败归因未注册的内联灰区提示词；现已迁入提示词注册表。审查修复后集中定向 229/229（含 prompt registry 32 项）；报告见 `docs/reports/p7-s2-experience-matching-acceptance-20261128.md`。全仓回归交给 GitHub CI，未在本地运行。

## 上一单（工单 469 · P7-S1）

- **生产接线与隔离**：复用现有 `CognitiveConsolidator`、S7 `AUXILIARY` 槽位和角色目录安装 ExperienceHintProvider；对象边界与文件路径双重角色隔离，默认关闭时不查候选、不占 Token。
- **证据与治理**：统一校验 `memory/event/chat/autonomy/tool/long_task` 六类证据，整轮共享 150ms；不可用、超时或证据改变即保守不注入；渲染前再次读取永久否决账本。
- **后续接口**：新增向后兼容的 SituationEnvelope 与 `p7.experience.v1` 可选字段，不改变旧调用；S2 可直接复用入口模式、查询向量、S5 信号和自主唤醒上下文。
- **配置与恢复**：P7 配置按角色持久化、revision 冲突返回 409、默认关闭；巩固状态、P7 配置/反馈随同一 bundle generation 备份，旧备份恢复时单调保留后来否决并复核证据。
- **审查修复（PR #470，18 条）**：
  - **否决与并发一致性**：认知状态读取、修改、保存统一在 `mutex + brain-write.lock` 内完成；`_save_state()` 在锁内与磁盘状态合并治理字段，旧快照不能覆盖较新的永久否决或显式恢复；Provider 评分后在否决提交同一同步边界内复核，Chat 渲染前再确认一次；Profile 否决账本读不到时生产查询 fail-closed 返回空。
  - **证据有效性**：经验形成时记录逐引用内容指纹，原 ID 正文实质修改即 `invalid`；`delete_requests` 纳入 DB 缓存指纹；缺少有效关联记忆/来源的事件、带 `withdrawn/retracted/deleted` 的自主活动、已删除工具/任务记录一律无效；`partial_stale` 仅在仍有有效核心证据时注入，无法证明时暂停；临时 `unavailable` 只暂停、不永久降级；长任务读取限制 512KB 并共享 150ms 预算；验证缓存按 DB 指纹淘汰并封顶 512 条。
  - **备份恢复与配置一致性**：旧备份不撤销晚于备份时间的显式恢复决定；恢复 `experience-injection.json` 时 `_revision` 取实时与备份最大值 +1；恢复期临时证据不可用不把 confirmed 降为 uncertain。
  - **经验内容安全**：经验正文按不可信数据放入独立 `<<<EXPERIENCE_DATA>>>` 区块，提示词明确工具权限、审批、预算与参数校验由程序独立执行，不随经验内容改变。
  - **审查收口**：HANDOFF 部署状态统一指向本文件；候选池硬截断登记为 P7-S2 `P7-MATCH-02`；两条 SQL 扫描告警核实为误报（SQL 文本为固定常量片段、值全部 `?` 绑定；本次已改为纯字面量参数化查询，不引入 ORM、不重构数据库层）。
- **验收**：P7-S1 20/20、完整 Chat 117/117、跨 P6-S6-3/配置/备份/P6-S2 定向 117/118（唯一失败为主线既有冷备份测试的既知环境问题，与本单改动无关）；报告见 `docs/reports/p7-s1-experience-provider-acceptance-20261128.md`。

## 上一单（工单 465 · P6-S7 上下文纯化、缓存优化与跨阶段接口收口）

- **AB-C1**：`system.facts` 不再包含会随工具展开变化的能力描述；复用现有能力快照作为 `capability_state` 运行态块，每个工具步骤按实际 schema 更新，并按权限分组列出实际工具名。VEIL Lab 同结构对比稳定前缀 19,850 → 15,256 chars；请求消息+工具结构 85,426 → 82,511 chars（审查修复后能力块 1,467 chars）。
- **AB-C2a**：第一次请求保留空记忆边界；同轮 `step > 0` 只省略精确匹配的空召回/开场说明，真实记忆、完整事件故事与聊天历史不动。
- **P7 标准槽位**：`p7.experience_hints` 位于 AUXILIARY 的短期便签后、撤回候选前，独立 600 tokens / 4 条预算，只接收 confirmed；S7 默认不安装 provider，0 Token，不实现正式行为触发。
- **诊断与维护**：请求快照新增两类标题、模块字符数、稳定前缀/工具 schema 哈希和请求结构字节；上下文诊断显示缓存 tokens、空提示省略与 P7 状态；P5 H-8 汇总实际发送、缓存报告与预算行为。
- **审查修复**：PR #466 的 11 条审查讨论（含 1 条重复）已集中处理：能力块恢复工具名与权限、无运行时工具时明确说明、P7 诊断改为请求局部并只统计实际发送、H-8 日志读取失败显示不可用、日期范围全文件扫描并沿用时限；补齐哈希准确性、4 条上限、真实记忆跨步骤保留、P7 槽位顺序四项验证。
- **隔离验证**：VEIL Lab `peter-20261127T170245/r4` run `p6-s7-r4-20261128-20261128T091129`（mock，¥0）审查修复后重新 `run verify` 通过（53/53 工具、`capability_state` 1,467 chars、`system.facts` 834 chars）；正式数据无变化。真实模型缓存命中、费用和延迟未追加付费验证。
- 报告：`docs/reports/p6-s7-context-purification-20261128.md`；验收入口：`docs/ACCEPTANCE.md` B-14。

## 更早（工单 460 · PR #461 · P6-S5）已合并

- 默认配置维持 `stopwords_enabled=False`、`candidate_k=8`、S5 情境判官启用、`association_enabled=True`、`association_contextual_enabled=False`。
- VEIL Lab 正式只读快照 `peter-20261127T170245/r2` + 日用模型 `gemini-4-hydrogen` 三路盲评（3 组 9 回复，¥1.10，`all_checks_ok=true`）：第 1 组平局、第 2 组情境版胜、第 3 组弱偏好。
- 在「VEIL Brain → 记忆监控」补齐自然联想总开关与情境相关联想开关，经 `/api/brain/layer-toggle` 持久化，下一轮生效、重启保留。
- 与后续工单 461/462 共享 `desktop/workspace-brain.js`、`veil/brain/brain_p4_api.py`、`veil/core/veil_agent.py` 与三份状态文档；S5 已合流并完成联合回归。

## 上一单（工单 461 · PR #462 · P5 健康巡检 + S6 开工门禁）已合并

- 合并提交 `ead71b6`（2026-11-27 15:38 UTC），**未部署、没有 Lan 验收记录**；验收见 `docs/ACCEPTANCE.md` B-9 / B-10。

### P5 健康巡检

- H-3 改为“悬空引用 vs 真正无关联记录”：sidecar 链接、合并指针、relations 外键为悬空；无事件/来源/引述/sidecar 关联/关系链接的记忆与无记忆/来源/阶段/证据的事件为“无关联”。逐条显示对象、类别、判断依据，只报告，不删除、不合并。
- H-7 删除 1024 维硬编码：读取 `meta.embedding_model` 与角色配置的 Embedding 模型身份，按库内 `vectors.dim` 分布、`length(vector)` 与索引状态逐条对账；同一次扫描的采样余弦也使用记录维度。
- 新增指定日期段的 `period`：记忆/事件/阶段/版本/认知版本增长，期间重复、碎片、悬空引用、索引异常；每个检查带 `scope`，明确区分全库当前与期间变化。
- 历史状态只依据既有 `health-snapshots.jsonl`；无快照写 `no_snapshot_in_range`，不虚构历史。导出/复制报告包含期间段落与数据范围。
- 接入现有 Brain 健康页（期间卡片、范围标签、判断依据）、定期巡检调度与增长报告。

### S6 开工门禁

- 聊天历史索引：增量解析、400 条有界文本缓存、旧证据按 ID 按需查询；删除/截断/替换/同长度改写使缓存失效；重复与召回消息不作为证据。
- 证据核验：`event_ledger` / `quotes` / `sources` 有界分页，超出窗口标记 `unavailable` 而非“证据不存在”；一次核验共享墙钟预算（默认 1200ms），SQLite 争用超限保守降级，不误晋升、不阻断聊天。
- 反证：按规范化文本去重。不超过 120 条时整批送审（含无共同文字的跨语言否决）。超过 120 条时只分批核验触及该认知或证据的反证；无关积累不停止其他晋升；中间批次通过不晋升。更正索引在淘汰后回扫日志。
- 跨语言否决：无共同文字锚点的翻译候选经受预算约束的语义核验；真实模型实验中翻译候选 `contradicted` 不注入，无关正例 `supported` 并注入；Lan 显式恢复旧认知有确定性测试。
- 幂等：facts/growth 追加与修订、relationship 追加与修订、ongoing 新增/更新/完成/重开使用持久化回执；丢响应、并发重试、进程重启后同操作只落一次，返回原结果与原 ID，不额外写版本；Lan 删除/完成后旧回执不再伪装成功。

## 上一单（工单 462 · PR #464 · P6-S6-1）已合并

- 合并提交 `90846bd`（2026-11-27 23:15 UTC），**未部署、没有 Lan 验收记录**；验收见 `docs/ACCEPTANCE.md` B-12。
- **送达记账（只在实际送达后）**：`veil/brain/memory_weights.py` 新增 `memory_delivery_events`（`request_id|memory_id` 幂等键）与 `memory_activation` 聚合；`Memory.confirm_delivery(request_id, session_key, regenerated)` 在 S5 确认送达后调用；失败/取消/回滚不写；重生成只更新最近活跃、不增加强化计数。
- **保护性衰减与版本化重要度重评**：`effective_score()` 只对 `importance<=6` 且未置顶的活跃度投影按半衰期衰减；`memory_importance_proposals` 经统一接口 `MemoryWeights.propose()` 记录原因码、证据与版本，支持撤回；活跃度排序默认关闭。

## 本单（工单 464 · P6-S6-3 后台认知巩固与经验提炼）做了什么

- **后台巩固引擎**：新增 `veil/brain/cognitive_consolidation.py` 与系统提示词 `veil/prompts/defaults/memory.consolidation.prompt.md`（`memory.consolidation.prompt`），采用近因+价值均衡增量选批、关联历史锚点、UTF-8 字节自适应裁剪、批次指纹去重与跨日状态持久化，默认关闭（`enabled=False`）。
- **认知演进与 S3 严格治理**：零平行认知存储，全部新认知与冲突修订经 S3 `LearnedContext.submit_candidate()` / `reverify_relationship_evidence()` 与 `RelationshipSemanticWorker` 落库；幻觉引用与重复总结拦截、S6-2 不洁自主输出过滤、纯自主无用户原话降级 `uncertain`（防循环自证）、锁定与用户主权硬保护、冲突修订保留 `outdated` + `superseded_by` 历史版本。
- **跨模块协作与 P7 接口**：接通 S6-1 `MemoryWeights.propose()`（含去重与拒绝尊重，默认不自动应用）、读取 S6-2 审计后 `autonomy.jsonl`，巩固结果经 `LearnedContext` 进入后续聊天与自主活动上下文；预留 `p7.experience.v1` 结构化情境经验接口与确认/否决治理（不注入 `HEAD`）。
- **调度、预算、恢复与界面**：独立 `PeriodicBackgroundTick`、共享 `Budget` 类目 `cognitive_consolidation`（默认 `¥0.05/日`、24h/2次日上限，精确费率结算并在 `/cost` 单列）、`in_flight` 崩溃恢复与指数退避、脱敏运行日志；复用 Brain 首页/「关系与成长」页与费用管理页及 Electron `main.cjs` 路由白名单，配置持久化。
- **验证**：新增 `tests/test_p6_s6_3_cognitive_consolidation.py`（14 项端到端与复查回归场景）与 `desktop/tests/cognitive-consolidation.test.cjs`（6 项）；定向 15 个 Python 测试模块 **269/269** 通过，桌面 **71/71** 通过；VEIL Lab 完整生产快照 `peter-20261127T170245/r3` 隔离 run `p6-s6-3-r3-20261128T084025`（mock，¥0，零触碰正式数据）完成跨日全链路演练且 `veil-lab run verify` 通过；报告见 `docs/reports/p6-s6-3-cognitive-consolidation-20261128.md`。

## S6 开工门禁与 S6 子阶段状态

| 工程事项 | 状态 | 证据 |
| --- | --- | --- |
| 聊天历史增量索引、有界缓存、旧证据按需查询 | **已关闭** | `tests/test_p6_s6_chat_evidence_budget.py`；5 万条基准 0.256s 首建 / 0.435ms 重复 / 0.824ms 追加 |
| 实时证据统一墙钟预算、分页与安全降级 | **已关闭** | 同上（真实 SQLite 排他锁 + 旧 200 行窗口外证据 + 截断降级） |
| 追加重试持久化幂等 | **已关闭** | `tests/test_p6_s6_idempotent_writes.py`（丢响应/重启/4 线程并发/状态守卫） |
| 反证长期积累有界、不丢相关否决 | **已关闭** | 超限按相关性分批；无关积累不阻断其他晋升；相关否决不丢 |
| 任意跨语言同义否决与无关正例 | **已关闭（能力边界内）** | 单测 + DeepSeek 合成实验 `docs/reports/461-cross-language-live-20261127.md` |
| 情境自然联想隐式 `trap` 穿透 + 同轮判官联合门控 | **归入 P8**（非 P7 阻塞） | 见 `docs/tickets/460-p6-s5-retrieval-judge-association.md` |
| S6-1 送达激活、保护性衰减与版本化重评（PR #464） | **已部署 `d7fe9ec` · 已销账** | 首轮体验通过；长期效果归 P8 |
| S6-2 自主闲暇联想（PR #463） | **已部署 `d7fe9ec` · 已销账** | 默认关闭，面板已确认；长期效果归 P8 |
| S6-3 后台认知巩固与经验提炼（PR #465） | **已部署 `d7fe9ec` · 已销账** | 默认关闭，面板已确认；长期效果归 P8 |
| S7 上下文纯化与接口收口（PR #466） | **已部署 `d7fe9ec` · 已销账** | 开发侧实测通过（422 次请求、305 次缓存上报、P7 槽位 0 Token） |

## 已确认的推进顺序

1. P7-S1~S4 已全部合并；均未部署，P7 默认关闭。
2. P7-S5 已按产品边界完成最终工程收口；PR #478 等待合并审查；不自动合并、不部署、不提前施工 P8。
3. Lan 的最终体验确认放在 S5 之后，只做一次即时体验，不需要技术测试或长期观察。

## 下一步

- 等待合并审查最终 HEAD（PR #478）；不自动合并、不部署。

## 验收入口

[docs/ACCEPTANCE.md](docs/ACCEPTANCE.md) —— 按模块分组，每项都有复选框和操作步骤。
