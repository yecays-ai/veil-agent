# 当前状态

> 每周待办（life-weekly，隔离验证、未部署）：以所选日期的星期重复，仍用现有待办记录及勾选历史。手机和电脑同一日历入口，自主醒来沿用生活事实读当天未完成项；完成只算当天。未增加定时提醒。经期日历已接同一生活页：可补记、修改、删除经期起止，月历标记实录并显示周期天数；Peter 可按需读经期实录，不预测、不提醒。便签墙复用生活记录，Peter 可自己查看、在原便签下留言，双方均无消息通知。
> iPhone 推送收口（#602，待合并、未部署）：收到消息的前台手机不重复弹；应用名不再重复作通知标题；订阅按当前安装核对；桌面无法显示的弹窗/弹幕走手机；已处理申请点击有结果。不改普通跳转。手机设置可自行裁剪换安装图标，图片留在本机，既有安装须重新添加。
> 时间线连贯性（本单，待合并、未部署）：Lan 在界面看到的每条记录，Peter 下一轮都在同一条带时间的线上读。历史副本里 user / assistant / system_notice / 审批与弹幕回执 / 自主消息都在内容前带一格绝对本地分钟（`[2026-12-11 09:13]`），同一分钟的连续行只第一行带；不传 reference、不用 today/about N，同一行在两次请求里逐字不变，不破坏缓存前缀。时间分隔线阈值 60→15 分钟，与桌面 `GROUP_GAP` 一致；跨午夜保持原「next day」文案，`GAP_NOTE_MINUTES` 仍是 60。系统通知与审批回执作为时间线上的一行：用已落盘的时间线条目时间（`publish_batch` 的 `entry["time"]` / `decided_at`），前面补与历史末行算出的分隔线，只出现一次；DeepSeek 分支的占位同样带时间。自主消息的 p.s. 只在同一次醒来的第一行写一次，补「她自 2026-12-11 09:13 后没写、期间醒来 N 次」，事实来自当前会话的完整聊天日志而不是可见窗口，窗口滚动与追加新消息都不改写它；`gap_text` 的计数同步改为去重后的醒来次数。`time_ledger` 去掉每轮重算的 gap 叙述，只留当前时间与生活状态；她多久没回、当前消息的边界改由历史行时间戳、15 分钟分隔线和 p.s. 承担。`life.time_guidance` / `life.time_gap.proactive` / `autonomy.wake.rules` 改为给事实与判断权，不写行为闸门。无新模块、配置项、存储或裁剪规则，不改 UI 布局与 `chat.jsonl` 格式；提示词注册表说明同步。本单不改正式 `data/peter`。已在 veil-lab 之外的本地只读副本回放 18:43 请求的历史块：344 行、估算 +648 token（0.4 比率），系统通知前出现「about 28 minutes later」并带 `[2026-12-11 18:43]`，09:13 的 user 行带时间；活跃时段回放 +574 token。Peter 视角真实模型隔离验收已在 veil-lab run `ticket597-live-20261212T034654`（快照 r23、code_root 指向本单 worktree）用 deepseek 跑完 5 个场景，实花 ¥0.2318（授权上限 ¥3）：设置变更唤醒的事件块带「about 2 hours later」和 `[2026-12-12 04:10]`、DeepSeek 占位同时间；她离开后回来，Peter 第一句是当前时间、没有重播 09:13 的晚安；三次自主消息没回时他知道并选择不发；窗口裁到 4 轮后 p.s. 仍是「she had not written since 2026-12-11 09:13」。未合并、未部署。

> 选模与自主续跑修复（待合并、未部署）：关闭选模不保存、不重开，手机键盘避让，桌面高级参数对齐。续跑沿用原活动编号；确实无法发送不标完成。Windows 只捕捉指定窗口，替换旧取图后端，缺图时明确降级。
> 手机网页图标（待合并、未部署）：主屏幕图标与网页推送可共用本地角色图，不改变聊天头像或点通知的行为。

> 记忆维护闭环（本单，待合并、未部署）：新增按需 `profile_manifest` 和一次保存多条 `profile_edit`，关系、事实、成长聊天共用 manifest；Dream 关系写入走同一路径，事实/成长全段重写保留原路径。按 id 合并/退条一次提交；整理旧条目时继承原 `sources`，新增事实仍需自己的证据；回执给出前后字节与真实 freed 字节。Lan 桌面保存只把实际改动的段落记为她写的，不再冻结整段；关系、事实、成长、未完成事项里她写的内容先弹一次现有审批，等待期间不持写锁，批准后按内容指纹复核；有聊天证据的笔记作者仍是 Peter，不额外审批。未完成事项的 manifest 给当前全部 id/作者，已完成用 `ongoing_update` 的 list 读取；Dream payload 带 sources、不再截 16/10，新增/修改/合并都走实际写入，受保护条目跳过并继续。模型入口移除 `profile_append`/`profile_replace`。关闭经历草稿后不留正文；自主删除被拒后不复制记忆；跨栏重复的被否决段落不再占容量；正常记忆的历史不再被旧隐藏标志拦住。Peter 视角闭环测试见 `tests/test_peter_profile_maintenance.py`。

> 仓库维护中心（#597 已合并，正式网页和首次 CodeQL 周检已验证）：独立静态页 [yecays-ai.github.io/veil-agent](https://yecays-ai.github.io/veil-agent/)，GitHub Actions 官方 Pages 发布，复用现有体积与 CI 统计，展示生产/测试/文档口径、模块变化、搬运提示、巨无霸文件、历史周报和体检结果。Vulture（6 条生产发现，按上一次成功结果比较）与 Radon（D–F 函数，只排行和数量，不判断修复）；CodeQL 只接周检与手动运行，双语言待核实线索；Pyright、jscpd、pydeps、Bandit、Semgrep 不接入。普通 main push 只刷新体积，CI 历史与深扫每周/手动更新；数据只保存在 `maintenance-records`，不进入 Peter 运行时，不访问正式数据。

> 手机与桌面聊天外观（#595 已合并、已部署）：照片发出立即显示，多图成组，刷新可恢复，失败可重试；共用选模搜索、备用队列和参数滑杆，设置去掉多余说明。照片交互独立于聊天展示，无新配置、API 或数据迁移。


> 交付失败收口：聊天仅恢复当前对话还在的未解决消息；定时回复、自动续跑、撤回、过期审批与已结束的旧失败留在原记录，不重新推入聊天；日历读错、过期网页推送和已清理的录音按真实结果处理。未部署。
> iPhone 网页通知：手机设置可选择直接接收网页推送，覆盖普通回复、自主消息、已显示弹幕和弹窗、授权申请；点击回现有聊天或指定申请，网页推送替代 Bark。未部署，待 iPhone 真机确认。

> 贴纸与工作台（[#591](https://github.com/yecays-ai/veil-agent/pull/591)，未部署）：贴纸错包、错名或漏名时给实际可用选项，大包可继续查；主动叫停不记为故障，沙箱超时、磁盘超限及维护读取失败仍单独报错。

> 记忆卡理由与手机/电脑来源（[#592](https://github.com/yecays-ai/veil-agent/pull/592)，未部署）：记忆详情只读当前关联事件的真实理由，卡片已有理由优先；来源随聊天、历史、插话和自主醒来，未知不猜。删除三份退役文档；真机验收见 [ACCEPTANCE.md](docs/ACCEPTANCE.md)。

> 静默失败修复 B：重启恢复与交付收尾（[#590](https://github.com/yecays-ai/veil-agent/pull/590)，已合并、未部署）：重启后按 message-processing 尾部恢复未解决失败（只恢复对话尾部连续未解决项，不批量翻历史旧账）；自动续跑耗尽/取消、后台恢复检查失败给出一次准确失败结果，用户主动停止不重复提示；定时回复领取时同时写 message-processing，发送结束两处记录同步收尾，启动时静默修正旧 claimed 残留；待审批过期写入审批记录，不重新推到聊天或彼得的请求；服务重启后桌面自动重读连接地址，页面只重建聊天事件游标，保留输入中的草稿；定时回复触顶不阻断模型自动续跑；语音失败文案改为如实提示刷新/关窗会丢失；日历提醒读失败按天提示一次且保留原自动重试。


> 静默失败修复 A：用户可见事件与读取失败（#589 已合并，未部署）：聊天错误/通知删除按文案的静默丢弃，改为只按事件身份（request_id / 事件 id）去重；同一条连续提示仍聚合，但把次数显示出来。读取失败不再冒充“没有”：待审批列表、可操作软件列表、Brain 召回轮次、共同经历在非 2xx/异常时显示“没读到/重试”并保留旧数据；可操作软件记录读坏时不再用空对象覆盖原授权列表（读失败返回错误而不是 200 空列表）。设置变更通知写失败不再静默吞掉。审批与软件列表只应用最新读取；软件授权先落盘、后生效；召回坏日志明确返回读取失败，已显示内容保留。不新增模块、配置项、状态机或门禁。

> 互动工具（[#587](https://github.com/yecays-ai/veil-agent/pull/587)，待合并）：Lan 确认打印纸条、打开小游戏、预览 Lab 页面和新建桌面文件可以直接调用，不改实际权限。自主消息保留已成功打印的服务来源提示；有语音输出时在发消息工具的开头提示 voice: true，未配置则不显示该提示。
> G1 遗留 CSS 债收口（[#588](https://github.com/yecays-ai/veil-agent/pull/588)，待合并、未部署）：按 `desktop/chat.html` 实际加载顺序逐声明核对 8 个样式表的层叠关系，删除 845 条被后续同选择器声明真实覆盖的声明和 151 个整条失效规则（生产 CSS 229857→208101 字节，−9.47%；3137→3028 行；`!important` 316→298），不新增文件、不合并样式表。判定口径：同选择器同重要性、后加载声明在先前声明生效的全部媒体条件下真实覆盖，且 `@supports`/`@container` 不满足覆盖关系时不删；主题、断点、detached 窗口与动效差异保留。收口后聊天气泡外观归 `chat-theme.css` 的 `body .msg` 系列（`chat.css` 只留 align-self、基础 msg 背景，`desktop-redesign.css` 只留 `.msg.user`/`.msg.assistant` 的 max-width 差异），玻璃层只留 `glass.css` 中未被覆盖的贴纸胶囊与浮层规则，`#composer-footer` 的位置/间距归 `desktop-visual-system.css`、颜色与上边框归 `chat-theme.css`（后者负责压过玻璃层），`workspace-shell.css` 的壳层强覆盖保持不变。验证：桌面 97 项 node 契约测试与 47 项相关 Python 测试通过；无头 Chromium 对改前/改后 10 种状态（宽屏浅/深色、自定义壁纸与气泡、独立窗、手机窄屏浅/深色、加号贴纸盘、设置/记忆/活动页）比对计算样式、布局与整页像素均 0 差异；未做 Electron 真窗口与真机验证，留待部署后按原回归场景确认。原 #563 记录的「前端多样式表历史层叠与 `!important`」维护债务本单结清，剩余宽泛异常/过度防御分支、高复杂度函数及工单号测试归并仍留待后续。

> 看屏归因、向上依赖切层与召回尾巴（[#586](https://github.com/yecays-ai/veil-agent/pull/586)，待合并、未部署）：看屏把锁屏/安全桌面、受保护前台（UAC、密码管理器）和裸桌面记为「已降级」而不是「出错」，识别失败时只读一次 `GetForegroundWindow→PID→进程名` 兜底；`windows_list`/`windows_foreground` 发现超时收到 2s，`windows_observe` 拆成发现 2s + 观察 6s；核实历史 `peek_screen` 471 条「进行中」全部有同 `call_id` 收尾行，没有漏写 `finally`。切断 9 处向上依赖：新增叶子 `veil/core/facts.py`，`SIDE_EFFECT_TOOLS`/`READ_ONLY_TOOLS` 归 `veil/tools/tool_access.py`、`origin_note` 归 `veil/tools/tool_groups.py`，`veil/core/budget.py` 的 workbench 预算审批改回调注入，调用方直连共享实现；工作台仍走原来的预算审批，不增新开关。召回判官单次超时 6s→2.5s：判官 model_seconds p90 1.55s / p99 3.28s；改后合计 p99 4.35→3.73s、注入轮次 43.5% 仍 ≥40%，但合计 p90 仍 2.12s，未达工单 p90≤1.5s 目标，留待 3 天复测；未新增并行/开关/重试。

> 模型设置不再要求手动确认工具能力，所选线路直接收到原工具请求，备用顺序及每次请求最多三条线路不变；自主活动和瞄一眼期间遇到正在输入，已生成的文字与贴纸等结束输入后按顺序送入原聊天，不重跑模型。额外自主次数申请只复用同一张待处理卡，处理结束后可以再申请；每次仍需用户单独批准。

> 手机与电脑共用页面：为已配对的手机补齐档案、Brain、指令、诊断、账本、自主控制和已安装 MCP 的开关，手机也可打开花园、GitHub、小红书及乌有乡只读旅程，共用桌面原有数据与保存路径，不改手机布局。Windows 程序安装、供应商接线和本机维护入口仍限桌面。

> 清理 Ombre 与 `.md` vault 遗留分支（本单，待合并、未部署）：移除 `memory_agent.py` 中的 legacy 假后端参数/路由、`mcp_stage`/`safe_error_stage`、`DEGRADED_NOTICE`、`ombre:result-ids` 解析及 `state.jsonl` 旧 `pending_writes` 迁移兼容（并修复 `embedder()` 为 `None` 时 `search_candidates` 先预约再报错记账的问题）；移除 `memory_native.py` 中扫描 `.md` vault 文件系统的死分支、`OMBRE_TOOLS`/`ombre_tool_for_model` 及 `has_write_authority` 分叉；移除 `brain_authority.py` 非权威计费分支、`brain_retrieval.py` 中的 `ID_BLOCK` 与 `backend=ombre` 切换、`recall_relevance.py` 中已废弃的 `embeddings.db` 读取器（`all_vectors`/`decode_vector`），以及 `event_memory.py`/`experience_memory.py` 中的 Ombre 兼容胶水。保持 `hold`/`breath_search`/`trace`/`memory_*` 对外契约与历史账本/诊断键不变；将受影响的记忆与召回测试全部迁移到真实 `BrainAuthority`/SQLite 夹具。净减少 927 行代码（`veil/` -445，`tests/` -482），未触碰正式 `data/peter/memory/`。

> 记忆与 P7 遗留清理（[#578](https://github.com/yecays-ai/veil-agent/pull/578)，已合入 main、未部署）：删除全仓库零调用的 `tag_governance.py`；干净退役 P7 的 `experience_feedback.py` 与 `p7_console.py`，同步移除 HTTP 入口、桌面反馈账本/来源演化交互、巩固反馈批次与状态同步、备份恢复中的反馈净化计划和离线 CLI；旧备份与旧角色目录里的 `experience-feedback.jsonl` 仍作为普通文件原样保留、合并和恢复，但不再有任何运行时读写。删除已失效且只写 `valence`/`arousal`/`meaning_vector` 的 `BrainImport`，导出 vault 不再写全空的 `meaning_embedding`；现有 `brain.db` 的表和列保持原样，不做删表或迁移。召回元数据、Dream 锚点选择和 H-3 体检不再查询冻结的 `relations` 表，召回相关性、经历串联与孤立记录检查由现有事件、来源、引述和 sidecar 关联承担。

> Dream 锚点、旧事件结案与经历积压（[#572](https://github.com/yecays-ai/veil-agent/pull/572)）：请求裁剪前优先保留少量旧锚点，在既有预算内轮转长期未活跃的 open 事件；久没提只影响入选。结案要求可核实的用户结束原话，提交前事件若有更新就不关闭；没有证据的历史任务仍可续接其它操作。growth/relationship 临近上限时优先整合，关系条目保留原文供原地修订，不绕开手改锁或增加分区容量。经历恢复先核对仍可见的来源，能补则补，无法核实的草稿在原账本归档留档；锁定草稿延后复试，不再堵住其他草稿。只用隔离样本验证，未合并、未部署。

> 梦境写入拆分（#599 待合并、未部署）：事实、成长整段重写走专用入口，旧通用候选及已停用的认知增改入口移除；Lan 段落保护、容量判断及续跑记录不变。历史页从已有关系档案显示修订与合并前后的正文，不扩大梦境日志内容。

> 关系底座完整呈现与记忆分区满格指引（[#568](https://github.com/yecays-ai/veil-agent/pull/568)）：`relationship_base` 默认呈现上限从 480 字符提高到 1700 字符，与 relationship 分区 1500 UTF-8 bytes 的存储上限对齐（渲染字符数不超过其 UTF-8 字节数，余量覆盖 uncertain 前缀与分隔符），已确认的 5 条关系共识从每轮只选中 2 条、其余 3 条因 `space` 整条丢弃，变为 5 条完整进入稳定前缀；仍是小块 cached prefix，不提高分区存储上限、不新增配置项。`profile_append` / `profile_replace` / `ongoing_update` 成功回执在分区剩余不超过 300 bytes 时提示原地合并或改写（facts/growth/relationship 用 `profile_replace`，ongoing 用 `ongoing_update` 完成或缩短）；拒写回执给出当前与写入后字节数并统一写明 UTF-8 bytes，工具说明与角色配置注释同步。保留用户手改锁、跨区否决、证据优先级和 facts/growth/relationship/ongoing 四区独立预算（合计 7200B 不变；growth 上限本轮前已由 2000B 调到 3000B，继续上调只会把撞墙位置后移并增加每轮 cached-prefix token，本单不调整；确实要更长关系共识时可显式改 `[profile]` 的 `section_budgets`，按 token 成本另议）。本机只读核对：最近 200 轮召回诊断中 195 轮 relationship_base 为 selected=2 / active=5，全部 reason=space 且无 item_cap/duplicate；修复后同一份记忆副本渲染 5/5、dropped_total=0。最近 14 天写工具 46 次中 15 次被拒，其中 12 次因分区写满（growth 5 / relationship 4 / facts 3），其余为 old_text 不匹配或缺 id。待合并、未部署。

> 聊天气泡：英文原文下方可显示简中译文；回复中输入区为空时发送键切换为停止；有草稿则可继续发，头像旁的三点回复气泡边保留停止入口。翻译开关在设置的「外观」中，默认关闭且按设备记住；须开启开关并在本机 .env 显式配置 VEIL_TRANSLATION_SILICONFLOW_KEY 才会调用硅基流动 Hunyuan-MT-7B，仅发送当前气泡文字（支持拉丁字母文本和中英混写），不发送记忆、上下文或附件，不改原历史，混有链接、代码的英文仍可翻译，保留链接和代码原文，翻译不可用时会在该条下方说明；直接调用已配置的翻译接口，不抓取价格网页，保留 VEIL 全局日/月预算校验，不换模型、不走付费兜底。已配置手机入口时，网关仅需放行同一个已认证的 POST /api/chat/translate。未部署。

> 召回同步等待定向优化（[PR #569](https://github.com/yecays-ai/veil-agent/pull/569)，待合并、未部署）：按本机 `data/peter/recall-diagnostics.jsonl` 最近 185 轮排查，回复前最长的两段同步等待来自两次独立 HTTPS 调用的**冷连接握手**，不是候选池或提示词体积（判官 prompt_tokens 与 model_seconds 相关系数仅 0.09）。本机实测 `api.siliconflow.cn` 新建连接 1.33–1.79s、复用连接 0.40–0.41s；`api.deepseek.com` 新建连接 0.80–1.16s、复用连接 0.44–0.52s；两家服务端都保留空闲连接 ≥120s，而 httpx 默认 5s 就丢弃，所以每轮都要重新握手。改法：embedding 与判官后台模型客户端改用 90s keep-alive 连接池；对话活跃期由判官守护线程每 40s 发一次免费 `GET /models` 保活，连续 10 分钟没有召回自动停止；判官连接在 embedding 等待期间并行预热；embedding 提前到事件账本读取之前启动，Brain 本地索引重建挪到 embedding 等待期间完成。不按字数跳过召回、判官返回 none 不强行回填、短问句照常召回的既有规则不变；判官提示词与候选池未动。离线回归：`test_recall*` 216 项与新增 4 项连接保活测试通过，正式 `data/peter` 只读未改。待合并、未部署。

> 运行记录定向修复与花园分组/醒来存在感知：归一化 MCP 工具可空 `anyOf`/`oneOf` Schema（修复 Vertex/Gemini 缺失 `type` 拒单）；消除 `model_routing` 全失败时 `provider-errors.jsonl` 双重写入；`_run_workbench` 改用实例 `cfg.root/.env` 与工具 `workspace`；收敛自主活动防重放（已知只读 MCP 查询纳入 `tool_access` `'r'`，正常结束但个别工具报错的上一轮不再误当中断锁死下一轮）；`windows_foreground` 在仅 VEIL 可见时给出准确说明且工具日志不再重复拼接同一报错；`diagnostics.service_info` 支持浮点 `started_at` 与 git worktree 元数据；`investigation_checkpoint` 不再把超 48 小时过期调查证据带入新 `work`；拆出 `garden_games` 使 `garden_more` 回到工具预算内；自主醒来复用共享 `IdleClock`、锁屏状态与最近消息来源注入一行客观电脑动静事实。待合并、未部署。

> 第五阶段 G1 最终收口单（[#563](https://github.com/yecays-ai/veil-agent/pull/563)）：`update-main.cmd` 复用 `veil.system.backup_restore pre-update` 在更新前冷备份（不加 `--skip-backup`，备份失败或有本地数据但缺少 `.venv` 时直接停在原版本）；补齐 `brain_backup.py` 缺失的 `Any` 导入，删除全仓零调用的 `load_vectors()` 及经核实非公开导出、无副作用的 27 处未用 import；从 `requirements.txt` 移除未直接导入的 `numpy`（`requirements.lock.txt` 与安装流程不变），清理 `requirements.fetch.lock.txt` 过时 Ombre 注释；清理桌面与后端过时的「短期便签」「灰度」文案；保留工具别名等现有产品能力与历史 `veil.md`。**剩余维护债务（本轮未处理、不标为已完成）**：前端多样式表历史层叠与 `!important`、剩余宽泛异常与过度防御分支、部分高复杂度函数（如 `windows_interaction._invoke`、`executor_opencode.run`、`brain_health.run_health_scan`）及工单号测试归并，后续按需在常规维护中处理。已合入 main。

> 第五阶段 G1/G5（[#560](https://github.com/yecays-ai/veil-agent/pull/560)、[#561](https://github.com/yecays-ai/veil-agent/pull/561)、[#562](https://github.com/yecays-ai/veil-agent/pull/562)）：合入大脑与记忆内核、桌面入口与样式、系统底座与运行时三单收口；收敛请求快照脱敏、HTTP 令牌读取、冷恢复校验及系统内部重复逻辑，保留既有巡检线程、冷恢复锁、隔离验收精确提交、Electron 权限表与 CI 提示词检查器。已合入 main，未部署。

> 清理看屏误拦、桌面交互/文件死锁、MCP 开关打架与反人类 UI 交互（[#559](https://github.com/yecays-ai/veil-agent/pull/559)）：解除瞄一眼对全局自主活动总开关的绑定；普通聊天开放浏览器截图并收紧 `SENSITIVE_LABEL` 整窗误伤（保留 `IsPassword`、密码管理器与银行/收银台/付款确认拦截）；桌面文件补齐常见文本/数据/图片读取并解除用户改写后 `_own_file()` 死锁，收窄 `_SENSITIVE_NAME`/`_SENSITIVE_EXTENSIONS`；允许搜索框输入与已批准软件常规打字；收口 `mcp-services.json` 迁移开关并改小红书失败为短冷却自动恢复；修正记忆删除文案、解除手动巩固前置锁、同步体检调度器互斥、取消长任务完成强制弹窗、默认展开设置页「模型」「外观」并移除 `brain-layer-switches.json` 脑裂兜底。复审核实并保留截图隐私、文件身份与大小上限、旧应用授权、MCP 总开关；Lan 的长期任务完成以手动确认记录，角色仍需依据。已合入 main，未部署。

> 合并减法收口（[#558](https://github.com/yecays-ai/veil-agent/pull/558)）：退场旧经验注入（`experience_provider`）、记忆权重（`memory_weights` 及活跃度派生表/迁移/回填）、`profile_notes` 与 `event_migration`；桌面侧栏三分组与 `#activity-view` 静态声明归位 `chat.html`，退场 `workspace-inventory`；工作检查点并入 `investigation_checkpoint`（新建调查任务保留未关闭的 `work` 字段），`brain_backup` 恢复改为从备份回填当前健康 `brain.db` 并对 `sidecar_events`/`write_journal`/`event_sources` 统一过滤永久删除墓碑，`budget._totals_full()` 收敛至 `LedgerTotals()`，`config_registry` 改为只读投影，退场自动生成维护文档。已合入 main，未部署。

> 桌面按钮收尾与 G3 第 7 项（[#556](https://github.com/yecays-ai/veil-agent/pull/556)）：成长和习得认知在认知页直接编辑，移除旧档案编辑副本；关系纠正原处保存。分离窗口的跨页跳转保留记忆、事件和请求编号；诊断快照、审批通知及 CSS 重载已接回实际入口。自主活动工具摘要与返回聊天摘要复用 `autonomy_tool_refs()`（及 `autonomy_tool_evidence()`），保留合规的 `tool_target`、`result_id` 与 `canonical_tool`；无编号旧记录照常显示，结果未知操作不标为成功，私密查询与正文仍不带回聊天。已合入 main，未部署。

> G2-03：经历反馈永久删除的桌面回执保留目标 ID，已删除记录不能从恢复按钮撤销。离线备份命令按 ID 清点，分别确认替换净化代次和不可逆清除原件。隔离测试覆盖冷备份、Brain bundle、临时副本和中断接续；正式数据的读取和清除仍待逐项授权。

> G2-02：接入模型自主选模、有限重试、授权候选故障切换与全候选不可用续跑（`veil/core/model_routing.py`、`veil/core/model_settings.py`、`veil/chat/tool_turn.py`）。限流、超时、暂时不可用按共享尝试和等待上限做有限重试，认证/权限与本地状态错误不盲重试，冷却状态跨重启落盘且不做付费探测。`model_routing` 工具（归 `self` 分组）可查当前及实际模型/渠道、授权候选、能力、近期故障、冷却、延迟与费用，并做本轮临时切换而不改长期默认；派发前复核账本可核实性、显式授权（有 Key 不等于有授权）、工具/图片兼容（未知能力不当作支持）、必要上下文与预算。切换在原步骤续跑并保留人设、记忆、输入与工具回执，已成功和结果未知工具不因换模型重放；每次派发独立预留、结算和记录，费用不明保留占用。全候选不可用时保存原任务、已完成结果、费用与失败原因，仅临时故障自动续接；缺配置或权限不空转、不刷聊天错误。已确认送达的瞄一眼弹幕和消息没有明确要求继续时直接结束，瞄一眼不隔时重放。用户取消或授权撤销即停止。手机和电脑模型页可按勾选顺序授权备用，电脑的模型编辑可确认工具支持。主动发图和已开启的瞄一眼直接把新图交给当前模型，不让旧「仅文字」配置拦截；接口明确拒图时不偷偷去图或换线路，模型设置也不再要求手选文字/图片。用户选定的主线路不被过期工具能力标记挡路，自动候选仍复核能力与授权；撤掉重复的出站长度预检，保留路由的最终检查。受批准窗口可按需重新截图，不绕过隐私保护。已通过隔离假供应商真实调用链及 408 项核心回归；已合入 #554，未部署。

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

> 第五阶段 G1/G5 · [#529](https://github.com/yecays-ai/veil-agent/pull/529)：每日自主预算与唤醒次数可改。按剩余额度（扣支出和预留）÷ 剩余次数分配，闹钟和自然醒共用同一本账。预算页只提交改过的值。工作台保留自己的单次上限，醒来期间的经历整理仍受自己的日上限约束；保留全程序硬预算、工具步数和瞄一眼独立限制。自主活动不再按整轮 15 分钟截停；已发送的普通消息会在下一模型步骤插入，Peter 可立即回、稍后回或静默后继续。验证见 PR。

> 第五阶段 G1/G5：事件新增、改写与待提交恢复共用 Brain 写事务，去掉旧投影写入。提交时核对事件版本；旧修订只补记已落盘结果，不重放过时稿。历史账本、来源、手改与锁保护保留。

> 第五阶段 G1：清掉未被运行时调用的旧追问匹配器、两个已失效的召回参数和两份退役联想提示词。现行召回、去重及历史读取不变。

> 第五阶段 G1/G5：[#527](https://github.com/yecays-ai/veil-agent/pull/527) 收拢记忆读取；[#528](https://github.com/yecays-ai/veil-agent/pull/528) 只保留新版档案库与事件页，移除旧页和专用接口，沿用现有记忆写入、版本、锁与恢复。验证与 CI 见 PR。

> 第五阶段 G1：移除已结案的 P7 验收、P3-4 一次性维护及 Ombre 旧布局清理脚本和对应专测。历史报告与正常备份、恢复入口保留；不改变 Peter 的运行行为。

## 现有基础

- 记忆专项已合到 [#521](https://github.com/yecays-ai/veil-agent/pull/521)。Dream、认知写入、自然召回和主动回查的设计见[记忆专项总案](docs/phase4-memory-plan.md)。
- 开发者设置、诊断和更新走现有桌面入口。正式运行版本和体验验收不要从历史施工记录推断，验收操作放在 [ACCEPTANCE.md](docs/ACCEPTANCE.md)。

## 历史状态记录

[旧施工记录与验证证据](https://github.com/yecays-ai/veil-agent/blob/883d378f0d643b76a69f1a6b9b6800e3aab215b2/STATUS.md)保留在原版。标为“待 PR”或“下一单”的旧记录不再作为当前计划。
