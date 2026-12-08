# 当前状态

> 第五阶段 G4 仓库长期治理 PR1（确定性静态守卫、架构契约与健康基线脚本）：新增 `ruff.toml` 与 `scripts/check_ruff_increment.py`，按 PR 基线与 HEAD 对变更文件做 Ruff 诊断多重集合对比，只阻断新增的 F/E9/B/高置信 S 问题（含不可自动修复的 F821/F811），未触碰文件的存量 387 条不阻断，不使用 `ruff check --diff`；新增 `.gitleaks.toml`、`scripts/check_secret_scan.py`（Gitleaks 开源 CLI，扫 PR 全部提交，强制 `--redact`，日志只输出文件/行/规则，不回显密钥原文）与 `scripts/check_forbidden_paths.py`（与 `veil/system/maintenance.py` 的 `FORBIDDEN_PATH` 同口径检查变更路径，并只对新增行检查本机 Windows 绝对路径）；新增 `tests/check_repo_governance.py` 锁死已确认的 G5/G3 硬边界：`veil.core.veil_agent` 仅允许 `veil.server.*`/`veil.__main__` 导入、`veil/` 顶层导入 SCC 恒为 0、`veil/brain/storage/` 外 `sqlite3.connect` 只减不增、`veil/prompts/defaults/` 零硬编码 Peter/Lan、8 个退役模块防回流、`desktop/*.js` 的 75 条 `/api/*` 调用必须在 `desktop/main.cjs` 与后端路由表存在；新增 `scripts/repo_health.py` 与 `docs/architecture/repo-health-baseline.json`，只读输出代码规模、大文件/大函数、架构指标与趋势指标并支持基线对比（added/known/resolved）；同步修正 `docs/architecture/repo-layout.md` 对 `profile_notes`、`event_migration`、`research/` 的陈旧引用。不新增生产运行依赖、不改 Peter 运行时行为、不建数据库/新 UI；本单只交付脚本与基线，CI 分级接入留 PR2 串行施工。待合并、未部署。

> 第五阶段 G1 最终收口单：`update-main.cmd` 复用 `veil.system.backup_restore pre-update` 在更新前冷备份（不加 `--skip-backup`，备份失败或有本地数据但缺少 `.venv` 时直接停在原版本）；补齐 `brain_backup.py` 缺失的 `Any` 导入，删除全仓零调用的 `load_vectors()` 及经核实非公开导出、无副作用的 27 处未用 import；从 `requirements.txt` 移除未直接导入的 `numpy`（`requirements.lock.txt` 与安装流程不变），清理 `requirements.fetch.lock.txt` 过时 Ombre 注释；清理桌面与后端过时的「短期便签」「灰度」文案；保留工具别名等现有产品能力与历史 `veil.md`。**剩余维护债务（本轮未处理、不标为已完成）**：前端多样式表历史层叠与 `!important`、剩余宽泛异常与过度防御分支、部分高复杂度函数（如 `windows_interaction._invoke`、`executor_opencode.run`、`brain_health.run_health_scan`）及工单号测试归并，后续按需在常规维护中处理。本单完成后停止 G1 专项施工，进入部署与真实体验验收。已合入 main，未部署（[#563](https://github.com/yecays-ai/veil-agent/pull/563)）。

> 第五阶段 G1/G5（[#560](https://github.com/yecays-ai/veil-agent/pull/560)、[#561](https://github.com/yecays-ai/veil-agent/pull/561)、[#562](https://github.com/yecays-ai/veil-agent/pull/562)）：合入大脑与记忆内核、桌面入口与样式、系统底座与运行时三单收口；收敛请求快照脱敏、HTTP 令牌读取、冷恢复校验及系统内部重复逻辑，保留既有巡检线程、冷恢复锁、隔离验收精确提交、Electron 权限表与 CI 提示词检查器。已合入 main，未部署。

> 清理看屏误拦、桌面交互/文件死锁、MCP 开关打架与反人类 UI 交互（[#559](https://github.com/yecays-ai/veil-agent/pull/559)）：解除瞄一眼对全局自主活动总开关的绑定；普通聊天开放浏览器截图并收紧 `SENSITIVE_LABEL` 整窗误伤（保留 `IsPassword`、密码管理器与银行/收银台/付款确认拦截）；桌面文件补齐常见文本/数据/图片读取并解除用户改写后 `_own_file()` 死锁，收窄 `_SENSITIVE_NAME`/`_SENSITIVE_EXTENSIONS`；允许搜索框输入与已批准软件常规打字；收口 `mcp-services.json` 迁移开关并改小红书失败为短冷却自动恢复；修正记忆删除文案、解除手动巩固前置锁、同步体检调度器互斥、取消长任务完成强制弹窗、默认展开设置页「模型」「外观」并移除 `brain-layer-switches.json` 脑裂兜底。复审核实并保留截图隐私、文件身份与大小上限、旧应用授权、MCP 总开关；Lan 的长期任务完成以手动确认记录，角色仍需依据。已合入 main，未部署。

> 合并减法收口（[#558](https://github.com/yecays-ai/veil-agent/pull/558)）：退场旧经验注入（`experience_provider`）、记忆权重（`memory_weights` 及活跃度派生表/迁移/回填）、`profile_notes` 与 `event_migration`；桌面侧栏三分组与 `#activity-view` 静态声明归位 `chat.html`，退场 `workspace-inventory`；工作检查点并入 `investigation_checkpoint`（新建调查任务保留未关闭的 `work` 字段），`brain_backup` 恢复改为从备份回填当前健康 `brain.db` 并对 `sidecar_events`/`write_journal`/`event_sources` 统一过滤永久删除墓碑，`budget._totals_full()` 收敛至 `LedgerTotals()`，`config_registry` 改为只读投影，退场自动生成维护文档。已合入 main，未部署。

> 桌面按钮收尾与 G3 第 7 项（[#556](https://github.com/yecays-ai/veil-agent/pull/556)）：成长和习得认知在认知页直接编辑，移除旧档案编辑副本；关系纠正原处保存。分离窗口的跨页跳转保留记忆、事件和请求编号；诊断快照、审批通知及 CSS 重载已接回实际入口。自主活动工具摘要与返回聊天摘要复用 `autonomy_tool_refs()`（及 `autonomy_tool_evidence()`），保留合规的 `tool_target`、`result_id` 与 `canonical_tool`；无编号旧记录照常显示，结果未知操作不标为成功，私密查询与正文仍不带回聊天。已合入 main，未部署。

> G2-03：经历反馈永久删除的桌面回执保留目标 ID，已删除记录不能从恢复按钮撤销。离线备份命令按 ID 清点，分别确认替换净化代次和不可逆清除原件。隔离测试覆盖冷备份、Brain bundle、临时副本和中断接续；正式数据的读取和清除仍待逐项授权。

> G2-02：接入模型自主选模、有限重试、授权候选故障切换与全候选不可用续跑（`veil/core/model_routing.py`、`veil/core/model_settings.py`、`veil/chat/tool_turn.py`）。限流、超时、暂时不可用按共享尝试和等待上限做有限重试，认证/权限与本地状态错误不盲重试，冷却状态跨重启落盘且不做付费探测。`model_routing` 工具（归 `self` 分组）可查当前及实际模型/渠道、授权候选、能力、近期故障、冷却、延迟与费用，并做本轮临时切换而不改长期默认；派发前复核账本可核实性、显式授权（有 Key 不等于有授权）、工具/图片兼容（未知能力不当作支持）、必要上下文与预算。切换在原步骤续跑并保留人设、记忆、输入与工具回执，已成功和结果未知工具不因换模型重放；每次派发独立预留、结算和记录，费用不明保留占用。全候选不可用时保存原任务、已完成结果、费用与失败原因，仅临时故障自动续接；缺配置或权限不空转、不刷聊天错误。已确认送达的瞄一眼弹幕和消息没有明确要求继续时直接结束，瞄一眼不隔时重放。用户取消或授权撤销即停止。主动发图和已开启的瞄一眼直接把新图交给当前模型，不让旧「仅文字」配置拦截；接口明确拒图时不偷偷去图或换线路，模型设置也不再要求手选文字/图片。用户选定的主线路不被过期工具能力标记挡路，自动候选仍复核能力与授权；撤掉重复的出站长度预检，保留路由的最终检查。受批准窗口可按需重新截图，不绕过隐私保护。已通过隔离假供应商真实调用链及 408 项核心回归；已合入 #554，未部署。

> G2-01：既有巡检周期接入维护通知与反馈删除后的本机状态同步。维护状态只留诊断；侧栏始终保留诊断入口，需人工处理时只给入口加标记，不写入聊天或模型上下文，不触发额外模型请求。诊断可接管问题及保存未知操作的核实依据，工具账本负责防重放。失败或不完整的巡检仍受原扫描间隔限制。正式客户端体验和送达待批准部署后验收。

> 第五阶段 B5-1（[#551](https://github.com/yecays-ai/veil-agent/pull/551)）：统一同步与延后审批的授权对象（`ApprovalRequest`/`ApprovalGrant`）、范围绑定、有效期、撤销与单入口消费（`veil/tools/approvals.py`），并移除 `wake_context` 与执行器内重复的审批包装及分支；保留原有聊天 y/N、桌面审批卡、回执与敏感权限边界，不做通用 N 次授权，开关（开启后保持到用户关闭）与一次性临时预算／当天加醒分开。已合入 main，未部署。

> 第五阶段 B4（[#549](https://github.com/yecays-ai/veil-agent/pull/549)）：显示名从角色配置读取，新增 user_name；程序文案、默认提示词与桌面标签随角色变化。生活、心情、虚拟卡和成长来源使用 user/character，旧值只在读取时映射，普通保存保留未编辑旧记录的原值；聊天协议角色、历史正文、数据目录、账本与内部槽位不改。已合入 main，未部署。

> 第五阶段 B3（[#548](https://github.com/yecays-ai/veil-agent/pull/548)）：自主活动证据改读完成时刻与 note／decision／result_reason，带回实际结果状态；尚未完成、事件之后才完成和时间窗外的活动不采入，不补写历史。工具日志已有的脱敏目标、结果标识与规范工具名传入现有自主摘要和 Dream，沿用成功筛选、条数与长度限制；不传整页、截图、打印原文或工具输入。已合入 main，未部署。

> 第五阶段 B1（[#545](https://github.com/yecays-ai/veil-agent/pull/545)）：真实设置变更（含 MCP 总开关和单服务开关）从第一次修改起固定等 30 秒，期间合成一条独立系统消息唤醒；不冒充用户聊天，不占自主次数，不动闹钟。审批同意和拒绝立即排入系统回执，不等 30 秒。获批后可直接开启指定设置（瞄一眼、自主活动或一个 MCP 服务），持续到用户关掉；当天额外一次唤醒和临时预算不改长期限额。敏感动作仍在原工具入口检查权限，不从文案重放授权。已合并并在真机开始验收；[#547](https://github.com/yecays-ai/veil-agent/pull/547) 跟进：审批、开关和实际显示的弹幕／弹窗按时间进聊天（快速审批也先显示申请，再显示决定）；兼容旧打印回执的跨轮原文，普通聊天里 Peter 可看到今天的唤醒次数，也可用活动工具查询，由他决定是否申请，当天最后一次正常醒来也同样可申请。未部署。

> 第五阶段 B2（G1 S1/S2/S3）：本地预检拒绝和事务回滚按“确定没写”处理，不再误暂停自主活动；未知写入只有在核对 Brain 写日志证明确实落盘后才解除故障状态，其他未知写入仍禁止重放。向量记账和本地保存分开：没有发出 embedding 请求就不记向量支出，向量预算不足也不挡正文保存，真正发出的重试按实际用量记账，未覆盖的重试留待以后。图片被拒后的降级重试改为每次派发独立预留、独立结算，首次派发没有供应商用量证明时保留保守费用。测试与合并状态以 [#544](https://github.com/yecays-ai/veil-agent/pull/544) 为准；未部署。

> A3 退役（[#543](https://github.com/yecays-ai/veil-agent/pull/543)）：移除 QQ 聊天、QQ 邮箱和 Codex 监视的运行入口、配置、界面与诊断状态；瞄一眼继续使用迁移后的空闲计时。旧聊天与诊断记录仍可读取。合并与 CI 以 PR 为准，未部署。

> 去 AI 味第一批 A 批（[#541](https://github.com/yecays-ai/veil-agent/pull/541)）：拆掉"能力公告"注入子系统——新角色首轮请求不再被程序塞入过期的能力更新公告，公告队列与一次性标记不再写入；`capabilities.json` 只保留权限清单，能力变更记录仍可由 `capability_history` 按需查询。顺带清零仓库内本机绝对路径（隔离预览脚本绝对兜底、测试夹具、历史文档占位符）。已合入 main，未部署。

> 记忆写入、修稿、归组、Dream 巩固和召回判断可在指令集中编辑。聊天、醒来和表情包／卡片后的文字复用换行拆泡；日历优先提供今天的待办，已显示弹幕可以回接，到点提醒的主题与时间不随可选背景裁掉。

> 打印：新增可选的本机 AY-D33 MCP。文字或 PNG/JPEG 先给模型私下预览、调版，再提交同一张小样；提交回执不显示内容，Peter 会在最近聊天里接上最近两份原文或图片，原件复用角色的 Lab 文件，编号可从工具历史回查；原文和小样不进入工具日志与调查记录。#539 跟进：打印进程两项注入告警已核对为固定脚本／JSON 标准输入的误报，只对该调用点作精确标记，并增加恶意字符串隔离、归档和防重复提交测试；54 项离线回归通过，未改打印行为；检查结果见 PR。

> 第五阶段 G3：自主工作台遇到敏感操作仍停止，在已有审批页留一条待处理请求；批准或拒绝随下一次成功的唤醒回传。延期决定只供知悉，不能授权重放。

> 第五阶段 G1/G5：已结案研究、实验结果和一次性复验脚本退出主线，原版可在 [历史版本](https://github.com/yecays-ai/veil-agent/tree/399d8805d35d84128f95dbccc627654c92b916c8) 回查。正式恢复、回滚及隔离验收入口保留。

> 第五阶段 G3 第一批：Lab 执行与回查使用真实状态，保留产物回执和防重放；取消的日程不列入接下来；未送达回合按请求撤回召回标记。

> 第五阶段 G1/G5：清理无生产入口的自动重评和旧事实校验补救。手动重评、交付重试和旧草稿恢复继续走原入口。原子写入、共享类型与预算读取归现有权威模块。

> 第五阶段 G1/G5：清理已退役的 P7 反馈写入和证据探针、无调用的记忆辅助代码，以及 POST 的重复鉴权和不可达生活记录分支。历史档案与反馈读取、删除、备份恢复继续走当前入口。

> 第五阶段 G1/G5：聊天核心负责轮次与工具编排，预算、角色配置、消息投递各归其模块；Web 入口与 HTTP 路由分开。Brain 健康检查、证据读取、召回回执和 Dream 持久状态各有归属；桌面只在入口拼装设置、事件和诊断页面。

> 第五阶段 G1/G5：撤下八条聊天／醒来旧公告，错误只附实际收到的参数和已知改法。模型输出上限由实际请求入口应用；桌面不再重复改写聊天配置。

> 第五阶段 G1/G5 · [#529](https://github.com/yecays-ai/veil-agent/pull/529)：每日自主预算与唤醒次数可改。按剩余额度（扣支出和预留）÷ 剩余次数分配，闹钟和自然醒共用同一本账。预算页只提交改过的值。工作台保留自己的单次上限，醒来期间的经历整理仍受自己的日上限约束；全程序硬预算、60 步／15 分钟和瞄一眼独立限制照旧。验证见 PR。

> 第五阶段 G1/G5：事件新增、改写与待提交恢复共用 Brain 写事务，去掉旧投影写入。提交时核对事件版本；旧修订只补记已落盘结果，不重放过时稿。历史账本、来源、手改与锁保护保留。

> 第五阶段 G1：清掉未被运行时调用的旧追问匹配器、两个已失效的召回参数和两份退役联想提示词。现行召回、去重及历史读取不变。

> 第五阶段 G1/G5：[#527](https://github.com/yecays-ai/veil-agent/pull/527) 收拢记忆读取；[#528](https://github.com/yecays-ai/veil-agent/pull/528) 只保留新版档案库与事件页，移除旧页和专用接口，沿用现有记忆写入、版本、锁与恢复。验证与 CI 见 PR。

> 第五阶段 G1：移除已结案的 P7 验收、P3-4 一次性维护及 Ombre 旧布局清理脚本和对应专测。历史报告与正常备份、恢复入口保留；不改变 Peter 的运行行为。

## 现有基础

- 记忆专项已合到 [#521](https://github.com/yecays-ai/veil-agent/pull/521)。Dream、认知写入、自然召回和主动回查的设计见[记忆专项总案](docs/phase4-memory-plan.md)。
- 开发者设置、诊断和更新走现有桌面入口。正式运行版本和体验验收不要从历史施工记录推断，验收操作放在 [ACCEPTANCE.md](docs/ACCEPTANCE.md)。

## 历史状态记录

[旧施工记录与验证证据](https://github.com/yecays-ai/veil-agent/blob/883d378f0d643b76a69f1a6b9b6800e3aab215b2/STATUS.md)保留在原版。标为“待 PR”或“下一单”的旧记录不再作为当前计划。
