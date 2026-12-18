# 当前状态

QQ 接入候选（#653，未合并、未部署）：已收口聊天投递与 MCP 适配边界、图片大小、事件接收和历史索引；自主 QQ 主人私聊保留原自主轮信息。真实小号已验只读连接、好友列表和关停，真实看图、私聊和发表待验；主动加好友暂无经核实的协议接口。见 [验收清单](docs/ACCEPTANCE.md#qq--三端与自主社交) 和 [隔离联调配置](HANDOFF.md#qq-653-小号联调未部署未签收)。

当前正式运行版本：2026-12-18 北京时间约 04:15，备份后更新至 #647（f7cda4f6）。Windows 桌面和后端已重启；原手机 HTTPS 网关已验证可访问。这是部署记录，不是 iPhone 真机或 P6 F 签收。双审计修订仍是未部署候选，见 [验收清单](docs/ACCEPTANCE.md)。

Brain #656（未合并、未部署）：移动阶段在事务内核对两端锁，历史读取使用同一快照。新建与续写都回报索引待补建，启动和定时整理可在预算内补建，无需再写一条记忆。

P7 终审收尾候选（`#649` / `p7/final-closeout`，基于 `#648`，未部署）：15 个原巨型生产文件及 `model_settings.py` 已全部按职责拆归既有模块，全仓 ≥1,200 行生产文件归零（零新增文件）；Brain 首页/列表/详情生命周期拆开并接入桌面离页清理；模型请求改按候选能力装配并补官方/带端口/中转对照测试；原生 Electron `smoke.cjs`、Node 90/90 与受影响 Python 回归通过。正式仍是 #647；条件删除正式库核查、部署、真机/付费现场验收及 P6 F 未签收。

Python 循环依赖收口（候选，未部署）：将角色身份归一化、不可信工具数据包装、Lab 命名校验和检索富余常量归回既有叶子模块（`agent_types`、`facts`、`paths`、`brain_retrieval`），移除对应反向导入、回调包装及重复局部导入，全仓 158 个生产模块顶层与函数内导入均实现 0 循环；受影响 766 项 Python 回归及架构增长检查通过，未改变业务行为、预算与工具权限。

聊天互动（#647 已部署）：Peter 的贴表情、收藏和回顾聊天跟语音回执一起滚动，由原有「聊天里显示互动通知」开关控制；重开页面不再弹出旧互动。表情仍贴在原消息上，手机系统推送规则不变。

P7-05 候选（未部署）：手机能编辑与桌面共用的说话样例；主聊天空闲时可停后台任务。桌面、分离窗口和手机网关已用同一消息对照恢复及去重，正式 iPhone 和真实推送待验。见 [逐项验证和全阶段变化](docs/ACCEPTANCE.md)。

P7 收尾补单（候选，未部署）：暂停恢复的原任务状态和费用回到长任务模块；桌面增长图、按日明细与报告各自防止旧请求覆盖新操作。诊断概览共用一次读取；离线文本和 JSON 不再把历史在线状态显示为当前，仍可查看最后已知版本和配置。已用本机隔离 Windows 与 Edge 验证导出、两种诊断、冷却续跑、停止与账本边界。

P7-04（候选，未部署）：普通输入和补话共享落盘；自主卡片与文字共享投递队列和回执。真实本地服务配合 Edge 桌面页和手机网关验过：已收后的迟到错误不恢复草稿，真正失败可重试；同文两个独立 ID 均入库。溢出恢复只提交可送达的气泡；工具返回真实结果，保留实际无进展退出。长摘要、补话按实际空间拟合，不破坏已有原文前缀；只抑制整段已实发重复，不改新正文。自然唤醒、瞄一眼和后台续跑共用投递及收尾；压缩只移除指定的活动段落；过近闹钟明确拒绝、不改时间。生活页共用一次读档，聊天只读最近三个不同任务；日历请求保留自己的末六条、既有开关和预算。上下文日志按拟合后标签统计。隔离使用虚构数据与本地模型替身，未验正式数据、iPhone 和付费模型。

P7-03（已合入 #642，未部署）：Brain 直接读写 SQLite，移除虚拟 JSONL 代理、重复存储与无人使用的旧热备导出。记忆页可按 ID 打开归档及后页结果；写入只校验实际改动的表，单角色共用事件服务。Dream 依据可回看的原话处理旧事，守住用户锁定与删改；冷恢复在本机有删除标记时不会复活已永久删除的记忆。隔离 Windows 已验证旧库升级、浏览器记忆流程和备份修复，正式数据及付费体验未验证。

自主 Windows 文件与 Lab 回归（已合入 #641，未部署）：复用现有目录、文本/图像与写入工具恢复原有授权范围；已登记的旧作品可改写或可恢复地收回，用户原件不自动动。恢复现有本机镜像下的离线 Lab Python：不联网、不挂宿主目录，结果只写声明的工作文件。Windows 隔离实例已串行验证自主写脚本、计算并把结果留在测试桌面。 #651 从自主调度到工具回执追查：移除单次失败关总开关，保留未核实操作的精确防重放；修正授权文件路径的单次与批量读取、未发出/空模型回复误退整个服务、暂停早于模型调用时的处理。真实 Chromium 和虚构角色回归通过；本轮未开启 Docker、未验证实际外部写入或物理设备。

P7-02（候选，未部署）：已清退旧 filesystem server、直接 GitHub/小红书入口和增长日记逐次授权工具。内置 GitHub/小红书继续通过 MCP；普通授权宿主任务可直接追加，旧未确认操作不自动重放，不挡其他工作。隔离的 Peter/Ghost 角色在启用网页和本地 MCP 时，各首轮常驻干活 10 项，自主首轮可直接搜索和读网页，普通聊天仍按需展开。

P7-01（已合入 #639，未部署）：按实际模型尝试结账，未发释放、已发用量未知按上界估算。单次批准仅限相应活动与当天；翻译与免费转写不算聊天调用。后台与候选按请求取设置，Windows 写入未确认不报成功，更新目标固定在检查过的提交；活动设置读坏不会回退到默认次数。

P6 工具面（候选，未部署）：不再分开注册目录树、大小、查询、文件信息、精确编辑、删除、建目录及此前隐藏的批读/追加。原有能力移进四个文件入口；离线生成的首轮常驻通用干活入口为 8 个，完整 F 仍待逐项验收。

输出与长任务（候选，未部署）：Peter 留空自动时，未声明输出容量的线路兼容默认值为聊天 8192、工具 32768；已知模型、用途和手工上限仍按实际约束。后台工作在跑时，主聊天分留扣除输入后的额度；分身沿用选择的模型容量和同一账本，不再照抄普通工具上限当成唯一容量。Peter 的聊天、分身与自主活动在自动模式按预算、进展和停止信号收口，无预设总步数；显式角色步数继续有效。后台命令可按需指定时长，不填则等进程正常完成或用户停止；日志页大小可调。宿主任务的授权有效期和既有手填值不变。手填格式保持旧版可读；留空仍可使用超过 65536 的已声明模型容量。运行中的后台任务不会被相同读回误判为卡住；重复失败仍暂停，已送达的气泡不重复入历史。

自主活动预算卡的处理结果只写回执，不再唤醒前台聊天。批准的单次额度留给下一次正常自主活动；本次已花费后碰到预算限制则停下，不在同一轮追加申请。所有已授权且有 Key 的线路都在冷却时保留原闹钟，不提前消耗次数；低额度 DeepSeek 唤醒优先把输出留给完整工具调用和文字，整轮预算沿用同一笔账。

P6 v7 宿主修复（候选，未部署）：`run_command` 新增显式 `detach`，只在调用方明确要求时保留命令正常退出后启动的应用/服务；默认受管命令与超时/停止仍清理整棵进程树。子 Agent 的显式相对 `cwd` 按子 Agent 项目目录解析。`subagent` 与 `mcp_local` 不再因角色配置缺少 `lab` 分组而永久不可发现，仍按宿主开关、工具开关和当前用户任务授权，系统事件与自主唤醒的宿主边界不变。前台默认 120 秒、最高 600 秒；后台没填就不设倒计时，分身按预算、停止信号和任务授权运行。文件工具对 VEIL 数据目录的拦截只是防误触；宿主 PowerShell 运行在当前 Windows 用户权限下，不是目录沙箱。真实模型复验与 F 签收未做；未部署、未改正式 Peter 数据。

P6 v7 E（候选，未部署）开放用户宿主任务内的本地 Python stdio MCP 热接入。按需展开 lab，用 mcp_local 登记、停用、启用或移除。现有角色备份包含 workspace/mcp-local 下的源码和 mcp-services.json。 角色关闭宿主执行时，自建直连工具不启动、不重连、不可调用；超时或中止保留结果未知，不自动重放。

P6 v7 D（完整并行子 Agent，#632 已合入，未部署）：新增按需展开的 `subagent` 入口（`veil/tools/subagents.py`），直接复用 A/B 的宿主命令、真实路径文件、联网/MCP、后台任务、单次完成通知（`UserNotices`）与共享费用账本；支持多子 Agent 并行后台运行且不阻塞主聊天，支持查看进度、单独停止某个子 Agent、整单停止联同子命令清理，以及完成后自动续接原任务收回结果。严格继承父任务权限边界（非用户触发、未开宿主执行角色、`readonly` 模式和需审批工具均不扩权，结果按不可信数据包装，重启标中断不重放）。旧只读委派 `veil/autonomy/delegate_agent.py`、`delegate` 工具及 `build` 分组已彻底删除。本轮未部署、未改动正式 Peter 数据。

P6 v7 C2（清退旧文件/审批工具层，候选未部署）：已删除 `windows_files`、`desktop_list`（含后台扫描）、`desktop_find_file`、`desktop_read_text_file`、`desktop_read_image`、`desktop_create_file`、`desktop_move_to_trash`、`desktop_tidy_apply`/`desktop_tidy_revert` 以及 `desktop_files.py`、`desktop_scan.py`、`desktop_tidy.py`、`file_batch.py`、`/api/desktop-tidy/revert` 路由、固定清单审批卡与对应分组/别名/UI/测试；新增通用真实路径图片读取工具 `read_image`（按需展开“桌面控制”，实际图片经视觉输入传给模型）并从 `host_execution.py` 拆出 `host_files.py`；历史可撤回的 `desktop_tidy_runs.jsonl` 记录保留在磁盘并由独立恢复脚本 `scripts/restore_legacy_tidy.py` 承接（支持 `--list`/`--dry-run`/`--apply`）。A/B 的宿主命令、通用文件与后台任务，以及预算/自主次数审批、桌面窗口控制、聊天/记忆/手机功能保持不变。本轮未部署、未改动正式 Peter 数据。

P6 v7 C1（清退旧 Agent 运行时，候选未部署）：已删除 OpenCode/workbench、旧 maintenance 自维护、Docker Lab Python 执行及其后台、注册、配置、UI、路由、别名和测试；Lab 预览/小游戏入口保留。A 的宿主命令/真实文件工具与 B 的后台任务保持可用。本轮未部署、未改动正式 Peter 数据。

P6 v7 B（通用后台任务，候选未部署）：`run_command(background=true)` 复用 A 的宿主执行；`long_task_status` 统一列任务、查状态、分页读输出和停止。多个后台任务独立运行，沿用现有完成通知；原用户任务可在进程内接着做，停止或重启不重放，普通系统事件仍没有宿主权限。旧 Lab 执行平台已由 C1 清退；旧扫描已由 C2 清退。

P6 平台 v7 · 交付单 A（宿主执行核心）本地候选，未部署。已新增通用宿主命令工具 `run_command`（Windows PowerShell 直通当前用户环境、支持 `cwd`/超时/stdout/stderr/退出码与预算内头尾截断，超时与手动停止通过 Windows Job Object + 进程树终止清理全部子进程；底层同步原语集中在 `veil/tools/host_execution.py` 供交付单 B 复用）；通用文件与图片工具（`list_directory`、`search_files`、`read_text_file`、`read_image`、`write_file`、`edit_file`、`delete_file`、`create_directory` 等，拆至 `veil/tools/host_files.py`）改为原生直通真实 Windows 路径，不再受 `data/<角色>/workspace` 或 `server-filesystem` MCP / Node.js 限制，任务内普通读写改删直接执行、不再逐文件弹审批卡；`run_command` 与 `delete_file` 首轮直接可见。旧 `windows_files`/固定清单审批入口已由 C2 清退；旧 OpenCode/workbench、maintenance 和 Lab Python 已由 C1 清退。

已合入基线（`origin/main` = `b53d4897`，#628/#629/#630/#631）包含 P6 v7 A/B/C1/C2；D 候选同样未部署、未改动正式 Peter 数据。

| 处置 | 入口 |
| --- | --- |
| 常驻核心 | `run_command`（通用宿主 PowerShell 命令）、`list_directory`、`search_files`、`read_text_file`、`write_file`、`edit_file`、`delete_file`、`long_task_status` |
| 真实宿主直通 | 列目录、搜索、读（含批读）、看图（真视觉输入）、写（含追加）、局部改、删、建目录等通用文件工具操作任意真实宿主路径、零逐文件审批 |
| 独立保留 | `growth-journal.md` 独立成长日记授权；预算/自主次数/开启能力等非文件审批；桌面窗口观察与控制 |
| 已清退 | 旧 OpenCode/workbench、maintenance、Lab Python（C1）；旧 `windows_files`、`desktop_list`/扫描、`desktop_tidy_*`、`desktop_files` 分组及固定清单审批与 `/api/desktop-tidy/revert` 路由（C2，历史记录改由 `scripts/restore_legacy_tidy.py` 恢复）；旧只读 `delegate_agent.py`、`delegate` 工具与 `build` 分组（D） |
| 按需分组 | 网页深度研究与浏览器、GitHub 只读、Windows 窗口控制、记忆管理、社交与生活扩展 |

Lab 的独立 Python 执行已退役；Lab 预览和小游戏入口保留，作品仍可打开。旧 OpenCode 工作台、maintenance 自维护入口和不再使用的 GitHub 令牌辅助脚本已删除。

## 历史运行基线 · 2026-12-13

正式 Windows 源码于北京时间 08:50 更新至 `34dd32c`（[#611](https://github.com/yecays-ai/veil-agent/pull/611)）。08:51 正式服务和桌面进程重新启动；本机健康检查确认服务就绪。这一版本包含下列已合入改动。它不代表每项都通过 iPhone 真机或长期使用验收；待验证行为见 [ACCEPTANCE.md](docs/ACCEPTANCE.md)。

[#612](https://github.com/yecays-ai/veil-agent/pull/612) 单独交付：一起的日子、火花、热力图和小收藏、聊天搜索、手机四套配色、语音倒数。通过本地浏览器验证，不在上述正式运行基线。

## 最近变更

- QQ 接入候选：每个角色可绑定一个本机 OneBot 账号。主人消息进入现有 Chat；好友来信只进本机收件箱。QQ 工具按需展开，角色原有宿主权限和费用设置不变。待真机核对项目见验收清单；不是部署记录。

- 主动回查：Peter 按 ID 读取故事时，首页可附至多三条可见旧事的标题与 ID；正文走精确 ID，不扫描记忆目录。目录、精确读取、时间线与版本回查集中在只读工具模块；自动召回和 Dream 不变。

- 心境与念头（#650 候选，未部署）：聊天、瞄一眼、自主活动共用私笺。可在同一笺里留下一个能独立延续的念头，thought 只管理已有条目。旧实验未覆盖本次合并。
- 互动感知（本地候选）：语音、表情、收藏与取消输入以事件时间进入 Peter 上下文；旧语音完整播放与重听附带原消息时间和简短摘录，可凭原消息 ID 回查；可在聊天与通知中打开本机的互动系统通知；Peter 收藏或给旧消息贴表情时触发手机推送通知（取消不打扰）；给 Peter 刚发的消息贴表情可接一轮普通聊天。

- 后台回合交付收口（候选，未部署）：自然醒、瞄一眼、失败续跑共用由聊天投递负责的回合边界。审批、暂停、预算和次数规则不改；输入期间暂存的气泡不因回合结束而丢失。

| 范围 | 正式版本包含什么 |
| --- | --- |
| [#611](https://github.com/yecays-ai/veil-agent/pull/611) 已读回执 | Peter 能在下一轮看到未获回复的各条气泡是否在前台聊天视野出现；Lan 回复后不再携带旧标记。 |
| [#610](https://github.com/yecays-ai/veil-agent/pull/610) 记忆正文与 Dream | 正常更新不再到第八阶段强制重写；事实原文可回查；有新理解才更新正文；Dream 可选择精修同一篇旧故事。没有批量改写正式旧记忆。 |
| [#609](https://github.com/yecays-ai/veil-agent/pull/609) 个性化记忆 | About Lan 学习明确偏好和跨不同经历反复出现的习惯，保留来源和手改保护；单次经历不当成长期偏好。 |
| [#607](https://github.com/yecays-ai/veil-agent/pull/607)、[#608](https://github.com/yecays-ai/veil-agent/pull/608) 记忆加工与召回 | 多批重建保留现有修订，失败保留原稿；聊天与自主醒来优先看到后来的理解，原文与证据按需回查。 |
| [#602](https://github.com/yecays-ai/veil-agent/pull/602)、[#606](https://github.com/yecays-ai/veil-agent/pull/606) 生活页及通知 | 手机与桌面共用每周待办、经期实录、静默便签和独立截止日；网页推送取代 Bark，弹幕通知不再带「弹幕最新」；iPhone 其余通知组合以验收清单为准。 |
| [#603](https://github.com/yecays-ai/veil-agent/pull/603)–[#605](https://github.com/yecays-ai/veil-agent/pull/605) 聊天、模型、看屏 | 引用、撤回、附件和重生成接齐；模型输入容量按线路，不覆盖手工值；看屏可重新读取，已回复的请求不重复续跑。 |
| [#596](https://github.com/yecays-ai/veil-agent/pull/596)、[#598](https://github.com/yecays-ai/veil-agent/pull/598)–[#600](https://github.com/yecays-ai/veil-agent/pull/600) 后台与时间线 | 记忆维护复用同一份档案和修订历史，收拢 Dream 写入；选模、窗口截图、自主续跑与手机图标修正；Peter 与 Lan 共用带实际发生时间的聊天和活动时间线。 |

## 维护与历史

- 仓库维护中心 [#597](https://github.com/yecays-ai/veil-agent/pull/597)、[#601](https://github.com/yecays-ai/veil-agent/pull/601) 已独立发布到 [GitHub Pages](https://yecays-ai.github.io/veil-agent/)，双语言 CodeQL 周检已运行。它和 Peter 的正式版本分别发布，详见 [维护说明](maintenance/README.md)。
- G1 专项已收尾。剩余技术债不当成当前开发单，按 [HANDOFF.md](HANDOFF.md) 移交。
- 详细施工、基线数据和当时的测试结果见 [上一版状态记录](https://github.com/yecays-ai/veil-agent/blob/34dd32cdc170209b5d611753cf93fc8a36a9af02/STATUS.md)。其中的「本单」「待合并」「未部署」保留原文，只用于追溯。
