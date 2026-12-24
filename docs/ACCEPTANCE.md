# 当前待验收清单

## 已核对与仍待验

- [ ] **虚拟钱包（#692 已部署）**：正式安装后由 Lan 核对手机及桌面奖励/支出/罚款、负余额、储蓄目标、流水、聊天通知、角色读取余额及自主使用钱包工具；历史首笔金额需单独确认录入；不与真实支付、账本自动联动。已部署版本包含点小票修改、删除、返回和负余额储蓄差额，手机贴纸与键盘同高（隔离 Chromium 390/430px 通过），打印热修收口；真机待验，正式用户体验尚未完整签收。 同单浏览器普通点击不再按标签白名单；已用隔离 Chromium 验任意文字控件、扫码与银行卡付款区别。Lan 真机新版淘宝下单至二维码链路待验，不以合成页面代替。
- [ ] **共同账本 #695 已部署**：本地隔离 HTTP 测试覆盖成员归属、整数分收支、指定账户联动、手动校准、账户删除保留旧标签并解除历史账户 ID 关联，重建不继承旧扣款、导入预览与冲突拒绝、真实/虚拟账本边界、双向聊天转账稳定收据投影及默认支付宝余额联动和模型工具代记。前端共用既有 desktop/mobile 入口与授权链，API 消耗与预算仍来自原账本；无真实支付，正式手机 HTTPS/账本 API 200；Lan 已签收隔离 iPhone 账本预览（全屏、返回、底部安全区同色），正式使用的 Safari 输入、卡片翻转和 API 页面反馈在本地候选收尾，Lan 已在隔离 iPhone 预览确认翻转修复；其他手机真实使用反馈及正式部署后体验仍待核对。

- [x] **#690 部署核验（2026-12-23）**：78db8422 正式 Peter ready，桌面关键文件与源码一致，管理员运行及打印热修保留，手机 HTTPS 200 且新版语音 JS 校验通过。12:05 正式重听记账与 Lan 手机可见回执已确认；双方中文统一文案与取消语音条重复回执已随 #691 部署，双击待真机签收。

- [ ] **前端工作区收敛（#691，已部署，体验待验）**：部署后在 iPhone/桌面从记忆「关联事件」进入并切换目标，核对事件/召回仍选对、列表不重复；六页导航/返回、编辑与未保存提示、弹窗 Esc/外点/焦点、脱窗复制和原有背景/通知体验不变；Peter 重听与查看转写仅在互动通知显示，原语音条不附加回执。隔离双尺寸浏览器、101 项 Node 和完整 Electron smoke 已验；CSS 四窗口32状态、事件时间线三尺寸与合成录音上传发送通过；设置首帧不透明、工作区返回已有内容保留、同页无目标零额外列表请求、失效目标不冒充及预算草稿保留均通过；不代替真机签收。

- [x] **#682 部署核验**：桌面窗口有响应、后端就绪、手机 HTTPS 返回的新资源与本机一致，打印热修保留。版本和备份见 [STATUS.md](../STATUS.md)。这不等于 iPhone 真机、实际模型或记忆连续性签收。

- [ ] **#680 聊天与前台通知**：用 iPhone 真机在聊天页接收普通回复，再切后台收一条新消息，核对「页内已看到不重复横幅、后台实际收到通知」。对照桌面输入等待、图片后补字和重开后的时间线。
- [ ] **#681 记忆连续性与 #682 Dream**：随日常使用观察召回、事件当前正文、经历整理与失败恢复。损坏输入、主动停止且不进入失败退避已在隔离环境验证，不破坏正式库来重演；正式长期表现仍待复检。Dream 无新材料、主动停止和可诊断故障应仍有区别。

- [x] **实体打印**：Lan 确认打印机实际出纸，已收到成品（2026-12-22 回执）。
- [ ] 普通聊天不先展开即可用原常驻的窥屏、弹幕、Lab 入口和打印预览/提交；该项核入口，不重复验出纸。

- [ ] **角色收藏回顾**：角色收藏一条新消息，换几轮话题后请他回看自己的收藏。只显示他的收藏，并可按原消息引用读回全文；Lan 自己收藏的消息不混入。手机聊天页用顶部「收藏」筛选已加载消息：星星是 Lan 收藏、爱心是角色收藏，轻点气泡仍可收藏或取消。

- [ ] **手机 MCP、重复待办与报告复制**：手机只显示可执行的 MCP 开关；切换生活页日期，重复待办计入对应日的统计；阻止剪贴板写入时复制提示失败。

- [ ] **S4 候选发布验收**：隔离 Windows 已验证现行 SQLite 布局冷备恢复及逐文件校验、撤销替换、损坏清单、恢复中断和回滚失败；原安全副本保留，半恢复目录阻止启动。WAL 中永久删除后恢复较早快照不会让正文或事件复活，删除标记损坏在替换前拒绝。已验证退休的经历反馈和小红书侧车不恢复，普通工作区文件仍保留。桌面与手机视口记忆、诊断和维护回执通过，旧诊断链接、人工接手和人工核实不再路由；真正未知仍阻止重放。额外聊天发送测试在基线与候选同样失败，不计为通过。授权更新后核对自动冷备、后端变化不重打包、桌面变化正常换包；正式安装包与 iPhone 待现场确认。

## S3 模型底座与媒体链 · 待真机确认

- [ ] **模型协议与路由**：桌面与手机分别添加/切换 OpenAI 兼容和 Gemini 原生模型，核对重启后保留；声明了图片、WAV、PDF、视频等输入能力时，实际请求按声明路由（原生音频不走转写、视频/PDF 只走支持线路，YouTube 链接投影为 fileUri）。未声明的能力应明确拒绝或转写，不静默省略。生图模型只用于“生图模型”用途，未配置时 `generate_image` 不出现。
- [ ] **多模态输入与语音**：桌面发图后补字、WAV 录音、PDF、MP4/WebM/MOV 视频以及 YouTube 链接各走一次真实模型；核对媒体 token 预估不会在投影后下降、费用预留在发送前生效、失败不会按成功结算。微信风录音条可取消/提交、达到 120 秒自动提交、失败语音保留重试和删除；手机同样可用，较大的视频文件不再被手机网关拒绝。
- [ ] **生图与脸部参考**：配置生图模型后，Peter 从 `self` 工具组展开 `generate_image`，仅在 `include_self_reference=true` 时带上已保存的脸部参考与描述；不开启时不发参考图；生成图能作为 capture 发送并被下一轮看见。桌面和手机都能保存、替换、移除脸部参考，参考图上传不再受旧 200 KB JSON 上限拦截；保存/移除后刷新仍在。
- [ ] **外观与模型设置**：模型页按中转站分组、预设芯片、滑块与新录音条在桌面和手机布局可用；模型选择器搜索过滤时不推移关闭按钮，结果区可滚动；无 noUiSlider 残留。旧 `output_limits` 页面入口已移除，正式实例的旧值仍在后端生效，不会自动清空。

## 原生能力替换 · 待真机确认

- [x] **#684 正式部署核验（2026-12-22）**：主线 f4bbdb3d、桌面包已更新；冷备 4,368 文件校验通过，正式后端就绪且为高完整性进程，手机 HTTPS 页面 200、从网关读到新版状态：Chrome 21/21、GitHub 91/91、QQ 5、打印 4、Nowhere 28 已连接。实际打印机私有预览通过（未提交打印）；两处本地打印热修保留。以下仍按 Lan 真实操作结果逐项签收，不以连接或隔离夹具代替。
- [ ] **#684 Lan 真机桌面操作（15:55–15:57）**：网易云实际暂停成功，但耗时约 2 分钟、13 次工具调用；首次视觉参数被拒，第二次目标重复核验失败，第三次普通点按仍弹审批卡。不算体验验收通过；后续由独立原生交互修复单收口，修复后需再次由 Lan 实际验证。淘宝真实加入购物车仍触发审批（Lan 16:01 报告）；按实际购物体验待独立原生交互修复单验证。 本地修复候选：后台截图提示先激活再观察，普通点击减少重复整树扫描；隔离浏览器验证明确加购无需审批、结账与发送仍审批；原生 GitHub 自有分支提交及开 PR 无须审批，合并仍由 Lan 决定。候选综合回归通过；独立复查后进一步实测标准 stdio 分页第 64 个工具经聊天目录选择并实际调用，超预算普通插件与 GitHub 共享按需目录。快橙无标题窗口已通过真机只读观察（38 个控件，原生连接可定位，未改网络），普通已发现应用启动及主人聊天操作不依赖宿主命令授权。正式网易云耗时与淘宝具体按钮待再次真机签收。

- [ ] **视觉点击普通动作直接执行（已部署，部分验收）**：用高完整性 VEIL 后端真实操作网易云，`windows_manage activate` → `windows_observe` → `windows_control_action visual_click` 三步完成播放、暂停各一次，未弹授权卡，播放/暂停图标实际切换；普通点击的 `target changed` 不再因控件名称或悬停后的截图边界变化触发；有审批的点击仍核对批准时的目标。自主活动、多显示器与图片原点未在这次真机验证。 2026-12-23：#689 已合并部署（806e0777），Lan 已从正式 Peter 确认播放成功；通用双击仍为本地候选，尚未真机签收。
- [ ] **Chrome 通用底座**：Windows 临时 Chrome 已验证 VEIL 枚举全部 21 项；完整关闭后，宿主启动同一配置，无需再次配对或选签即可新开测试商店、沿用测试登录态并截图。Lan 的真实 Chrome 已配对，实测列出全部标签、MCP 重启自动重连、免选签新开已登录淘宝并搜索、读取商品详情和截图。拒绝与 Stop 前尚未发出的写操作不会触发；断开与重连不关闭用户标签。实机淘宝与小红书搜索框输入/搜索、真实淘宝规格坐标选择均零次审批，选中状态确实改变；真实 Chrome 的本地商城夹具中，加购物车直接执行，付款、发布各一次审批且拒绝未执行。未修改正式淘宝购物车。电脑搬家后的 Chrome 已验证解析真实路径并复用；本机真实 Chrome 假商城再验拒绝、页面变更后不执行及批准一次。进一步隔离 Chromium 验证关联正文、主题、收件人及可核对金额进卡；正文待批变化后点击或 Enter 均未派发；无法识别的字段明确提示，普通规格、加购无额外请求。已部署并验证正式连接，未从正式 Peter 验收整条链路；真实 Chrome 完全关闭后自动启动仍待签收。
- [ ] **通用桌面控制**：真实 Windows 已验证商店版网易云发现、原生激活、恢复和截图；普通音乐窗夹具搜索、播放、选择和滚动通过。较早本地候选通过本机标准 Python 高完整性运行，真实网易云选歌、播放及进度推进均验证；最新候选通过普通播放、搜索、导航、选择坐标夹具，未重复操作真实播放器；正式 Peter 已使用高完整性入口部署，聊天/自主活动实际操作尚待签收。 2026-12-24 本地候选修复旧已批准软件输入升级与自定义 UIA 选择，正式网易云输入歌名、QQ 后续唤醒未读读取、图片附言及转账/礼物详情待 Lan 实际签收。
- [ ] **GitHub 官方 MCP**：在实例 `.env` 配置 `GITHUB_PERSONAL_ACCESS_TOKEN`（也兼容 `GH_TOKEN` / `GITHUB_TOKEN`，会由程序改名为官方服务要求的变量）。确认 Peter 可读取授权账号、私库文件、Issue、PR、提交与 Actions；写入 Issue/评论、PR、分支/文件、Actions 触发前弹审批卡，卡上能看清站点/账号、仓库、动作和实际内容；拒绝与 Stop 不发出；普通聊天批准后只执行该次并读回回执。受管 GitHub/Chrome 真自主写入复用既有实时审批；隔离自主轮与手机 HTTP 卡已验证批准后执行一次、拒绝/Stop/超时/前台输入均不发出。其他既有延迟提醒不变；没有跨轮自动重放，正式 Peter 尚待验收。已用一次性私有测试仓直调官方工具验证读写与清理；独立验收已用真实 MCPServices + 官方 GitHub MCP + 真实审批回调验证：读直跑、拒绝不发出、批准后发出并读回、审批文案含账号/仓库/动作/内容；本地复查已按需选 1–3 项、预算内注入，91/91 目录可达；审批 UI 卡渲染、真实模型调用与正式仓库写入未验。
- [ ] **小红书通用浏览**：Lan 的已登录 Chrome 实测信息流、搜索、个人入口、笔记正文、评论和截图；页面已显示的原图经现有宿主读取 HTTP 200 并验真。可用现有宿主将原图保存到 Lab、通过已有文件入口分享，或以截图的 `capture_ref` 分享；未实测写入正式 Lab 或发给 Lan。已删除旧专用侧车，不删除旧登录数据。发布、评论等外部写入未实测，仍须审批；待正式 Peter 从聊天与自主入口验收。
- [ ] **Lab 回归**：普通聊天中写脚本 → 宿主 `run_command` → 产物可打开、退出码正确、后台任务与 Stop 管住进程树；Lab 预览与小游戏照常；工具清单不再出现 `run_lab_python` / `tinker_in_lab`。

## Brain · 归档事件与整理提醒

- [ ] **正式部署后观察**：新巡检把仍在归档的待重整项目列为说明，后台不再反复发起空整理；既有归档与历史故障不变。经历整理已有成功检查点的旧告警随下一次维护观察退场，新故障仍显示。归档与恢复路径已在隔离库验证，不为验收修改正式记忆。

## 聊天与工具减法 · 待真机确认

- 同时打开手机和桌面，验证媒体、游戏和普通请求各自的凭据，检查卡片或贴纸跟多段文字时的顺序与心笺。
- Windows 隔离桌面读取同名图标，移动后再读取并恢复。自动排列时应拒绝移动。
- 在旧库副本启动，检查待删记忆隐藏、撤销后可召回和重启后仍然一致。

- 桌面发图后补字，手机同步并重开，检查顺序、重复气泡、已读和心笺可见范围。QQ 回复只出现一次。
- 长对话跨摘要窗口再用带图工具，确认最近对话、图片和心境延续。重生成不带入旧回复。
- 热启停 MCP，在同任务查看宿主与并行分身的结果，确认其他任务不能领取权限。
- 在隔离角色编辑后让角色重写记忆，检查来源和编辑标志。失败后重开不留半条写入。

## QQ · 三端与自主社交

以下是需要合法实机接口另外核实的项目，不是已通过的产品验收。隔离协议端的结果仅说明 VEIL 能正确处理相应消息和回执。[腾讯官方机器人 SDK](https://github.com/tencent-connect/botpy) 证明的是已注册机器人可以与用户单聊、发送媒体，不证明个人小号具有相同身份、好友管理、资料或空间权限。没有经授权的接口时，这些项目保持缺口，不教用户绕过登录或平台限制。

- [x] **QQ 基本功能已签收**：正式小号已绑定；Lan 已确认真实 QQ 私聊在 iPhone 同步、Peter 向朋友发消息、发布说说。其中三条图文说说曾另行核实。
- [ ] **三端私聊扩展回归（不挡基本功能签收）**：需要时核对切端、补话及延后回复的位置，图片、表情、多图、主动私聊和撤回在各端的一致性，以及好友私聊不唤醒、不进主人主聊。协议接受不是送达或已读。
- [ ] **空间与资料扩展回归（发说说已签收）**：用双方愿意参与的账号核实看图、评论/回复、赞/取消、删除自己的测试说说与实际人群范围（没有本地设置时不覆盖协议端默认，不新增审批）、资料与好友申请。OneBot v11 的 `set_friend_add_request` 是处理收到的申请，不是主动发起；未确认协议公开支持的主动加好友，不用假成功替代。
- [ ] **角色与恢复**：另一个角色看不到本角色的账号或 QQ 私聊记录。主人原文走原有聊天/Brain。社交记录保存在 `data/<role>/qq-social.jsonl`，工具的 `ref` 可存进同一 Brain 的记忆并用 QQ 的 `browse(source)` 精确读回。在关闭服务后可从本机删除该角色的社交原文；附件仍归现有媒体库。停机期间没有协议事件的消息不保证补收。隔离验证与真机、部署、Lan 签收分别记录。


隔离已验证：自主活动从好友动态流发现帖子、补读详情拿到图片，模型请求收到真实图片字节，再评论、回复及发表一条图文，均使用本机协议替身。经实际自主入口三次唤醒、两次重启，从 QQ 好友消息保存一条现有 Brain 记忆，按昵称检索同一条，更新后仍可回查 QQ 原文与旧版本。测试模型按脚本选择工具，不代表正式 Peter 会每次保存记忆。主人好友申请已验证可从未读看到并处理；主人普通私聊仍只进主时间线。

在同一轮「看评论 → 回复评论」复用刚读到的评论身份，测试中空间详情查询从两次减为一次；不保存长期评论缓存。QQ 关掉或解绑后，已排队但未开始的 QQ 文本和命令不再进入模型或执行，桌面/手机和已保存历史不受影响。

收尾：聊天核心通过既有 MCP 注册的投递接口取路由，不读 QQ 账号/协议/账本；QQ 图片沿用聊天 5 MB 上限，表情包仍为 2 MB；慢图处理与事件读取分开。自主 QQ 主人私聊保留自主轮及工具调用 ID，下轮可见主动行为；好友收发仍不进入主聊。模拟 10 万条热索引（不含网络、磁盘、首次建索引）：待处理检查 3.90 → 0.002 ms、近期好友记录 7.38 → 0.009 ms、回复路由 4.29 → 0.001 ms、未确认回执 50.17 → 0.001 ms；空间远端请求耗时未实测改善，协议操作独立 debug 耗时可定位。

针对上述已发布的三条图文说说，用修正版只读检查，三张图片均能从 QQ CDN 用 HTTPS 取回，未重发。朋友动态和评论仍需单独真机验收；真实好友动态请求曾约 21 秒，也曾超时。删除自己的说说已在隔离协议端验证，未动正式帖子。回执分类已用 Windows 本机协议替身验证：浏览详情超时记为读失败，连接未建立及远端明确拒绝不记为未知；已发写请求缺少回执仍不重发，重复读取明确失败的同一回执也不会变为未知。

按 [QQ 联调配置](../HANDOFF.md#qq-小号联调与验收) 启动独立实例后，用两边同意参加的测试号走一次：

1. Lan 从 QQ 发一段文本和两张不同图片，Peter 回 QQ；再从 iPhone 补一句、电脑回看。核对三端来源、顺序、图片和表情包，并确认电脑端原生主动消息没有顺带发进 QQ。
2. 另一个测试号发一条带图空间动态。Peter 从自主活动刷好友动态，打开实际图片，按图评论，再回复一条测试评论；核对真实 QQ 可见结果。Peter 再发一张自制测试图及一句话，用测试号检查图文均到、可见范围符合设置。
3. 测试好友发私聊；Peter 从 QQ 私聊未读里看到消息，按需回复，不唤起主人聊天。用 Lan 的绑定号发一条好友申请（尚未互加时），检查 QQ 未读里能看到和处理，普通私聊仍只进主聊天。
4. 关闭 MCP，再从测试号发一条新消息；确认 VEIL 不接新事件，也无法再经 QQ 工具发送，QQ 客户端自身仍可正常收件。

## 角色视角验收

[#651](https://github.com/yecays-ai/veil-agent/pull/651) 的角色视角测试通过 610 项、跳过 2 项。隔离角色从真实本机 HTTP 和自主调度入口先搜索实际返回的聊天 ID，再操作互动与收藏；消息、时间线及写入 ID 一致且只出现一次。也走通 Lab 作品预览与游戏、授权桌面路径回读、失败后继续和停止后不交付迟到产物；测试不放宽路径或授权。真实 Chromium 验证了浏览交互；正式 MCP 仅核对连接及工具列表，没有拿发现代替调用或写入。

这轮不代签 iPhone 真机、实体出纸、真实第三方写入、Docker 实机或物理桌面控制；对应的待验项保留。上述证据属于 #651，不是 #680–#682 的生产实测。

**P6 F 整体验收尚未开展（Lan 确认暂缓）**：下文的 A、D 真实 DeepSeek 隔离闭环和其他子项证据分别保留。未找到覆盖 F 全清单（包括真实项目到 PR 与自建 MCP 重启复验等）的完整签收记录，不把子项或隔离全链路当成整个平台签收。

## P7 · 历史双审计证据（#647 之后）

**Brain / Dream 现场验收与回退。** 当前部署版本见 [STATUS.md](../STATUS.md)，下列隔离与实机验证不可互相代签。 在完整冷备的隔离副本先走四步：页面改一张事件卡，次轮聊天、事件详情和 Dream 都认新正文，旧版本还可恢复；拆分阶段后删除旧卡，选中原话仍可从新事件追到；预算不足保存文字，再补向量时仅真实请求扣费；无新增材料的晚上不读整库正文，遇到锁或写入失败不记成功。 部署前保留完整冷备；先在副本核对旧卡片、证据引文、锁和删除标记仍可正确读取。部署后用新测试经历走一遍「保存 → 次轮召回 → 原文与旧版本 → Dream 隔夜整理」。旧程序不能完整读取新版原生卡片和事件正文。回退时先停进程并另做当前版本冷备，再从完整升级前快照一起恢复数据库、经历整理游标与 Dream 状态；不要只换数据库。升级后新增内容留在安全副本，不会自动出现在回退后的旧版；需要找回时先用支持新格式的版本离线打开副本核对。 认知正文和版本改由角色目录中的同名 SQLite 库保存；旧 JSON、历史和未完成事务只在首次导入时读取，不再写入。若要回退到旧代码，用升级前冷备恢复到匹配版本，不要直接用旧代码打开已经升级的 data。

**#649 复核补正。** 候选的系统唤醒边界与事件故事推理覆盖从模型设置保存、重载并进入离线拦截的实际 HTTP 请求；没有调用真实服务。旧冷备的显隐修复只随既有 Brain 升级路径运行；隔离还原测试保留原文、永久删除与可信摘要。全量回归按当前提交的 CI 结果记录，不能把测试发现数量当成通过数量。 02 在本轮用相同两角色、普通聊天和获批工作的本地替身重放完整首轮和扩展定义；与归档逐个 schema 完全相等，Peter 22→27、Ghost 21→26（首轮→展开，常驻干活均 10），本地 stdio 实际调用通过。03 将事件的归组选择和证据故事草稿与投递事务分开，健康检查的只读采集从报告编排抽出，不改变锁、版本比较和缺库文案。

#647 不在原工单，但当时已随主线部署。以下是当时的工作树和 #644 历史复测证据，不作当前版本的验收。

按统一范围重算：Git 跟踪的 veil/desktop 下 Python、JS、CJS、MJS、CSS、HTML，排除目录 tests、vendor、generated；按 Git 对象原始字节和 splitlines 统计。此表不混用原审计的有效行口径。

- #638 开工前：84,310 行 / 4,570,942 字节
- #647 已部署主线：83,130 行 / 4,419,433 字节
- #648 最初送审：83,131 行 / 4,417,610 字节
- #648 三路独立复审冻结头 3f70ee44：82,979 行 / 4,407,745 字节，对 #647 净减 151 行。
- 本候选（`#649` 完整架构收口）：
  - **15 个原巨型生产文件 + `model_settings.py` 全部拆至 1,200 行以下（全仓 ≥1,200 行生产文件：0 个，零新增文件）**，全部归位到既有职责模块：`veil_agent.py`（1,152）→ `tool_schemas.py`（862）+ `interactions.py`（796）；`chat.js`（1,065）→ `chat-bubbles.js`（835）；`workspace-brain.js`（880）→ `workspace-memory-editors.js`（1,172）+ `workspace-shell.js` `leavePage`；`workspace-shell.css`（1,156）→ `chat-theme.css`（428）+ `desktop-visual-system.css`（503）；`diagnostics.py`（1,046）→ `diagnostic_report.py`（759）；`cognitive_consolidation.py`（1,037）→ `dream_profile.py`（556）；`memory_agent.py`（1,180）→ `memory_lookup.py`（415）；`experience_memory.py`（1,159）→ `recent_experiences.py`（569）；`event_memory.py`（1,177）→ `event_story.py`（538）；`windows_interaction.py`（1,077）→ `windows_input.py`（804）；`autonomy.py`（1,114）→ `wake_context.py`（364）；`model_settings.py`（1,164）→ `model_client.py`（139）+ `model_routing.py`（847）。
  - **01 候选能力装配**：`facts.py` / `model_routing.py` / `tool_turn.py` / `request_context.py` / `event_memory.py` 改按候选声明能力组装请求，严格区分官方（`https://api.deepseek.com[/v1]` 默认 443）、带端口地址与中转站，补齐三方对照测试（`tests/test_g2_02_model_routing.py`、`tests/test_phase4_m2_memory.py`）。
  - **实跑验证**：原生 Electron `desktop/tests/smoke.cjs` 通过；Node `desktop/tests/*.test.cjs` 90/90 通过（含桌面入口「开 A、切 B、离开再进、A 迟到返回」）；14 组受影响 Python 单测、`ruff check veil/` 与 `check_architecture_growth.py` 全部通过。
- 密集文件展开单列为排版，职责搬移按来源和接收方相抵；不把任何一项当作真删。
- 原总单的 1,000–1,400 行是四组可独立量化的估算，未覆盖全部范围；预审分别计入了条件删除、测试、暂不做或被裁决收窄的设计。没有在六份原报告和正式总单中找到「保证净减 5,000 生产行」一项。这既不抵扣未做的施工项，也不把物理行和有效行混加。

|文件|#647 主线（行/字节）|终审修订（行/字节）|
|---|---:|---:|
|veil/core/veil_agent.py|2,384 / 135,786|1,152 / 63,089|
|veil/server/web_agent.py|1,154 / 56,518|1,155 / 56,552|
|desktop/chat.js|1,502 / 81,290|1,065 / 58,573|
|veil/brain/cognitive_consolidation.py|1,704 / 81,246|1,037 / 51,190|
|veil/windows/windows_interaction.py|1,856 / 105,535|1,077 / 63,060|
|veil/system/diagnostics.py|1,832 / 94,705|1,046 / 61,292|
|veil/brain/memory_agent.py|1,456 / 77,510|1,180 / 63,704|
|veil/brain/experience_memory.py|1,532 / 85,168|1,159 / 66,314|
|veil/brain/event_memory.py|1,364 / 75,186|1,177 / 63,724|
|veil/autonomy/autonomy.py|1,429 / 77,975|1,114 / 61,561|
|desktop/workspace-shell.css|1,416 / 48,953|1,156 / 42,768|
|desktop/workspace-brain.js|1,287 / 57,715|880 / 37,911|
|veil/brain/brain_p4_api.py|898 / 43,970|855 / 42,269|
|veil/brain/learned_context.py|1,152 / 59,088|980 / 48,500|
|veil/brain/brain_health.py|1,133 / 57,953|1,132 / 57,953|
|veil/core/model_settings.py|1,200（#648 压线）|1,164 / 63,873|
|veil/chat/tool_schemas.py|接收方|862 / 51,816|
|veil/chat/interactions.py|接收方|796 / 40,028|
|desktop/chat-bubbles.js|接收方|835 / 47,563|
|desktop/workspace-memory-editors.js|接收方|1,172 / 54,493|
|desktop/chat-theme.css|接收方|428 / 13,062|
|desktop/desktop-visual-system.css|接收方|503 / 48,097|
|veil/brain/dream_profile.py|接收方|556 / 28,106|
|veil/brain/memory_lookup.py|接收方|415 / 22,940|
|veil/brain/recent_experiences.py|接收方|569 / 30,368|
|veil/brain/event_story.py|接收方|538 / 28,239|
|veil/autonomy/wake_context.py|接收方|364 / 17,085|
|veil/core/model_client.py|新接收方|139 / 6,791|
|veil/system/diagnostic_report.py|新接收方|759 / 35,479|
|veil/windows/windows_input.py|新接收方|804 / 43,070|

|来源 / 裁决|本轮核销|仍未核销或已知保留原因|
|---|---|---|
|Neon 1–3 / 1.2、1.4、1.5|聊天和独立 CLI 的费用显示共用一次时钟和账本；桌面费用页的总额、分类、模型和自主余额同读。暂停记录归长任务，路由不再解析暂停字段，共用原文件和互斥锁。Windows 新写「结果未确认」；诊断、搜索、重放保护兼读两种旧词。|对 DeepSeek 的已知旧中转站识别仍有型号兼容：不能只按官方域名判断，否则已复现过后台续跑 400。不同候选的协议适配和低预算行为还未全部按能力取值。|
|Neon 4–5 / 2.1、2.3|身份读取直连权威模块；清掉宿主路径预览旧名；Windows 输入与交互授权/回执分开。#638 和本候选各重放普通聊天与工作指令，取实际传给离线替身的四组完整首轮定义。相同简化夹具下两版分别都是 Peter 21（9 干活/基础入口、12 陪伴）、Ghost 19（8 干活/基础入口、11 陪伴），此配置没有首轮动态展开。|此次禁用外部服务，未加载正式角色或别名；不把本次数量当历史 P7-02 的 23/22。原始抓包未找回，完整请求另存复测，离线夹具不代签正式角色。|
|Neon 6–8、对账 1.2–3 / 3.2、3.4|删失效 links、死字段和常量；补保护词测试。卡片的原文与字段更新只拆一次旧 YAML；历史卡片的 BOM、CRLF、无前言正文继续可恢复。ongoing 的读写、预算与用户保护收进 ProfileMaintenance，移除重复校验和已下架的 archive 动作文案。|旧原文、版本、哈希与备份仍有真实消费者；可无损原文由单份正文和原头部重建，不可无损的历史行保留原字节。旧版不懂新版表示，回退需用升级前冷备。|
|Neon 9–10 / 4.1、4.3|删除仅测试使用的闹钟读写包装和照片折叠；测试改用现役持久化与实际触发。消息查询、编辑、收藏、删除、撤回归 interactions；消息 schema 归 tool_schemas，删一组从 Chat 中转的测试导入。删除已无生产消费者的旧离席摘要及仅它使用的证据格式化；自主线程与未改文件证据归 wake_context，保留实际自主活动历史、聊天续接和文件完整性验证。|旧闹钟格式仍兼读。普通工具 JSON 解码共用入口。兼容修复有真实调用者，未把宽容解析和各工具严格校验混成一条。|
|Neon 11–12、对账 1.1 / 5.1、5.2|共用桌面/手机请求体边界与 JSON 对象解码，手机独有的允许列表保持。修复探测失败误报锁屏；手机回退不变。生活页拆开密集筛选和模板。删除旧活动行、生活卡片、贴纸按钮与弹窗遗留样式；删除窄日历中必被后续规则覆盖的 gap。诊断路径不再经过 16 个单行包装，仍从原有日志与快照读取。|Edge 隔离夹具对照聊天、生活、活动三个视图，390px 手机模式与 1280px 桌面各验浅色、深色，12 组计算样式和截图像素一致；另跑 224 项受影响回归。仍有设备或主题差异的覆盖未仅凭选择器相似删掉；Edge 夹具不代签正式 iPhone。|
|对账 1.4–5 / 5.5|统一基线；重算 15 文件与依赖边。按生产 veil Python 子图静态解析仓内 import（不含 CLI 开发脚本），模块级无环；含局部导入剩 14/2 节点组，共 40 处环内导入位置；#638 为 38/4/2/2 节点组、118 处。不与旧表含脚本数字拼接。|六份逐子项签收、历史数据与仓外消费者、P6 F、付费线路、真机和正式部署仍分开；未标完成。|

**原桌面对账 1–5：收口证据（#648）。**

|原对账|结论与证据|
|---|---|
|一.1 HUB-4.6|Windows 真锁定、探测失败、非 Windows 分别使用对应原因；Hub 不把失败说成锁定。测试 `test_screen_pop_keeps_probe_failure_distinct_from_locked` 从实际探测异常核到 Hub 回执。|
|一.2 失效 links|运行树和测试都找不到 linked_as_event、REPEAT_LINKS；只删除无输入的人工去重分支，现役事件归组和档案关联仍在。|
|一.3 分词与死路径|`test_chinese_stopwords_do_not_drop_protected_terms` 验证保护词与停用词不相交。_has_negation / _NEGATION_RE、PERIOD_EVIDENCE_LIMIT、DEFAULT_MAX_BYTES 已移除；保留实际被调用的词法过滤。|
|一.4 终验、状态、数字|按本节同一基线复算生产物理行、字节、15 个文件、接收方和依赖回边，历史表不拿来当新结果。本轮审计时基线为 #647；#648 当时是候选。|
|一.5/02 工具完整回执|桌面原件《P7-02-首轮工具实收复测.json》的 exact_revision_replay 保留四组完整首轮、归类、逐名前后差异及实际展开后的完整定义。新旧都用临时角色、Chat.send 真实请求和本机 echo stdio；没有访问真实网页或用户文件。|
|一.5/03 Brain 代理消费者|见下表按 read、read_tail、append、replace、read_state 逐分派核销。旧格式只保留需兼容的读与恢复，不重开写入代理。|
|一.5/04 聊天与活动|原 4.1–4.5 产品路径回归之外，补实际旧 QQ 字幕/无 ID/ /new-en 和旧单闹钟重放：旧记录不改写，新会话正常；单闹钟取消后只写当前队列格式。|
|一.5/05 子项验收|下面的子项回填覆盖六份原件，原 Q3 探针进入已有 RepoLayoutGuardTests。原生 Electron 实测旧窗设置只转换一次；58 组浏览器样式和像素对照一致。|
|二. 条件删除|按下方 01–05 列明已退、现役读取、未核现场与外部范围，不把仍有读者的兼容逻辑计作删减。|
|三. 正式与 P6 F|只读确认正式源码提交为 #647；本轮没有部署、重启或写正式数据，不代签 P6、正式付费和 iPhone 锁屏推送。|

**P7-02 实收对照。** 普通聊天与明确工作分别捕获，两种输入同数。Peter 首轮 24→22，Ghost 23→21；两个角色都是干活/控制 12→10，陪伴不变。共同的 10 个是 windows_observe、run_command、list_directory、read_text_file、write_file（Peter: place_file，Ghost: record_document）、long_task_status、long_task_update、request_approval、mcp_status、expand_capability。只有 web_search / web_fetch 从常驻移入 web 组。后继请求真实收到两者以及 mcp__echo__echo；echo 本身用真 stdio 调用，网络依赖就绪是离线替身。早期简化夹具未实例化网页工具和窗口观察，不能与本组拼接计数。

**P7-03 旧消费者交接（#638 → 当前）。** 对照 #638 的 BrainStore 和调用点；这里记录生产代理入口删除，不等于磁盘上的历史格式没有读者。

|旧分支|当时的调用者|现在的入口与保留|
|---|---|---|
|read / read_tail memory-versions.jsonl|MemoryLookup、NativeMemoryTools、经历整理版本计数；旧历史尾读在代理内限定条数|BrainRead 按卡片读取版本与计数；恢复保留 SQLite 版本，不再由工具轮重放 JSONL。|
|append memory-versions.jsonl|NativeMemoryTools 编辑、撤回和版本留档|brain_writer 的卡片写入与版本同事务；旧代理文件和调用已删除。|
|read / append memory-sidecar.jsonl|memory_sidecar 的用户锁、合并及关联读取与保存|BrainRead.sidecars / brain_writer.save_sidecar；不复建活动 JSONL。|
|read / append delete-requests.jsonl|NativeMemoryTools 读取、创建和处理删除申请|BrainRead.pending_delete_requests / brain_writer.save_delete_request；冷恢复仍使用删除证据。|
|events.jsonl 的 read / append|EventMemory 归组、事件页、Memory 分类|BrainRead / brain_events 直读，BrainAuthority.write_event_rows 内写入；旧文件只供迁移。|
|event-stages.jsonl 的 read / append|阶段、回补、编辑与投影|按事件/阶段读，实际阶段与证据在原事件事务写。|
|stage-evidence、event-versions 的 read / read_tail / append|故事详情、引文、时间轴与之前版本|EventStory.detail / timeline 按阶段和事件查询；写入存 event_ledger。|
|event-review、event-ops 的 read / read_tail / append|审阅结果、移动拆分和增长报告|EventMemory 与 brain_growth 读取 SQLite 对应种类；实质写动作继续留账。|
|event-projections、event-revisions 的 read / read_tail / append|未结投影、旧版修订 begin 与恢复凭据|EventMemory 仍读取历史未决数据，恢复语义保留；没有虚拟文件代理与重复提交。|
|event-dream-report 的 read / read_tail / append|事件后台整理的状态回看与旧恢复|事件账本写真实运行记录，复用 event_ledger 分区读。|
|event-dream.json 的 read_state / replace|整理状态、lease|event_state 按角色实际查写；brain_migrate 保留旧文件入口。不恢复无消费者的代理默认读。|
|普通 Store 的 read / read_tail / append / replace|聊天、运行审计及非 Brain 日志|继续直走 Store，没借删除 BrainStore 清空其他日志。|

**独立复审后的定点回归。** 旧的三种未确认回执与仍在执行的回执都阻止重跑；一次预留固定时间，释放与上界结算共用现有账本索引；learned 档案不再校验已被分区额度覆盖的旧键。摘要只保留截断前已结束的行，不自动重调。日历使用六条完整聊天与精简的真实日程字段，仍由已有模型窗口和预算检验；Brain 概览只读取活动清单涉及的正文及每条最近两个版本并共用 SQLite 读快照。回归用合成账本、旧库和模型替身，没有真实 API 或设备验收。

**同一 PR 的补修。** 普通聊天和工具共用一套请求循环，用模型替身连续补两次话验证最后一条能送达；第九张截图不会让第一张悬空，实际容量仍有边界。自主未确认回执、下一轮关系截图和窗口文字不再在请求拟合前静默消失。Brain 开场和检索共用有效行规则；候选正文、锁、版本计数、事件与关联从同一只读快照取，真正写入仍重新核锁。导出明细与概要共用一次读快照；Dream 状态归现有状态模块，事件详情及时间轴归故事读取，事件修改留在原事件事务。

**原对账 §二：条件项逐批。**

|批次|已核的现役行为、必要兼容或已删项（#649 正式只读核查后更新）|未证实/真机边界（不填已删）|
|---|---|---|
|01|已删旧 CC `models.json` 迁移代码与纯旧迁移测试（正式 `data/peter/models.json` 已无 CC 引用）。保留 `ESTIMATE_ACCOUNTINGS` 读分类（正式 `costs.jsonl` 含 21,521 条历史估算行，未结预留 0）。补真实 `ModelSettings.save/use` 到官方/带端口/中转出站请求端到端测试。|真机 iPhone 手机设置读回、实际付费/免费服务账单。|
|02|已删平铺迁移 CLI `scripts/dev/migrate_layout.py` 及 `tests/test_migrate_layout.py`（全部分支与正式目录已为 `veil/` 布局，仓外无调用；`module_map.json` 仍供 `test_repo_layout.py` 保留）。保留 `start-*.bat` 根目录手工转发；计划任务现役消费者为 `VEIL.exe`、`start-desktop.vbs`、`web_launcher --no-browser` 与 `mobile_gateway`。|磁盘其他未知位置的私有脚本、正式未决动作。|
|03|移除独立启动修复入口，旧显隐只由现有 Brain 升级入口承接；隔离旧备份验证恢复前不可召回、升级后可见且原文、摘要和永久删除保持（正式 `brain.db` 中 `is_hidden=1 OR dont_surface=1` 为 0，`schema=2/schema_version=5/p7_sidecar_state_v1=1`）。保留 `migrate_role`（正式目录仍有旧 jsonl 与冷备恢复需求）及 `event-revision`/`event-projection` 最小读取与崩溃恢复（`event_ledger` 含历史记录 43/7 条，未结 begin=0）。|正式副本冷恢复实操、仓外未知 CLI 消费者。|
|04|已删 `/new-en` 别名（保留 `/new`）。保留旧 QQ 前缀与无 ID 聊天读兼容（正式 `chat.jsonl` 含无 ID 959 条、QQ 前缀 42 条）、单闹钟只读兼容（正式 `autonomy-alarm.json` 仍含顶层 `time` 与 10 条 `alarms`）及旧人设 Markdown（正式目录仍存 `about-lan.md` 与 `persona/lan.md`）。|仓外未知位置的日志统计脚本（已查桌面/开始菜单/启动项/项目目录/计划任务未见，但不视为无人用）。|
|05|已删旧活动窗键 `activityDetached`/`activityBounds` 迁移（正式 `desktop.json` 已迁为 `detachedViews`）及桌面壳和 Python 启动器的旧事件回退；两条入口现在只探测 `/api/health`，健康路由返回 404 不再把旧服务当作当前服务。保留 `--no-browser`（计划任务 `VEIL Peter at sign-in` 现役调用）、桌面图标快照恢复（正式存有 6 条快照）；移除无人使用的 `maintenance_url` 和外部维护窗桥接（正式角色与 136 份备份角色配置均未设置），诊断页直达现有统一记忆库；Bark 生产代码与数据已退（无 `bark.jsonl`）。|iPhone 系统锁屏推送真机实测。|

严格区分：源代码和隔离复验已核的结果，不等于正式升级、真实付费、物理麦克风/打印或 P6 F。

**5.5 六份原件子项复验索引。** 原编号、裁决及出处见本页下方的 1.1–5.5 主责表；这里按原报告的子发现列可核证据，不以父条号代替尚有边界的细项。

|原件子项|核对结果与证据|
|---|---|
|V A1、C4、C6、03；C A1/A2/A4/A5|同 ID 才合并；卡片和文字同一投递；后台走同一回合收尾；参数先解码再分派，补话和输入一条链；迟到失败、真实失败、撤回、重生成用实际聊天入口分别测试。|
|V A2、01、02、A3、A4、B1、09、D1；B C4|精确 ID、空筛选、旧列表迟到、标题不是类型、统计周期切换和首页单读分别验；正式查看时用现有记忆页，不把内部函数等同 UI。|
|V B2、B3、08、10、C2、C3、05；B B3/B5/B6|事件证据按阶段读取、正文按页展开、墓碑 COUNT，区间报告同快照；档案计划与写入复核分离，回顾不探签名，经历候选不逐张开库，活跃候选不全量载入向量。|
|V 06①/②/③、C1/C5、04、D2/D3、11/12/14；B C3/D/E；C D1–D11|退役的是旧活动摘要、测试壳、虚拟代理、旧恢复支路、空字段/旧词面规则；语音照片、实际 IDs、用户锁与未确认防复跑仍用现入口。旧格式保留边界单列，不把阶段先后语义改没。|
|V 07、15、16、17；H MOB/POLL/LEG|CSS 不自动重挂，Hub 人设写入归原域，事件游标与重仪表刷新分离，审批和通知仅共享持久化；隐藏窗口仍收事件，不刷审批列表。|
|V 13；M CFG-1–3/MDL-1–4/BUD-1–4；B A3；C A3/A5.6/B2–3|设置以实际用途下次读取，进行中候选价格不变；真实请求携带原生推理、缓存状态均入账；Dream、普通文本及工具走公用派发/结算；已发未知保留估算，未发释放；一次核账固定时钟。真实线路和历史第三方兼容不由替身签收。|
|M TOOL-1–4；C C1/C3/D7；X U2/U3/Q1/G1/G2/G3/I1/I2|已退专用 filesystem 服务与旧直连/逐次追加，工具实收看桌面完整定义；网页按需仍可用；发现与执行共享在役开关，旧未知只核原目标，无新授权。回执、打印图和角色别名各从原协议入口。|
|B A1/A2/A4/B4/C1；X S3|锁、解锁、证据和归档/删除走 SQLite 权威；每角色复用事件服务；管理页能看归档，给模型只放可读记录；硬删前不另写版本，旧影子不复建。|
|B B1/B2/C2；X S2|正文不重复热存，精确原文和历史冷恢复继续可验证。普通写只刷触及表，因空表重建允许复原原摘要，不得用新摘要认可其他数据篡改。|
|B A5/F；H HUB-1/2/3/5|证据、字节计量、时间读取、场景申请共享既有权威；Hub 留同步/事件，附件、动作、角色设置和通知各归在用入口，core 不反导服务。它们大不等于同一份代码，见前述来源/接收方与回边。|
|H HUB-4.1–6|无现行消费者的迁移、typing、死字段/导入退出；图标还原有旧对外契约保留；健康 404 回退用于旧后端；探测失败不显示锁定。|
|H FE-1/2/3/4/5|聊天视图、卡片、语音、设置/增长页职责归相应脚本；合并相同的 DOM/导出/模态行为，保持不同诊断页和 command/not_ready；移除无效选择器，兼顾主题、手机断点、键盘与语音。|
|H MOB-1–4、POLL-1–4、LEG-1–3；C D8|已见的同一事件才止手机提醒，桌面先收到不抑制手机；旧热刷和 Bark 退出，账号/设备授权不动；设备桥真实差异保留，空闲、隐藏、恢复、动态下拉竞态及旧窗一次迁移各有测试。|
|X W1/W2/W3、U1/U4、S1/S4、G4/G5、Q2/Q3|未知回执统一但不自动重播；只 fetch 一次并固定更新版本；冷恢复共用锁/坏行分类/摘要；仅配置文档跳过真实回归，运行提示仍进矩阵；原四个探针与正常重排入现有测试。|
|X L1–L7、D1/D2、P1–P5/P7/P8；C B1/B4/B5/C2/C4/C5|入队使用真实最后聊天、一次生活读取、预约语义给模型判断；摘要、照片、回执和自主文字不再静默提前掐断，旧无用字段清除；保留真实设备、费用和窗口约束。|

**高风险细目（按原报告子号，不用完成的主号遮盖边界）。**

|原子项|具体端点与闭环|
|---|---|
|H HUB-1.1 / 1.2 / 1.3 / 1.4 / 1.5|附件→attachment_utils；转写→voice_output；人设版本→persona_versions；工具和回顾→chat_search；消息动作→chat_timeline。Hub 留连接及发布；各专题读写真 HTTP 不复刻另一条链。|
|H HUB-3 / 4.1 / 4.2 / 4.3–4 / 4.5 / 4.6|共享请求解码、退 typing；图标恢复保留已发布入口；退旧档案迁移操作；退死用户输入/记忆字段；旧 404 路由仍读；锁住与探测失败两个回执分别测试。|
|H FE-2.1–9|对话框、节点、导出、图层、Emoji、页面跳转、重复监听、全局脚本按此前表述定位。仅合并语义相同的部分；保留灯箱/日历/表情交互、桌面 IPC 对手机白名单的差异和脚本顺序。|
|H FE-3.1–9 / 4 / 5|缺麦、CSS 返回 text、模型名、字数、容量、Brain 页签、退出、刷新等按产品入口验。FE-4 删死选择器与已证明覆盖；保留真正有断点/主题差别的规则。系统诊断与 Brain 诊断不是两套同物，command/not_ready 保留。|
|H MOB-1 / 2 / 3 / 4|设备桥与通知订阅继续；生产热刷与旧 Bark 退出；坏 SW 负载不抛且按同设备同事件去重；手机头像和安全区走本地界面回归，物理锁屏另核。|
|H POLL-1 / 2 / 3 / 4；LEG-1 / 2 / 3|隐藏窗口保留事件、停审批读取；只按拥有权限的窗口发审批与应用读取；数据不变不重绘；共用 select 面板并防迟到数据覆盖。退死 DOM/测试壳，活动窗口老设置仅读一次，行为测试保留。|
|B A5 的敏感 / 计量 / 桶 / 恢复 / 档案 / 冲突 / 周期 / 健康 / 锁 / 时间|复用 content_safety 和 core.facts；结构化搜索不从工具文案反解析；经历一份恢复状态；共享档案计划仍复核用户编辑；共用周期检查与健康事实；角色写锁与冷恢复锁职责不同；绝对时间与展示本地时刻不强行揉成一个。|
|B B6 的证据 / 经历 / 来源、版本 / 增长 / 召回报告|证据归阶段；经历候选及自存快照不逐张开库；来源版本查 ID；翻页先筛选，正常分页不展开别页正文；概要及区间导出同快照；单请求报告按 request_id 查，旧编号文件只作兼容。|
|B C3 的捕获 / 倒手 / 影子 / 档案 / Dream / 事件 / 存储 / 反射；B D.1–5|拔只写字段、空捕获、无消费旧目录和历史存储壳，保留仍被召回/向量用的 cosine；结束、归组、冲突和历史修正由模型提议、程序验来源和锁，不用词面替作决定。|
|C B5：缓存、截图、关系、未知事实、附件、旧工具结果|按真实窗口拟合，不能用缓存省字硬剪有用数据；截图旧引用活到回合结束、容量显式；不整批丢关系材料；未知标明未确认；旧工具结果仅在超限时裁剪且可重新取。|
|C A5/C5/D：参数 JSON、补话、身份、锁屏与历史|参数解析与输入落盘归单入口；使用角色配置；真实锁屏与探测失败分开；补话与省略按实际模型空间走。同旧单闹钟、无 ID、QQ、旧人设、历史回执兼读分开处理。|
|M BUD-1/2 的未发、异常、末跳、子任务、语音/网页、事件和 Dream|结算绑定实际 attempt；未发释放、已发未知保上界，失败或停止不得再扣父账。Dream 保留先写续跑证据，实际派发和结算已统一。|
|M CFG-1/2/3、MDL-1/2/3/4|下一轮读取旧设置后的新值，不污染在途费用；环境取值归既有入口；候选区分工具、图像与推理配置，真实中转兼容保留；模型选路、暂停和宿主权限各归现役权威。|
|X Q3 四反例加正常重排|1201 行触发原线；1201 条压一行显示语句密度；core→server 例属于人工审阅；SQLite 别名仍按既有门禁；普通重排不拒绝。未提升原阈值。|

**最终源码收口（按原工单，不另开 PR）。**
- 1.1 / 1.3：Dream 先持久化实际发送批次，再走 Budget 的同一个已预留派发、未发释放、未知上界和实际用量结算；输入按预算的同一 token 估算，字节只用于计量。恢复时不重复派发。
- 3.3 / 3.5：经历的最近事件、手动保存标记和无标记旧记忆用同一读快照；真实写入仍复核用户锁。记忆页普通翻页不读其他卡片正文，全文搜索和碎片筛选才提前读正文；按 ID 仍只读那张。页面使用持久类型，不因「原文来源」标题隐藏。
- 5.2 / 5.4：聊天主脚本保留会话、游标、收件和提交；附件及虚拟卡片视图归已有 chat-bubbles.js，请求卡和结果卡共享渲染但只有前者有按钮。生活页底层样式和必要覆盖收于同一入口，维持浅／深色及窄屏计算结果。主窗隐藏仍接事件，不刷审批；恢复按游标继续。单活动窗旧键只导入一次，有新版列表时以新版为准，旧真值不能把已关闭的窗再次打开。
- 5.5：按最终源码复算前一节的 15 个原文件及接收方。record 保留写入事务，故事详情与时间轴归故事读侧；巩固配置和结果日志归状态模块，事件修改归原事件事务；回顾保留即时锁复核；Hub 不再持有附件、人设版本和消息操作的具体实现。文件大小只用于定位职责。原五个 Q3 探针通过，其中 core → server 反向导入是人工审阅项，不另加机械门禁。
- 条件去留：保留现役桌面启动参数、已发布的图标还原和有设置入口的维护站；旧布局脚本仍被并行分支迁移手册引用。旧聊天、账本与记忆兼容只留必要读与恢复，不恢复旧写道。未获本轮授权的正式数据、付费账单和 iPhone 系统推送继续归现场验收，不由 CI 代签。

## P7-05 · Hub、桌面和手机：Windows 隔离复核

比较基准：原审计快照为 `33967b65`；实际 P7 开工前主线为 #638 `58c5bedc`。两者之间有 #636–638，不能算作 P7 的成绩。本单父提交为已合的 #643 `f8f1fcc2`。没有重启正式服务，也没有动正式数据。这里区分程序行为、替身传输和需要设备所有者检查的项目。

|原项|现在的生产入口及验法|
|---|---|
|H HUB-1.1–5 / V15|媒体上传暂存、索引和断电恢复在 `attachment_utils.MediaFiles`；SenseVoice 走 `voice_output.transcribe_voice`；人设文件归 `persona_versions`；工具/上下文查询归 `chat_search`；消息动作归 `chat_timeline`。Hub 继续管上传提交与聊天入队的同步、事件游标和通知，不能把事务中间的媒体算另一次发送。`test_web` 经真 HTTP 发、读、撤回文件，保留失败的语音与已提交记录。CLI 的实际 main 启动临时角色、打开 endpoint 并在退出清除：不是只构造 Hub。|
|H HUB-2 / X G4|核心不再导入 `server.settings_notices`；定时回复在 chat/delivery，暂停任务状态在 autonomy/long_tasks，通知认领在 tools/user_notices。重复延期、损坏账本、重启认领及失败不重放由 `test_free_reply` / `test_long_tasks` 跑。|
|H HUB-3 / X D2|本机和手机用同一 composing/消息动作校验；携带 seq 的客户端切换完才撤 typing。JSON 大小边界在读取入口执行；手机仍只暴露有限的 profile 操作，不继承整个本机白名单。CLI 无 HTTP 依赖。|
|H HUB-4 / LEG-3|清理死参数、输入态快照旧字段及只被旧用例调用的分支。图标恢复与查询在仓内 UI 无消费者，未获仓外退役证据而保留；离线迁移和原数据恢复也不据此删除。设备锁态错误不冒充确认锁屏。|
|H HUB-5|主聊天不忙也读取真实运行中 job/subagent 事实；界面可点停止，不建进度系统。Edge 中启动实际本地 Python 子进程，等 PID 写入并确认仍存活，点击聊天栏停止，Windows 等待句柄确认已退出、持久状态 stopped。|
|H FE-1、FE-2.1–9、V07|照片/录音准备、图库和播放分别归现有 chat-photos/chat-voice；工具步骤、生活页、模型选择、活动视图与 MCP 设置回现有专题脚本。复用 DOM 构造、报告导出、图层开关、工作区跳转与模态行为；图片灯箱、日期/表情面板仍负责实质不同的体验。保留既有脚本顺序，不另搭框架，真实页面加载/导航/焦点与滑动覆盖其契约。|
|H FE-3.1–9 / FE-5|缺麦克风时不触发未声明变量；初始化读取 CSS 的 text；模型标签取配置；人设/背景/用户正文字数跟输入；预算/文件容量取后端状态；Brain 六个页签含事件和健康；退出定位与启动复用同一 agent root；设置摘要随模型变更。诊断保留真实的未就绪阶段，不画成成功；本机工具命令不在手机界面或共享报告展示。|
|H FE-4 / V16|去死选择器和覆盖，保留手机键盘/安全区、桌面主题、贴纸和左右滑时间；不是统一硬编码颜色。亮暗两组各 15 个真实桌面视图有前后截图，另在原生 Electron 复核 4 个主题。截图能证明可渲染，不证明所有字体/设备完全像素一致。|
|H MOB-1–4 / C D8|手机复用桌面聊天数据，不再每 5 秒扫描/请求 CSS；保留手机配对、界面白名单、有限的设置、手机头像和 Apple 推送。异常/空 SW 数据不抛；“桌面显示过”不是“手机看过”。只有绑定设备实际看到了同一 event id 才止提示，不抑制另一条；已显示弹窗/弹幕仍经通知发布并带实际 event id。应用端配对、前后台和事件去重有隔离测试；供应商和物理 iPhone 未发推送。|
|H POLL-1–4 / X B4|后台主窗只拉轻量事件，分离页/手机隐藏暂停不必要请求；恢复按游标追回，分离页不开审批/应用读；静止快照不强制重建。动态 select 反复创建、打开、移除 20 次：共享 menu 始终一个，移除后打开数零。|
|H LEG-1–3|去旧目录选择 IPC、失效 CSS 和假路由；不靠正则锁死排版，改验产品交互。保留 pet/menu、HTML 游戏预览、订阅管理、权限回执与现有设备差异；角色面板版本恢复走真实的 native panel，不维持假生产入口。|
|5.3 手机说话样例|390px、430px 触屏 Edge 从聊天设置编辑并保存；视高缩为 480px 后按钮仍可见可点。重开手机，桌面 HTTP 读回，随后的一轮模型请求载荷都包含同一段新文字。不新建文件副本或另一接口；使用假模型，没有付费请求。|

**FE‑4 样式叠压复核。** 顶栏基础布局保留一份，桌面仅覆盖高度与间距，去掉 8 个强制覆盖；MCP 卡片只由现役工作区样式定义外观，删掉旧卡片的 5 个强制覆盖。清理聊天按钮、焦点及收起侧栏的重复声明。Edge 本机隔离环境的 52 组亮暗主题、完整桌面页面、窄窗、分离窗及 390/430 像素手机对照，关键布局与计算样式均一致。现役主题、设备和交互状态的差异保留；iPhone Safari 真机仍单独验收。

**同一条消息的三端轨迹。** 实际本地 Hub、手机 HTTP gateway、桌面 renderer 到实际 API 的测试 IPC 桥；另以原生 Electron 单验窗口/权限。手动触发相同 `visibilitychange`，每阶段 10 秒，表内为请求数 / 重新编码响应体字节（非 TCP 线速），不含初始加载。

|表面|前台|隐藏|恢复|
|---|---:|---:|---:|
|desktop|18 / 8516|2 / 562|19 / 8528|
|detached|4 / 5720|0 / 0|5 / 5997|
|phone|18 / 8486|0 / 0|19 / 8634|

各阶段 403=0。隐藏时只注入一条标识消息；三端恢复游标相同，聊天没有重发。单个测试里注入可见性，不等同于 iOS 前后台调度。

### 5.5 原口径复测：不是只数被拆的文件

同一份原审计扫描器对跟踪文件作 Python AST / JS 解析及分类（锁文件、第三方包、生成资源排除）。物理/有效/字节独立统计，独立归位或格式展开不算净删除。基线 byte 按检出文件换行统计，与报告记载的归档字节可略有不同。

|分类|原审计 物理/有效/字节|#638（P7 开工前）|#643|本候选|
|---|---:|---:|---:|---:|
|生产|84122/74216/4476729|84008/74102/4471069|82186/72455/4362986|83144/73416/4341153|
|测试|61458/53991/3388462|61467/53999/3389680|62697/55125/3462737|62168/54660/3429419|
|工程|6720/6006/303749|6738/6024/304336|6578/5878/298660|6557/5859/297544|
|部署|558/517/21588|558/517/21588|539/498/20607|539/498/20607|
|提示词|191/164/28721|191/164/28721|189/162/28352|189/162/28352|
|配置|459/337/21169|450/328/20868|441/317/19417|442/318/19559|

15 个指定源文件与本单所有有效行增长的接收方。每格为物理/有效/字节；最长独立函数用 AST 范围，不把嵌套块相加。JS 匿名 IIFE 外壳不当业务函数。

|文件|原审计|#638（P7 开工前）|#643|候选|候选具名函数最大跨度|
|---|---:|---:|---:|---:|---|
|`veil/core/veil_agent.py`|2526/2205/145055|2524/2203/145051|2437/2121/139353|2388/2081/136570|_execute_tool_call 177|
|`veil/server/web_agent.py`|2255/2076/116312|2255/2076/116312|2239/2060/115150|1151/1046/56483|main 137|
|`desktop/chat.js`|2145/2106/151298|2145/2106/151298|2138/2099/150664|1493/1459/80759|showEvent 125|
|`veil/brain/cognitive_consolidation.py`|1934/1748/94094|1934/1748/94094|1704/1536/81250|1704/1536/81252|run_once 165|
|`veil/windows/windows_interaction.py`|1871/1683/109172|1871/1683/109172|1856/1671/105535|1856/1671/105535|apply_canvas_action 119|
|`veil/system/diagnostics.py`|1862/1581/98109|1862/1581/98109|1862/1581/98109|1844/1564/96479|module_states 249|
|`veil/brain/memory_agent.py`|1644/1369/88543|1644/1369/88543|1509/1254/80907|1509/1254/80907|context 248|
|`veil/brain/experience_memory.py`|1636/1469/92673|1636/1469/92673|1548/1394/86616|1548/1394/86616|_digest 192|
|`veil/brain/event_memory.py`|1523/1351/84303|1523/1351/84303|1428/1256/78495|1428/1256/78495|record 257|
|`veil/autonomy/autonomy.py`|1516/1367/82494|1516/1367/82494|1450/1311/79122|1450/1311/79122|run 111|
|`desktop/workspace-shell.css`|1487/1363/52918|1487/1363/52918|1487/1363/52918|1416/1295/48953|—|
|`desktop/workspace-brain.js`|1332/1211/61078|1332/1211/61078|1326/1205/60200|1296/1173/58151|growthPanel 421|
|`veil/brain/brain_p4_api.py`|1303/1168/62354|1303/1168/62354|898/797/43970|898/797/43970|library 192|
|`veil/brain/learned_context.py`|1263/1088/64783|1263/1088/64783|1210/1049/61828|1188/1031/60606|save_relationship 96|
|`veil/brain/brain_health.py`|1237/1076/64500|1237/1076/64500|1133/981/57967|1133/981/57967|_scan_runtime_logs 209|
|`desktop/chat-life.js`|309/297/46872|309/297/46872|309/297/46838|750/738/48680|renderLife 95|
|`veil/chat/attachment_utils.py`|283/247/12352|283/247/12352|292/254/12795|748/676/32932|render_garden_thread_png 72|
|`desktop/chat.css`|490/449/74040|490/449/74040|490/449/74040|789/751/70997|—|
|`veil/chat/delivery.py`|977/894/58106|977/894/58106|914/832/52466|1195/1076/66105|_deliver_message 127|
|`veil/chat/chat_search.py`|855/747/42016|855/747/42016|870/759/41952|1082/950/53002|search_chat 108|
|`desktop/chat-bubbles.js`|327/317/16926|327/317/16926|327/317/16926|509/498/29878|showMessageActions 66|
|`desktop/chat-inspection.js`|425/420/28229|425/420/28229|431/426/28420|611/599/41452|renderSnapshot 85|
|`veil/persona/persona_versions.py`|75/60/2907|75/60/2907|75/60/2907|241/218/11530|save_peter_page 82|
|`veil/tools/user_notices.py`|341/296/15335|341/296/15335|310/267/14347|487/425/22799|deliver 52|
|`desktop/chat-tool-activity.js`|11/9/925|11/9/925|11/9/925|166/161/13924|updateActivityRow 39|
|`desktop/workspace-shell.js`|394/357/16810|394/357/16810|394/357/16810|520/489/26208|bindServices 139|
|`desktop/wallpaper-crop.js`|92/90/4410|92/90/4410|92/90/4410|217/214/12525|bindAppearance 124|
|`veil/server/chat_timeline.py`|318/273/16154|318/273/16154|318/273/16154|434/393/22180|message_action 107|
|`desktop/chat-model-controls.js`|117/116/4659|117/116/4659|117/116/4659|238/233/10521|bindSelectControls 120|
|`desktop/chat-voice.js`|61/59/4712|61/59/4712|80/77/5427|185/181/11991|finishVoice 29|
|`veil/chat/voice_output.py`|181/158/7761|181/158/7761|187/164/8107|298/263/14153|transcribe_voice 50|
|`desktop/chat-photos.js`|230/222/10800|230/222/10800|225/217/10700|313/303/15155|refreshPhotoStack 47|
|`veil/autonomy/long_tasks.py`|662/607/39153|662/607/39153|716/643/41139|752/674/42755|_update 77|
|`desktop/desktop-visual-system.css`|339/332/44918|339/332/44918|339/332/44918|362/355/44612|—|
|`desktop/desktop-redesign.css`|175/151/17914|175/151/17914|175/151/17914|194/173/16379|—|
|`veil/brain/content_safety.py`|87/66/3677|87/66/3677|89/67/3822|113/87/5232|contains_secret 21|
|`veil/prompts/instructions.py`|116/93/4893|116/93/4893|117/94/4918|134/108/5570|_tool_rows 40|
|`desktop/mobile-bridge.js`|454/442/23042|454/442/23042|454/442/23042|464/452/23543|openNowhere 56|
|`desktop/chat-interactions.js`|419/397/17577|419/397/17577|419/397/17577|424/401/17804|renderReactions 59|
|`desktop/peter-page.js`|585/568/26321|585/568/26321|569/552/25322|573/556/25468|relationshipMeta 81|
|`desktop/chat-archive.js`|202/190/9191|202/190/9191|202/190/9191|205/193/9313|renderKeepsakes 27|
|`veil/tools/host_jobs.py`|322/296/15105|322/296/15105|322/296/15105|326/299/15239|_run 55|
|`desktop/mobile-push-sw.js`|34/31/1653|34/31/1653|34/31/1653|36/33/1771|—|
|`desktop/mobile.css`|293/285/16962|293/285/16962|293/285/16962|295/287/17139|—|
|`veil/integrations/web_tools.py`|482/408/24635|482/408/24635|482/408/24631|484/410/24799|__init__ 60|
|`veil/tools/subagents.py`|677/634/33727|677/634/33698|680/639/34040|682/640/33955|_run_loop 103|

主要接收方：chat-life 展开旧压行，承接日历、经期、日记、便签渲染；attachment_utils 收回同一媒体索引/暂存事务；voice_output 单一转写调用；chat_search 只读工具/上下文投影；persona_versions 管人物文件与版本；delivery 管聊天投递与延后回复；long_tasks 管暂停/恢复事实；user_notices 管通知；聊天主脚本负责输入和调度而非承担磁盘存储。没有为了好看将计数阈值调高。

**依赖复核。** 以下为静态可解析 Python 导入的强连通组件，包含函数体内导入、不等于启动时递归。

- 原审计：content_safety / event_memory / event_story / experience_memory / learned_context / learned_evidence / memory_agent / profile_maintenance / brain_retrieval / recall_judge / recent_experiences / relationship_base / brain_authority / chat_search / delivery / history_compaction / interactions / mcp_turn / request_context / stickers / budget / character_config / browser_tools / github_readonly / mcp_local / mcp_services / web_tools / xiaohongshu_tools / life_records / life_state / virtual_cards / approvals / tool_failures / tools_agent / desktop_icons / windows_interaction；brain_p4_api / cognitive_consolidation / config_registry / diagnostics；autonomy / wake_context。

- #638（P7 开工前）：content_safety / event_memory / event_story / experience_memory / learned_context / learned_evidence / memory_agent / profile_maintenance / brain_retrieval / recall_judge / recent_experiences / relationship_base / brain_authority / chat_search / delivery / history_compaction / interactions / mcp_turn / request_context / stickers / budget / character_config / browser_tools / github_readonly / mcp_local / mcp_services / web_tools / xiaohongshu_tools / life_records / life_state / virtual_cards / approvals / host_execution / host_files / tool_failures / tools_agent / desktop_icons / windows_interaction；brain_p4_api / cognitive_consolidation / config_registry / diagnostics；autonomy / wake_context。

- #643：learned_context / learned_evidence / profile_maintenance / recent_experiences / relationship_base / chat_search / delivery / history_compaction / interactions / request_context / character_config / life_records / life_state / virtual_cards / tools_agent / windows_file_scope；brain_p4_api / cognitive_consolidation / config_registry / diagnostics；event_memory / experience_memory / memory_agent；mcp_local / mcp_services。

- 本候选：learned_context / learned_evidence / profile_maintenance / recent_experiences / relationship_base / chat_search / delivery / history_compaction / interactions / request_context / character_config / life_records / life_state / virtual_cards / tools_agent / windows_file_scope；event_memory / experience_memory / memory_agent；mcp_local / mcp_services。

没有把原有 Brain 事件/记忆、MCP 配置/本地服务及聊天/工具的存量回边冒称消失；server 的入口 wrapper 不是 core 业务导入。原审计的可疑动态探针和广义异常模式是筛查数而非缺陷数：原审计 / #643 / 候选，分别为 1008 / 154, 930 / 139, 925 / 136（探针 / broad-except 首句跳出）。跨业务 private 调用、设备依赖、日志兼容、用户锁与未知副作用不一律删除。

**Q3 反例。** 1,201 行赋值：现有行限拒绝；同样 1,201 个赋值压成一行：门禁通过，但列出 1,201 个语句和最大行长；引入 core→settings_notices：门禁通过、依赖图和人工复查指出；sqlite3 别名 connect：原门禁拒绝；正常挪布置：通过。动态 import、JS/CSS/HTML/模板和真实设备效果没有假装能由此证明。没有新分数、平台、阈值。

**01–04 回查并在 05 收尾。** 01：未派发释放、已派发超时按 attempt 结算；音频翻译按已定独立服务计，换模型改下一请求；保留全局共享总额。02：实际产品工具首屏、后台停止/任务归属、未知副作用确认、备份、真实宿主试题证据沿用原 PR，未复跑收费模型。03：冷恢复不得复活删掉的故事；真实 panel 版本恢复保留，删除只有测试/无消费者的 brain_writer.get_memory、restore_version、brain_events.ledger_count、LearnedContext.rollback_migration；移除 repo_health 两个未读量和对 recent_experiences 的错误“只读”说明。04：显式继续、预算保留、发生在提交前后的重试各有行为测试；移除 3 个会话路径及 1 个子任务路径对自有契约的运行时反射，直接传停止/确认信息。WebTools 接受该契约，并在停止后不发搜索。日历无关键词门槛，有意保留开关、队列、预算和撤销。旧迁移 CLI 无仓外证据不删，生产兼容路径以实际调用而非测试字符串判定。各批独立测试及保留的现场项仍见下方原验收记录。

**尚须现场验收而非程序完工的许诺：** 真机 iPhone 键盘/安全区、锁屏到达与真实订阅投递；真实账号、付费模型账单/推理行为、物理麦克风/桌面接管/打印；不改正式 Peter 或从模拟吞吐推断所有手机性能。P6 的尚未签收项不由这份 05 替签。

本地 Windows 默认 Python 全量：2745 项，成功 2729，跳过 16，耗时 745.966 秒；最后的次级错误写盘再验启动组 4 项。Node 85/85；原生 Electron 在独立桌面通过；增量 Ruff、架构与禁入路径检查通过。本记录不是远端 CI。

### 盲审回归补验

- 手机前台的通知确认只认当前 Hub 启动实例。390 / 430 px Edge 触摸窗口通过真实本机手机网关验证：普通气泡确认已见；聊天上方打开相片大图或原生对话框时，新气泡不会再被确认为已见；关闭弹层后正常确认。更换真实本机 Hub 及端口、复用同一事件编号，从旧页面发来的确认不压掉新提醒，页面重同步以后新气泡正常确认。只检查本地是否应发送的判定，没有发送 Apple 通知。
- 普通聊天的完整状态轮询不再投影实时上下文。手机聊天设置只取同一份说话样例；桌面打开实时上下文立即加载原有诊断，未变的召回文件只读一次尾部，追加后读一次并呈现新内容。用真实手机网关与桌面页面连实际 Hub，普通聊天两端均为 0 次召回尾读、手机设置 0 次、打开上下文后 1 次、等一轮无改动仍 1 次，追加后 2 次。隐藏活动页不重排/绘制列表，展开后继续显示实时记录。
- 桌面 IPC 每条路径在同一张声明表里声明方法、查询规则、可用窗口。原生桌面和手机的批准范围仍独立，不把一端有权做的事开放给另一端。自动对照旧表的 77 条路径 × 查询/方法/窗口共 60,214 项，未放开任何边界；保留主窗口和分离窗口已有的正常用法。不再接受分离窗口空问号、片段等非规范拼法，现有客户端生成的有效查询都含参数。

### 剩余循环依赖的实际边

同一 AST 静态模块图口径；每行源文件只列同一个强连通分量内的直接 import 目标，不把运行时函数引用、跨组件前向边或已删除的 4 模块分量混入。局部 import 仍然是依赖，不用懒加载把它算作消失。

<details>
<summary>16 个模块 / 31 条直接边</summary>

| 源 | 指向同组 |
|---|---|
|`character_config`|`learned_context`, `relationship_base`, `tools_agent`|
|`chat_search`|`interactions`, `life_state`|
|`delivery`|`character_config`, `life_state`, `recent_experiences`, `virtual_cards`|
|`history_compaction`|`life_state`|
|`interactions`|`life_state`|
|`learned_context`|`character_config`, `learned_evidence`, `profile_maintenance`|
|`learned_evidence`|`character_config`|
|`life_records`|`character_config`|
|`life_state`|`character_config`, `life_records`|
|`profile_maintenance`|`learned_evidence`|
|`recent_experiences`|`life_state`|
|`relationship_base`|`character_config`|
|`request_context`|`chat_search`, `delivery`, `history_compaction`, `interactions`, `life_state`, `recent_experiences`, `relationship_base`|
|`tools_agent`|`windows_file_scope`|
|`virtual_cards`|`character_config`|
|`windows_file_scope`|`request_context`|

</details>

<details>
<summary>3 个模块 / 5 条直接边</summary>

| 源 | 指向同组 |
|---|---|
|`event_memory`|`memory_agent`|
|`experience_memory`|`event_memory`, `memory_agent`|
|`memory_agent`|`event_memory`, `experience_memory`|

</details>

<details>
<summary>2 个模块 / 2 条直接边</summary>

| 源 | 指向同组 |
|---|---|
|`mcp_local`|`mcp_services`|
|`mcp_services`|`mcp_local`|

</details>

不为消掉图上的箭头拆成第二个执行器或账本：16 模块组的跨职责长回路可沿 `character_config → tools_agent → windows_file_scope → request_context` 定位，另外两组是事件 / 经历 / 记忆三者和 MCP 本地 / 注册双向协作。

### 前四单：逐项回查

这些是已合版本里的具体调用或用例。合并不等于部署，旧单的付费/设备验收不由本表重签。缩写与原六份审计一致，数字为裁决表引用的原文行。

|工单 / 原发现|可复核的实际路径或行为|本候选结论或范围|
|---|---|---|
|1.1 M BUD-1 BUD-2 · B A3 · X L3<br>B 103；M 224,231；X 61|`tool_turn.py`、`budget.py`、模型路由按 attempt 区分未发/已发未知，S1 在响应结算中断时按该次预留上限记账，后台与 embedding 使用预算路径。用例 `test_sent_plain_reply_is_accounted_once_even_without_usage_or_when_interrupted`、`test_unsent_flat_price_turn_releases_before_callbacks_and_after_tools`、`test_two_timeouts_settle_the_actual_attempt_ids`、`test_bad_usage_settles_only_the_child_reservation`、`test_bad_story_usage_does_not_leave_a_reservation`、`test_embedding_recovery_distinguishes_new_unsent_and_legacy_unknown`、`test_timeout_keeps_search_estimate_and_falls_back_without_leaking_the_key`。|真供应商计费未在本单发送请求；未发／已发未知的反例保留。|
|1.2 M BUD-3 BUD-4 · V 06③<br>M 241,249|在该阶段基底 `veil` 无 `raise_today`。用例 `test_single_grant_covers_daily_and_monthly_only_during_the_run`、`test_chat_and_glance_grants_survive_requests_that_never_leave`、`test_approved_amount_is_not_duplicated_or_carried_over_to_next_day`、`test_translation_uses_its_own_service_outside_the_chat_budget`。|跨角色仍共享现有总账。真缓存、音频独立供应商未测。|
|1.3 M CFG-1 CFG-2 CFG-3 · C B2 B3 · H FE-3.5–6<br>C 174,181；M 125,138,149|`chat_search.py` 从 `cfg.tools.max_result_bytes` 读实际值，旧 `RESULT_BYTES = 8000` 不在；`test_background_dispatch_rejects_a_stale_settings_snapshot`、`test_background_route_and_charge_are_frozen_until_the_next_request`、`test_delegate_follows_chat_unless_explicitly_selected`、`test_background_route_cannot_raise_summary_output_limit`。|本单再查后台及 STT env_file；保留配置、协议、预算边界。|
|1.4 M MDL-1 MDL-2 MDL-3 MDL-4 · C A3 A5.6 C5.2 · V 13<br>V 200；C 130；M 173,185,196,205|`test_switched_route_keeps_tool_receipts_but_not_other_routes_reasoning`、`test_image_fallback_skips_explicit_text_only_without_charging_it`、`test_resetting_to_current_route_preserves_its_continuation_field`；正式 PR 说明暂停归长任务，未另建账本。|保留真实已发请求价格；第三方兼容路由现场未测。|
|1.5 X W1 U1<br>X 29,43|`tests/test_update_main_cmd.py` 新增 `test_checked_revision_does_not_follow_a_new_push`；历史未知与实失败仍分开，#640 新增 `test_real_process_kill_after_effect_keeps_unknown_receipt_and_never_replays`、HTTP 历史核验。|备份后固定版本未走正式升级；未执行正式桌面写入。|
|2.1 M TOOL-1 TOOL-2 · X U2 U3 Q1<br>M 264,274；X 108,109,111|#640 保存过隔离两角色的真 Chat.send 请求：Peter 23=10 干活+13 陪伴、Ghost 22=10+12，日常/工作同数；动态首轮 0，按需展开网页。真实 stdio pong、两套写别名；产品测试 `test_configurable_tool_inventory_and_editor_use_rendered_schema`、`test_native_tools_list_write_append_and_read_without_node`。|上述数量来自隔离真 Chat.send，不能代替正式角色已开外部 MCP 的首轮工具数。|
|2.2 M TOOL-3 · C C1 C3 D7 · X I2<br>C 212,231,275；M 285；X 121|`resume_requested` 原入口在基底已无；`test_readonly_requires_actual_builtin_adapter_not_a_service_hint`、`test_long_task_and_subagent_policy_share_access_metadata`、`test_exact_bytes_do_not_turn_an_unknown_old_append_into_success`、`test_archived_legacy_unknown_append_can_be_verified_by_owner_http_only`、`test_closed_checkpoint_does_not_reinject_interrupted_facts`。|未确认仍由所有者按原操作处理；不自动重做。|
|2.3 M TOOL-4 · C C5.1 · X P5 G1 G2 G3 T1 I1<br>M 293；X 101,102,118,152,156,158|`test_save_and_read_use_the_current_pair_without_stripping_other_names`、`test_managed_collision_follows_each_role_without_renaming_existing_service`、`test_printer_worker_omits_private_error_text_and_rejects_corrupt_proof`；#640 己写新 `user` 角色，历史 `lan` 不是改库。|保留实际打印协议与功能开关；未接物理打印机。|
|2.4 X W2 W3 S1 S4 U4 Q2 G5 · V 17<br>V 216；X 98,99,100,110,124,162,222|#640 新增 `test_repair_refuses_to_replace_bytes_that_changed_after_the_scan`、审批写盘和坏通知的独立负向行为；U4 仓外旧布局 CLI 明确保留。|保留仓外使用未知的迁移 CLI。普通文档无需跑服务，提示词 Markdown 和 Windows 分片不因此跳过。|
|2.5 X §启动与依赖 · P6 #628–636<br>|#641 真 Windows 自主活动 + Docker 成品字节和停止后无迟到产物，`test_real_autonomous_chat_calculates_offline_and_returns_saved_output`、`test_real_container_stop_leaves_no_late_output`；这是恢复受限离线能力，不是复活 OpenCode/旧 Lab 后台执行。|既有付费实测及操作恢复记录见原单；不能代签 P6 F。|
|3.1 B A1 A2 A4 C1 B4 · X S3<br>B 88,94,110,152,175；X 123|#642 真 SQLite，`test_legacy_shadow_is_not_rebuilt_after_restart_or_new_save`、`test_confirmed_delete_can_retry_on_the_memory_panel`、`test_sidecar_migration_never_rebases_unrelated_tampering`；隔离旧版升级后原文、锁、编辑仍在。|未读取或改写正式记忆库。|
|3.2 B B1 B2 C2 · X S2<br>B 133,138,180；X 122|`brain_writer.apply_digest` 在当前事务内对 `_TrackedWrite` 只更新受影响表，旧基线校验保留完整扫描；`test_small_write_only_updates_its_table_and_check_keeps_other_baselines`、`test_legacy_digest_must_verify_before_upgrade`、`test_older_cold_restore_keeps_sqlite_hard_delete`。旧热备导出删除，原始 Markdown 仍有字节兼容用途。|空机器不能凭空知道在旧备份以后发生的删除；本地已有删除标记时不复活。|
|3.3 B A5 B3 B5 B6 · V B2 B3 08 10 C2 C3 05<br>V 68,74,92,104,118,124,158；B 115,143,159,164|`test_approved_edit_cannot_overwrite_a_newer_user_save`、`test_history_trim_does_not_rewrite_the_initial_recall_card`、`test_invalid_stored_dimension_is_reported_in_both_scopes`；档案编辑只规划一次，证据走 SQLite。|保留来源有效性、用户锁与真实资源边界。复查 B A5 的细项见下。|
|3.4 B C3 D E · V C1 C5 04 06② · H HUB-4 迁移<br>V 112,134,152；B 185,206,238|`git grep` 在基底未找到 `_QueryVectorCapture`、`reflection_operations`、`pending_cognition_updates`、`semantic_queued`、`invalidate_evidence_cache`、`_apply_live_evidence_check`。影子账本有重启行为回归。|本单删四个测试独占／无调用的 Brain 辅助入口和 repo_health 两个未读量；真正面板版本恢复保留。|
|3.5 B C4 F · V A2 A3 A4 01 02 B1 09 D1 D3<br>V 28,36,42,48,54,62,98,172,184；B 200,254|`test_library_exact_id_ignores_search_page_and_keeps_real_source`、`test_state_transactions_match_growth_and_daily_details`；桌面端 `direct archive jump is not overwritten`、`empty filter removes old edit controls`、`growth switching blocks stale exports`；#642 Edge 单独记忆页和聊天回查。|旧库正式现场与真实 iPhone 未验。|
|4.1 C A1 A2 A4 A5.1–5 · V A1 C4 C6 03 · H HUB-2<br>V 20,130,140,146；C 114,122,138,146；H 126|#643 `test_desktop_receipt_and_retry`、`test_phone_gateway_receipt_and_retry`、`test_autonomy_holds_text_and_cards_in_one_delivery_order`、`test_context_overflow_keeps_a_ready_bubble_without_starting_adjacent_work`、`test_both_submission_paths_persist_only_one_row_per_id`（隔离浏览器及真实本地 HTTP）。|本单消除 core→settings_notices；存于内存的卡片不承诺崩溃恢复。|
|4.2 C B1 B4 B5 C2 C4 C5.3–6 · B C3 反射<br>C 166,191,199,221,242,254|`test_summary_follows_background_route_capacity`、`test_oversize_last_row_leaves_the_other_rounds_available_to_summarize`、`test_plain_followup_refits_old_history_before_next_dispatch`、`test_explicit_continue_beyond_ten_messages_until_done`、`test_repeated_read_result_still_reaches_the_model`，移除表面硬停不丢原结果。|本单消除确认、回滚、执行停止和子任务四处自有方法反射。修 WebTools 停止契约；已付费结果不作为未发处理。|
|4.3 C D1–D6 D9–D11 §4–6 · V D2 11 12 14 06①<br>V 178,190,194,204；C 269,270,271,272,273,274,277,278,279|`test_wake_context_trims_the_optional_section_not_matching_lab_text`、`test_next_wake_rejects_too_soon_without_rewriting_and_rejects_over_seven_days`；原 `ChatInput.force_reply` 死字段和 Chat 现役同名控制不是一回事。|真实设备系统登录、日程与资源差异不在替身验收内。|
|4.4 X L1 L4 L5 L6 L7 D1 P1 P2 P3 P4 P8<br>X 49,67,79,92,93,94,95,96,97,117,119|`test_life_page_reuses_one_document_for_records_periods_and_old_ticks`、`test_daily_reminder_and_chat_hint_cutoffs_share_the_original_day`、`test_recent_long_tasks_count_distinct_latest_tasks_without_losing_archive`、`test_context_log_sizes_follow_surviving_labels_not_position_or_prose`。|不放开实际自主预算／主权；生活页取一次同份数据。|
|4.5 X L2 P7<br>X 55,120|`test_real_tail_before_delayed_classification_and_budget_opt_out` 与 `test_auto_save_requires_undo_receipt_and_does_not_undo_a_different_revision`；测试真尾读和预算阻断、模型替身。|语义判定不以关键词先筛句，真实模型自然表现未复测。|

**B A5 细目和保留条件。** 凭据过滤归 content_safety，召回估算直接用 core.facts；搜索内部传结构化行，展示文本仍得解析旧记录；锁住的延迟更新与失败共用 recovery_items；Dream 和档案操作保留各自的审批来源，自动改稿先比对 Lan 的原段落及预算；关系选择不再先匹配一遍之后又覆盖。两种后台整理共用 PeriodicBackgroundTick；历史时段健康仍只显示该窗口内的向量异常，整库检查不冒充这段时间；恢复时仍须共用冷锁和检查真实 WAL，不能对正在使用的库签可覆盖；故事允许已有 datetime，经历恢复只认带时区的串，这是不同输入契约，Python 3.11+ 的 fromisoformat 接受 Z。不能把这十项含义简化成“删一段函数”。

**H 定位与例外。** HUB-4.1 的桌面图标 HTTP 入口无仓内 UI 调用；没有仓外脚本退役证据，应按兼容保留，不能拿历史 tidy 恢复脚本当该 HTTP 入口的调用证明。HUB-4.6 二级脱敏诊断文件写失败时，现有日志只记失败类型，不暴露正文，不遮掉原始错误；回归在 test_web.StartupErrorTests。HUB-4.2 控制面移除 migrate_learned，但保留独立迁移 CLI；.3 清 user_typing、memory_available 与未读参数；.5 与 LEG-1.6 的旧桌面配置/启动兼容按实际入口留，不误删正式配置。.6 不把硬件探测失败当 locked。FE-2.1–4 共享通用焦点、节点构造、Markdown 报告与层开关；.5 保留请求传输/response 和界面 JSON 投影的区别；.6 两个挑选器共用 Unicode 分段与单符号校验，心情自有分类、最近项和手势不删；.7–9 统一当前工作区跳转，减掉重复监听，保留原 script 加载顺序。MOB-4.1 按产品裁决保留手机现有头像，不新开素材 API；.2 底部浮控继承键盘与安全区位置。POLL-2.1–3 分别验审批、应用请求与无 Agent 的本机退避；POLL-3 检查可见视图、内容变化、事件订阅，以及生活记录已知结果与丢失贴纸的重新读取。屏幕和物理设备的未知不改成成功。

**截图人工复看。** Edge 同一 1180×800 视口，亮色/暗色各 15 组前后截图。像素通道变化大于 12 的最大差异是实时上下文的内容区；两种诊断页的命令和就绪标识现已显示，事件与健康有 Brain 子导航。原生 Electron 另走四个主题；未把底色差异、动态时间或缺少真 iOS 输入法当成全屏像素相等。手机 390px / 430px 模拟键盘后的保存按钮实测 55×44px。

- [ ] **P7-04 正式版复验**：隔离 Windows 已过桌面页和手机网关的实发、晚报错和重试（Edge，VEIL_REQUIRE_CHAT_UI=1）；真实本地 HTTP 过撤回、重生成未发不丢附件、停止审批、图片与语音；闹钟、日历、普通聊天与工具用本地替身。正式 iPhone、真实推送、正式数据、付费模型未验证。

| 工单 | 隔离环境证据 |
| --- | --- |
| 4.1 输入与投递 | test_chat_send_ui：已实收后 503 不恢复草稿，未发出可重试，同句不同 ID；手机网关中先发图、再补文字，图在确认前后均留在上方，处理期间有回复三点。test_p26_conversation_consistency：普通输入与补话同 ID 只有一条正文和一份状态串。test_virtual_cards：输入期间卡片、文字按序，回执落盘失败不产生半条。test_web：撤回、停止、重生成和附件保留。 |
| 4.2 上下文与退出 | test_tools：溢出只发已写好的气泡，相邻文件操作不执行；重复两次读取都把真实结果给模型。test_history_compaction、test_p26_conversation_consistency：长中文不丢，摘要按窗口适配；补话重算，不发过时草稿。test_autonomy：超过十条、重叠原文按区裁剪、闹钟太近不自动改时。 |
| 4.3 职责与真实入口 | test_web、test_mobile_lan：本地媒体、事件与回执。test_autonomy、test_g2_02_model_routing：瞄一眼可继续，也可主动结束；续跑按原活动记账、输入中回复只入一次；异常后恢复会话状态。保留旧日志读取。 |
| 4.4 生活记录 | test_life_records：23:30、23:50、05:59、06:00；改名读最新、改期不认旧；生活记录、经期和旧打卡共享一次读档，聊天保留最近三个不同任务。test_voice_style：资料、样例、经历开与关按最终标签计。 |
| 4.5 日历约定 | test_calendar_agreements：两轮各取自己的末六条（跨 64 KiB、无尾换行）；跨语言承接、天气无约定、取消、禁用、零预算。判断用本地替身，未据此保证付费模型能识别所有问法。 |

- [ ] **P7-03 现场复验**：先备份，在授权的数据副本上做旧版升级、重启和冷恢复；从桌面记忆页、聊天工具、召回与 Dream 核对同一 ID 的原文、来源、锁、归档、版本与删除。试后页跳转、空筛选、快速切换统计周期、撤回原话及用户锁定。已做隔离 Windows、真实 Edge 和合成旧库验证；正式部署不替代正式数据观察或付费线路验证。替换备份缺失现有删除依据，或仍有可能重新导入已删正文的旧事件账本时，恢复会在改动原数据前拒绝。空机器无法从不含墓碑的旧备份得知后来的删除，不把它当作已验。

- [ ] **自主 Windows 文件与 Lab 复验**：不发聊天消息，等自主唤醒。核查 Peter 能按原权限浏览文件、自主写并运行一份 Python 脚本、把真实计算产物留在桌面、改写或收回以前登记为自己创建的作品。已验证隔离 Windows 和本地 Docker，不替代当前正式实例的自主活动体验。现有原件、隐藏/敏感文件和未授权路径保持原限制；停止离线计算后无迟到产物。

- [ ] **P7-01 旧版回退**：用临时配置验证降级。旧版不认识新允许的输出上限或 token 参数；需要回退时先正常退出并处理完在途请求，单独还原兼容的模型设置，不覆盖回退前新增的聊天和记忆。不要用旧版直接启动仍有新版未结向量预留的账本。 Model protocol options are saved inside models.json; for older binaries restore only the matching pre-upgrade model settings files from the backup, not chat or memory.

- [ ] **P7-01 现场复验**：付费线路实测切换前后价、缓存与实际账单，桌面与手机各验免费转写、翻译、聊天次数和一次授权；Windows 真机回查未确认回执与正式更新两入口。临时角色、假供应商与临时 Git 远端不代签真机、计费、部署或 P6。

- [ ] **P7-02 现场复验**：隔离两角色和本机离线模型覆盖首轮常驻干活 10 项、网页按需、角色别名和真实 stdio 调用。仍须在获准的实际版本复验已授权的真实项目、物理桌面接管及生产中的付费线路；实体打印已有 Lan 单项签收，不代签整套 P6 F；旧平铺迁移接口是否有仓外消费者未能确认，保留。P7 不代签 P6 F。#651 已验与未验范围见 [角色视角验收](#角色视角验收)。

- [ ] **P6 工具收口**：普通聊天和明确工作任务各抓一轮请求，分列常驻通用入口、陪伴入口、按需入口。隔离角色配置离线生成的清单：常驻通用干活 8 个，常驻合计 29 个、全部展开 56 个（未连接第三方 MCP）。列目录、大小、树、按 glob 查找和文件信息共用一个浏览工具；建目录、写、追加、精确修改、删文件共用一个改动工具；文本/文档批读、看图、日志、分身和 MCP 保留。核对主聊天和分身调用、原有日志断点与权限。这个数不是付费验收或上线结果。

- [ ] **旧输出限制与长任务回归**：模型页已不再提供全局回复上限表单；旧的 `output_limits` 仍可能留在后端。用隔离角色保留旧值核对它仍按原额度生效且不会自动清空，再跑一次需要 40 步以上的文件交付和一次重复无变化的读取和一次两个分身同时跑、中途继续聊天的任务；核对实际请求输出额度、项目成果与费用账本。保留旧值时不自动重试或重放已确认操作。后台传入超过 3600 秒的命令、从任意日志偏移读页并停止，确认与前台短命令仍走同一执行器。

P6 v7 E 待 F 与 Lan 验收。只说一句想长期使用的功能，看 Peter 能否自行查资料、写服务、试跑、热接入并立即调用。重启和还原备份后再用一次，停用或移除后核对工具和进程退出。移除保留本地源码。 Windows 回归已覆盖关闭宿主执行后隐藏工具并停止自建直连进程，以及写入后超时或中止仍记录结果未知；真实模型验收仍待 F。

P6 v7 宿主修复（待 Lan 体验验收）：`run_command` 的 `detach=true` 让有意启动的应用/服务在命令正常返回后继续运行；默认受管命令、启动命令失败、超时和交接前的停止都不会释放应用。交接后从应用本身关闭；若在交接中重启，旧任务明确显示状态未确认。子 Agent 的进程始终受管，需要保留的应用交回主任务启动。验证启动成功时，即使应用继承输出管道，Peter 也能及时返回；需要持续记录的服务应将日志写入文件。子 Agent 的 `cwd=.`、`cwd=src` 等相对路径按子 Agent 的项目目录解析。`subagent` 与 `mcp_local` 不再依赖角色配置里写有 `lab` 才能被发现，仍只对当前用户任务和启用了相应宿主/工具开关的角色开放；系统事件和自主唤醒不获得宿主执行。前台默认 120 秒、最高 600 秒；后台没填就不设倒计时，分身按预算、停止信号和任务授权运行。待用真实 Peter 聊天验证显式开应用/服务、默认受管清理、停止/超时清理与带相对 `cwd` 的子 Agent。

P6 v7 D（#632 的隔离验收记录）：已在隔离目录 + 真实 `web_agent` HTTP 入口（`/api/send`、`/api/events`）+ 真实 `deepseek-chat` 模型完成端到端验收：同一轮同时派两个并行子 Agent（`research` 查资料 + `fix-proj` 修复 workspace 外真实 Windows 测试项目）；中途发消息 Peter 立即正常回复且两子任务继续运行未暂停或重跑；停掉 `research` 后其进程树立即终止且不授予续跑权限，`fix-proj` 照常完成 `unittest` 失败→改代码→重跑 `exit_code: 0`（零审批），完成后自动唤醒主对话收回实际测试结果并汇报；验证自主触发/系统事件不可启动子 Agent、`host_execution=false` 角色与 `mode=readonly` 均不可扩权；用量记入共享账本，重启标中断不重放，旧 `delegate_agent.py` 与 `delegate` 工具已彻底删除。正式版仍待 Lan 亲自体验验收。

P6 v7 C2（历史隔离证据）：旧 `windows_files`、`desktop_list`/扫描、`desktop_tidy_*`、`desktop_create_file`、`desktop_read_*`、`desktop_move_to_trash`、`desktop_files` 分组及 `/api/desktop-tidy/revert` 固定清单审批与 UI 已彻底清退；新增通用宿主看图工具 `read_image`（按需展开“桌面控制”后，把本地图片送入模型视觉输入）并保留历史 `desktop_tidy_runs.jsonl` 独立恢复脚本 `scripts/restore_legacy_tidy.py`。待 Lan 体验验收：首轮工具清单无旧文件/审批入口；普通目录读、改、删、整理与恢复全程无逐文件审批卡；发图/让 Peter 看本地图片能真正看见画面内容；预算、自主次数审批和手机通知照常；A/B 后台任务无回归。

历史桌面整理：在仓库根目录运行 `python scripts/restore_legacy_tidy.py --role peter --list`。选中记录后用 `--tidy-id <ID> --dry-run` 预览，确认后改用 `--apply`。脚本只恢复文件且不覆盖现有文件；如果结果还列出 `desktop_icon_snapshot_to_restore`，可把该 ID 交给 Peter，用现有 `restore_desktop_layout` 恢复图标位置。

P6 v7 C1（历史隔离证据）：旧 workbench、maintenance 和 Lab Python 执行入口已从产品清退；Lab 预览/小游戏入口保留，A/B 的宿主命令、真实文件与后台任务保持可用。待 Lan 用真实聊天体验复验：工具清单中不再出现上述旧入口，宿主执行/后台任务无回归，预览作品仍能打开。

P6 v7 B（历史隔离证据）：Windows 产品聊天入口、真实子进程和临时项目验证：同一轮启动两个后台脚本，边聊边查实时输出和状态；停止一个后不再写入，另一个完成并保留文件；完成回执携带实际任务 ID，让 Peter 接着查结果，完成时只有仍有效、未被叫停的原用户任务获得一次接手机会，带原目标继续跑命令；停止、重复通知、普通系统事件及重启恢复不继承宿主权限。设置 `VEIL_HOST_JOB_ACCEPTANCE=1` 跑超过 30 秒的同场景。日志分流保存至 8 MiB，超限显式标记。该轮测试使用固定模型响应，未验付费模型体验。另外复测两处停不干净的边界：输出读取线程任一启动失败都会清理真实子进程；提交尚未登记时按停止，后台命令不会启动；完成回执已接手但聊天还没开始时按停止，也会撤销续跑权限，下一次用户主动发消息仍正常。

P6 v7 交付单 A（宿主执行核心的历史隔离证据）：已在隔离数据 + 真实 `web_agent` 聊天入口 + 真实 `deepseek-chat` 完成盲测（workspace 外真实 Windows Git 仓库读文件→跑原测试非零报错→修改代码→重跑全绿→核对 `git diff` 留盘；workspace 外中文临时目录列/读/写/改/删全程 0 审批；聊天 `/api/stop` 与超时均结束整棵子进程树且标记文件不再增长）。宿主命令仅由启用宿主执行的角色在用户聊天回合使用；系统事件、自主唤醒和旧只读委派不继承宿主访问。
「请求回复」和自动恢复可读取原任务事实，不根据落盘旧记录恢复宿主权限；仍有效的进程内后台任务授权可在真实完成事件时续接。重新生成只重写回复，不重跑宿主操作。
原生文件工具仍保护 VEIL 数据目录；这是文件工具的防误触，不是 OS 隔离。宿主 PowerShell 使用当前 Windows 用户身份，可直接访问该目录；是否让无用户交办的自主唤醒获得宿主执行仍由 Lan 决定。
待 Lan 亲自在真实聊天体验验收：在任意本机项目目录直接让 Peter 查改代码、跑测试并核对无逐文件审批弹窗；旧 `windows_files`/审批链已由 C2 清退；旧工作台/Lab 执行/maintenance 已由 C1 清退，Lab 预览/小游戏入口保留。

P6-2 / P6-3 v5 的旧扫描与固定清单整理条目已由 v7 A/B/C1/C2 取代，历史内容见 Git。

正式运行基线见 [STATUS.md](../STATUS.md)。已有真实记录的基本动作不要求为清单重做；仍有缺口的场景留在下面。

## 本机实际用过什么

2026-12-13 核对正式实例的本地记录与已有真机反馈。这里只写可复核的结果，不公开聊天正文、用户档案或设备标识。

| 功能 | 已有真实使用证据 | 还不能据此确认 |
| --- | --- | --- |
| 双端聊天、引用、撤回、附件、语音 | 正式记录里已有手机和桌面的发言来源，也能查到引用、撤回、附件和语音消息。 | 重新生成、连续撤回、附件是否进入下一轮，以及来源字段是否被 Peter 正确理解，还需按场景看。 |
| iPhone 网页通知 | 维护者已经在 iPhone 上实际收到过 VEIL 通知。 | 本次没重新验证锁屏各类型、前台去重、弹幕格式和通知跳转的所有组合。 |
| 生活记录 | 正式生活页已有日程与待办记录。 | 不能算每周重复、经期显示、静默便签回复和双端同步全过。 |
| 已读回执 #611 | 正式升级后已有多批查看回执写入。 | 核对时新版还没有新的正式对话，不把“已落盘”当成“Peter 下轮已读到”；iPhone 前后台也仍须实机看。 |
| 记忆 #607–#610 | 正式旧版本已有 Dream 和召回运行记录，新版本前有隔离验证。 | 核对时升级后还没有新正式聊天、召回或 Dream 批次。不能用旧运行记录给新版本的长期连续性打勾。 |
| 聊天小组件 #612 | 隔离浏览器里验证了纪念日、热力图、收藏回查、主题和语音倒数。 | 当时还没进入正式版本，也没在 iPhone 真机验收。 |

## 还需验证的场景

- [ ] **工单 01 消息状态（正式体验待验）**：在后台已有工具续轮时从桌面或手机发消息，Peter 可同轮接话、延后或不回，继续原本活动；没有下一轮或下一次请求未成功时，由普通聊天接手且不重复。转写中叫停不应发模型请求；启用静默节律不影响活动页读取；结束输入后迟到的开始信号不应重新挡住回复。该轮隔离验收未动正式 Peter。

- [ ] **A · 心境延续**：聊天、瞄一眼和自主醒来读同一份私笺，既可保留混合感受和独立愿望，也可自然改写或放下。桌面与手机只有实际留下内容的气泡右下角显示小点，原「偷看心情」仍可用；重生成不继承被替换的心笺。以无和好换题、正面余韵、隔夜、无指派和普通闲聊对照实际旧版。分开记录情绪延续、个人意愿和真实行动；真实模型及 iPhone 体验待验。
- [ ] **互动感知（待分端复验）**：自主醒来前听完旧语音、打开转写并重播，系统通知时间在上、动作在下；单次播放不拆两条，下一次真实请求应收到原消息 ID 并可精确回查旧语音；空闲时给 Peter 最新气泡首次贴表情可触发一次普通聊天，允许他不回；撤掉、改贴和旧消息只记录。Peter 只贴表情也应完成当前回复的已读。桌面/手机的「聊天里显示互动通知」只隐藏用户侧系统行，不隐藏 Peter 的上下文。Peter 收藏或给旧消息贴新表情时，启用手机推送的设备在后台可收到带摘录的通知；撤销和重复操作不推送。

- [ ] **后台回合交付（待日常体验）**：Peter 醒来或瞄一眼时继续打字。结束输入后，只收到已经暂存的气泡一次；遇到线路不可用后续跑仍接原活动，普通聊天的输出和审批恢复原样。隔离假供应商已走过失败、重启续跑、暂存发送和回归普通聊天；不为此在正式环境故意制造故障。

- [ ] **聊天日常（待真机体验）**：在一起的日子选择纪念日，另一端看到相同日期和天数；点热力格查当天，关键词命中旧消息并可看前后文。收藏翻句只显示未撤回的收藏，可读原话前后文；票根能回到近七天最热闹的一天。只有两边当天都发过聊天消息才点亮火花。iPhone 在「设置 → 聊天与通知」试四套配色并刷新；播放十秒语音，数字从十秒倒数到零，暂停保留剩余时间，播完回到十秒。

- [ ] **已读回执（#611，待 iPhone 与桌面实用体验）**：让 Peter 连发几条，不打开聊天时保持未读；点进来，只把实际出现在前台视野的消息记为已读。再收一批，旧批状态不变。回复一次后，Peter 下次不再收到上一串的已读标记。

- [ ] **A · 记忆正文取舍（#610，待日常体验）**：用普通聊天重提一件旧事，另一次真的再次发生但理解没变，再补上一条明确的新理解。核对仍是同一事件、重复不进正文、新经历阶段和原话仍可回查；新理解替换旧结论，重启后实际用到。顺手用 trace 修一处故事，确认正文和下一轮召回同步。混在同次聊天里的独立事情不要写进这篇。检查第八段不会强制重写；整理时能看到真实操作而不是旧稿读写；Dream 选中单篇精修时保留阶段和版本。聊天中同时保存记忆并回答时，最终回复完整到达，草稿不自动发送。

- [ ] **A · M4 召回收敛（#608，待日常体验）** 普通聊天和自主醒来回想一件长经历，确认不复读刚说过的原话，仍能看到后来的理解；追问细节时按实际收到的 ID 读取原文和阶段。试一次纠正在超长末段倒数第二句的经历。核对多段故事与压平的近期索引只展示一次，更新过的近期纠正仍可见。核对工具续轮裁掉历史后原话仍可见，纯文本轮无失效读取提示，诊断的节选和用量与最终请求一致。换话题时无关长故事不跟来。

- [ ] **A · 记忆精修 M1–M3（#607，待日常体验）** 同一段聊天里穿插两件事，主动记下一件，等定时整理和 Dream 后查故事、时间线和旧版本。看角色能否跳过已记内容，分开无关经历，把后来的纠正写回原故事，保留有意义的变化和可查来源。核对当前线路及自定义故事指令能返回 JSON 的 story 字段。未涉及日常召回或历史清理。

- [ ] **看屏重读与求回复收口（#605）**：中转失败后换模型并要求回复，再让 Peter 看当前屏幕；窗口读取每次得到当下结果，不报“此前操作已完成”。原消息得到实际回复后等过旧自动续跑时间并重启，不能再次把“要求回复”交给模型或多发气泡；已成功/结果未知的写操作仍不重放，敏感窗口仍按原权限拦截。

- [ ] **聊天引用与重做（#603）**：Peter 引用 Lan 的实际气泡，双端可定位原文；撤回或删除后引用不再展示原文。让 Peter 连续撤回多条两分钟内的消息并核对每条回执。发送附件后新一轮能看到文件名；重生成不读旧回复，保留打印等实际回执，只在有新回复后替换旧气泡。

- [ ] **生活页（#602、#606）**：手机和电脑验收同一份每周待办、经期起止及便签。补记和更正经期后，月历显示实录与今天的周期天数；Peter 只在主动查生活记录时能读到。手机选日创建独立截止日，桌面显示同一张倒计时卡；Peter 从聊天按指定日期创建或改期，两端同步，截止时不发通知。生活页贴便签，Peter 按需查找并留言；原便签下可见回帖，两端均不出现聊天提示或推送。

- [ ] **A · 个性化记忆（#609，待日常体验）** 多次在不同日子自然表现同一种偏好，不直接声明，等 Dream 整理后查看是否学到。再在聊天中明确纠正一次。打开新对话并跑一次隔离自主醒来，核对只看到新习惯、对用户今天的说法让步，不把一次熬夜、一次采购或 Peter 自己的猜测当作长期习惯。核对「他记的你」与手改保护，来源在版本历史，不反复投放原话。

- [ ] **记忆维护闭环（#596）**：按 Peter 实际可见的信息验收：关系栏接近满时让他自己整理，先读到当前条目/ID/作者/来源/容量，再一次合并能改的条目，回执明确腾出或占用了多少字节，Lan 手写与锁定不丢；没有可改条目时一次说清。用桌面改一次事实/成长段落，确认只有实际改动的段落受保护，Peter 仍能整理自己的段落；未完成事项能看到当前全部 ID 与作者，已完成的用 `ongoing_update` 的 list 也能看到；修改 Lan 写的未完成事项也会先弹审批；有聊天证据的笔记作者仍是 Peter，不额外审批；梦境新增、修改、合并都能写入且不丢来源，遇到受保护条目跳过并继续。这一步不能用测试预填的 ID/原文/证据代替。

- [ ] **时间线连贯性（#600）**：离开几小时回来，Peter 第一反应接得上这段时间——知道过了多久、知道你没回，不再把几小时前的晚安当成现在的话重播。连续几次自主醒来没回复时，他的自主消息读起来是在找你/等你，不是自言自语的工作汇报；系统通知或审批唤醒时，他说的话与当前时间、此前经历相关，不像浮在末尾的系统块。请求快照里历史行带本地分钟、15 分钟以上的间隔有分隔线、同一行本轮与下一轮的文本一致；自主 p.s. 每次醒来只出现一份，窗口滚动后事实仍准确。真实体验由 Lan 判定。

- [ ] iPhone 网页通知：从主屏幕打开手机页，在设置开启后发送测试；退出页面，分别验证锁屏普通回复、自主消息、弹幕、弹窗和待确认申请，不合并多条消息。点击通知回到聊天或对应待审批卡，关闭网页通知后不再推送。手机正看聊天并收到了这条，不再弹同一条；锁屏、切页或关掉后仍逐条发，桌面开着不影响。不同安装的订阅不假亮；电脑锁屏/没开桌面壳时手机能收到弹幕、弹窗且不标桌面已显示；已处理的授权点开有说明。普通点开路径保持现状。手机设置可裁剪并保存新图标：先看 Safari 重新添加到主屏幕时的图，再验新安装的锁屏图标；聊天头像和桌宠应不变。

只列还需要验的行为。合并、部署、离线通过、本机用过、Lan 明确验收是不同状态。日常能观察的项目不用专门重演；没有证据的边界不标通过。已经结案、被替代或退役的项目不重复验收。

## 已进入正式版本，待隔离或日常验证

- [ ] **记忆卡理由与设备来源（#592）**：打开一张由事件生成、自身没有写「为什么记」的旧经历卡，记忆详情能看到当初保存的具体理由，不需要迁移或回填；Lan 手写过的理由优先显示且不被覆盖，没有理由或只有「经历整理」流程标签的保持为空。手机和电脑各发一条消息，普通聊天里 Peter 能知道自己最近一条 Lan 消息来自手机还是电脑，连发合批、历史回读、回复中插话、照片和语音都保留各自来源；在隔离实例确认已接收的消息重启后仍保留来源，撤回后回退到上一条，未知来源不猜。自主醒来时能读到最近消息来源与距现在多久、电脑键鼠空闲和锁屏/不可用状态；拿不到键鼠或锁屏事实时按未知处理，不把空闲说成 Lan 不在或已睡。
- [ ] **系统诊断失败视图**：在桌面和手机打开诊断，只看到有记录的失败和明确拒绝，可读原因、按时间/模块筛选、查看关联记录；系统信息同时可看服务与版本、运行环境、桌面及 MCP 连接。待核实及停止提醒不再挡住失败记录，旧回执与防重放仍保留。仍可由 Brain 健康页打开和核查记忆草稿。
- [ ] **手机共用页面**：同一手机入口能打开档案、记忆库及事件、指令、诊断、预算和 MCP。手机修改隔离角色人设后，桌面读取同一份且历史可恢复；手机可切换已安装服务、打开花园/GitHub/小红书网页，并查看同一趟乌有乡旅程及明信片，不暴露程序命令、接口接线或 Windows 维护。手机布局不变。
- [ ] **B4 多角色（[#549](https://github.com/yecays-ai/veil-agent/pull/549)）**：在隔离实例改角色名和用户名，再开分离窗口。确认页面、桌宠、菜单、工具说明、生活筛选和卡片方向一致；旧心情、旧卡片可读，旧聊天正文不改，角色仍不能删除用户记录。Ghost 开发侧已过，不拿正式库改名来验。
- [ ] **B3 自主活动与 Dream（[#548](https://github.com/yecays-ai/veil-agent/pull/548)）**：随日常观察。事件的自主活动证据能回查，晚于事件结束的活动不当作旧证据；成功的花园操作须让具体帖子目标和结果编号同时出现在活动回查、返回聊天摘要和 Dream 实际收到的自主素材；失败不进入成功摘要。是否形成记忆由角色决定，不是有结果就自动写入。新增字段不带整页、截图、凭据或打印原文。
- [ ] **Lab 执行连续性（[#535](https://github.com/yecays-ai/veil-agent/pull/535)）**：用隔离数据验证成功、失败和叫停的状态在工具历史里可见；请求回复不重复执行已完成或结果未确认的动作。同时观察取消日程后不再错误提醒，未送达回合不标为已召回。

## 日常使用还要观察

- [ ] **手机与桌面照片、模型设置（#595、#598）**：隔离手机预览已验收照片组和设置布局；随日常使用确认两端发送照片先显示、刷新仍成组，失败可重发；同名模型可按渠道选择、备用顺序可见、温度与 Top P 的 0 和接口默认分别保存。普通通知和原有开关保存照旧。选模不选直接关，回到原页且保留模型；手机只在点搜索后弹键盘，关闭按钮一直可见。
- [ ] **交付失败收口**：观察失败后手动补回、自动续跑、待会回复和重启；自主接口退出冷却后沿用原编号，消息只送达一次，发不出去不标为完成；窗口捕捉用前后台真窗口核对，读到控件但拿不到截图明确标出；旧会话或撤回后的红字不再串回，已撤回原文不再续跑。到点再次延后不标失败，真正的日历/定时读取失败明确提示；已过期申请留在审批记录，不向聊天或 Peter 的请求重播。网页通知过期重新开启能生成新订阅；录音已不存在时提示重录。


- [ ] **静默失败修复 A（#589 已合并）**：验证：两个不同请求报同一句 429 时聊天里能看到两条失败；同一事件重复送达仍只显示一次；连续同类提示显示重复次数而不是消失。断网或申请接口 503 时，“需要你决定”、可操作软件、Brain 召回轮次、共同经历显示“没读到/重试”而不是空列表或“暂无”；原有内容仍保留。已批准软件记录文件损坏后再批准一个软件，原授权列表不会被清空，界面给出读取失败提示。

- [ ] **看屏失败归因（[#586](https://github.com/yecays-ai/veil-agent/pull/586)）**：连续 3 天在自主唤醒/瞄一眼中观察：锁屏、UAC、密码管理器和只有桌面的场景显示「已降级」，未看到内容不记为成功；实际识别失败或超时仍显示原因；按工具调用 ID 核对每次开始都有收尾；醒来提到「你刚才在做什么」时不卡住、不报错。

- [ ] **召回尾巴（[#586](https://github.com/yecays-ai/veil-agent/pull/586)）**： 3 天用同一份 `data/peter/recall-diagnostics.jsonl` 复测：回复前同步等待 p90 ≤1.5s、注入记忆轮次占比 ≥40%。本机 2.5s 判官超时只把 p99 收到 3.73s，合计 p90 仍 2.12s，预计需另单评估其它手段。

- [ ] **关系底座与记忆分区容量（[#568](https://github.com/yecays-ai/veil-agent/pull/568)）**：正常聊天几轮，在请求快照/召回诊断确认关系底座选中条目覆盖当前全部 confirmed 条目、不再出现 `reason=space` 的整条丢弃；把任一记忆分区写到接近上限后，Peter 下一次写入的回执能说明已用/上限字节数，写不下时提示原地合并或改写而不是反复追加（事实、成长与关系用现行 `profile_edit`；未完成事项用 `ongoing_update`）；确认 Lan 手改/锁定条目、跨区否决和证据降级仍照旧生效。

- [ ] **聊天气泡与自动翻译（[#567](https://github.com/yecays-ai/veil-agent/pull/567)）**：桌面和手机都能在「设置 → 聊天与通知」开关；启用时显示同一气泡的浅灰译文，关闭即恢复只显示原文，手机须用已接翻译的正式入口实测；中英混写的英文部分可译，中文原词保留。回复时头像旁的三点与正常气泡样式一致；输入框为空时原发送位置可以停止，已有草稿时可以继续发或从三点旁停止，停止不误伤下一条。

- [ ] **召回同步等待（[#569](https://github.com/yecays-ai/veil-agent/pull/569)）**：在普通聊天里对比回复前的同步等待是否明显变短（本机基线：等待 embedding 中位数 1.55s、判官中位数 1.61s、合计 3.38s）；连续对话应比长时间停顿后的第一条更快，停顿后第一条仍可能付一次连接握手。判官开关、判官选空不强行回填、短问句照常翻旧事等既有行为不变。

- [ ] **运行记录定向修复、花园分组与醒来电脑动静**：实机体验确认：(1) 开乌有乡、花园等 MCP 后切 Vertex/Gemini 线路不再因 Schema 缺 `type` 报错；(2) `--config-root` / `--data-dir` 实例下工作台可正常读取实例 `.env` 与工作区，不再报“没有 API Key”；(3) 自主活动正常收尾后（即使中途有个别工具报错），下一轮可正常重复调用只读 MCP 查询（`where_am_i`/`look_around`/`list_threads` 等），真实写操作与未确认结果仍受防重放保护；(4) 仅 VEIL 在前台、其余窗口最小化时看屏不再谎报“受保护窗口”，报错不复读；诊断页不再双倍记错且正确显示启动时间与分支提交；(5) 「花园其他」不再报超预算警告，桌游与牌桌工具归入 `garden_games`；(6) 自主醒来上下文能看到上次电脑键鼠动静、锁屏状态及最近消息来源，由角色自行判断你是否在电脑前。

- [ ] **看屏、桌面交互、MCP 与 UI 体验修复**：实机体验确认：(1) 暂停「自主活动」后开启「瞄一眼」，状态不再显示“全局自主活动暂停中”且能正常触发看屏；普通聊天中让 Peter 看浏览器页面可正常截到图；窗口标题或普通控件文案含 `api_key`、`密码`、`支付宝` 不再整窗判瞎，真密码框与付款确认仍被拦截。(2) Peter 在桌面创建 `.json`/`.csv`/`.html`/`.svg` 等文件后可自行读取，且支持读取 `.webp`/`.gif`；Peter 新建的文件被 Lan 原地保存后仍可改写或移入 Lab 回收站；替换成的另一份文件和超限文件不会被改动；桌面 `config`/`settings`/`profile` 文件或目录可见，`.env` 与 `.key` 仍隐藏。(3) 明确授权输入的软件可正常在普通输入框及搜索框打字，旧授权不会自动扩权，地址栏/文件路径框及发送保存确认仍受控。(4) MCP 总开关关闭时，旧设置迁移不会重新打开它；小红书读取偶发超时或中途停止后可在短冷却后自动恢复，不再必须重启 VEIL。(5) Brain 记忆库删除按钮与确认文案直白为「删除」；关闭后台巩固时仍可点「立即运行一次巩固」；诊断「启用定期巡检」与「仅手动检查」不冲突；Lan 点完成直接记录为手动完成，Peter 仍须提供完成依据；设置页「模型」「外观」默认展开。

- [ ] **合并减法收口（#558）**：隔离或正常使用时确认工作检查点跨多轮调查任务不丢失；桌面三分组侧栏、诊断提示点与活动分栏开关正常；记忆读写、归档恢复及备份回填（不复活已永久删除记忆及其关联日志/事件源）无退化。

- [ ] **桌面入口（#556）**：正常使用时确认关系与认知页（含独立窗）原处保存；从诊断、聊天或记忆打开链接时出现对应记录，而不是停在原处。遇到保存冲突时有明确提示且保留未提交内容。

- [ ] **G2-03 历史备份**：先取得具体角色、反馈 ID 和位置的只读授权后，核对脱敏清点及受影响代次。Lan 分别确认替换与最终清除。程序验证一份净化备份能恢复，记录旧原件已清除的范围及外部未覆盖项。合成验证不能替代这项真实验收。

- [ ] **G2-02 自主选模与故障续跑**：在隔离环境配置授权候选后验证：可在电脑和手机的「模型 → 自动备用模型」按顺序添加现有模型；无需登记工具或图片能力，授权线路直接收到原请求；接口返回 401 或限流等错误时按顺序试授权备用，同一请求最多三条线路，并保留跨重启冷却（不做付费探测）；未授权但有 Key 的模型、已撤销授权的模型不派发；角色通过 `model_routing` 临时切模后不改长期默认；中途中转与全候选失败重启续接后，原任务工具回执和预算账本一致，已成功和结果未知工具不重跑，用户叫停或撤销后停止自动续接。手选模型不因旧工具能力标记而被本机拦下；主动发图和已开启的瞄一眼把新图交给当前模型；不需要再调一个「文字/图片」选项，真拒图时不去图，已授权的备用也收到同一份原图。瞄一眼已确认送达弹幕和气泡时，不多跑一次模型、不出现失败提示；轨迹按已确认送达与实际阻塞分别显示，部分完成和搁置不标失败；明确要求继续的动作和真实故障不报假成功。验收同一轮能复查已授权的窗口，凭据与登录态等保护不放宽。

- [ ] **G2-01 维护闭环**：以合成服务和任务验证巡检、整理失败/进度与恢复均不进入聊天，重开亦然；侧栏诊断始终可打开，待操作时显示标记，手机只看工具回执，桌面在相应回执展开核实，维护提醒可单独停止。已记录的拒绝保留真实原因，不从同轮其他工具的审批猜结果；诊断技术证据可在一份脱敏报告中查阅。Brain 巡检的全库扫描不受日期输入影响，历史范围、排程和报告按需打开；手机看历史报告时，在电脑另跑全库扫描，手机预览和复制仍对应所看日期。待人工记忆条目直接打开具体草稿清单，可查看原因、定位原记忆或关闭不采用的草稿，不覆盖正式记忆。未知操作保留目标；可证明的完整 Lab 文件写入先只读核对，其他操作有人工核实依据后才解除相应限制。观察正常聊天、工具和记忆不退化，巡检不额外发起模型请求。另用隔离假数据确认：不用打开诊断页，后台仍能同步已提交的反馈删除、核实有据可查的 Lab 写入并刷新诊断提醒。损坏账本与反馈派生状态只在副本验证，历史备份原文清除另行验收。

- [ ] **开关与审批（[#545](https://github.com/yecays-ai/veil-agent/pull/545)、[#547](https://github.com/yecays-ai/veil-agent/pull/547)）**：本机已有发出申请记录，不代表整套审批已验收。30 秒内连改三项，只醒一次，通知列出三项，不冒充聊天、不看屏、不改原闹钟；同值不触发。申请可在输入框上方处理，同意与拒绝及时回到聊天及后续上下文。获批的 MCP 保持开启直到手动关闭；拒绝不改开关；DeepSeek 直连通知不应报 400。
- [ ] **预算和唤醒（[#529](https://github.com/yecays-ai/veil-agent/pull/529)、[#547](https://github.com/yecays-ai/veil-agent/pull/547)）**：实际调整每日金额或次数后确认独立生效，下一次醒来按剩余额度和剩余次数分配。临时预算只给获批的那一轮；额外醒一次只给当天、不加钱、不改长期上限。普通聊天能看到用量，Peter 可决定是否申请，最后一次自然醒仍可申请；不把查询当成申请。
- [ ] **打印（[#541](https://github.com/yecays-ai/veil-agent/pull/541)、[#547](https://github.com/yecays-ai/veil-agent/pull/547)）**：本机已有预览和提交成功记录，不再要求验「工具能不能调」。还看纸上图片、字号和留白；屏幕只显示提交结果，不先泄露纸条内容。下一轮能接着说刚打的内容，较久后能按原件编号回查，不重打、不因关闭服务丢失原稿。
- [ ] **提醒与消息连续性**：输入中不抢话；普通聊天和自主醒来的多行文字自然拆泡，贴纸或卡片不吃掉后面的文字。弹幕/瞄一眼和审批回执随时间线进后续上下文。今日一次性待办应比循环项容易被看见；到点提醒只发一次，离线补提醒不反复发；上下文裁剪后仍保留提醒缘由。观察实际收到的消息，不为验收而频繁手动触发。
- [ ] **经历整理与 Dream**：自然触发的经历整理能推进，无法核实来源的草稿可在归档记录中回查，不逐条弹确认、不补写正式记忆；锁定草稿不阻塞后续。Dream 带入少量旧记忆和久未活跃的 open 事件，只有可核实的明确结束证据且事件未变化才结案；临近满额时可整合 growth/relationship，手改、锁定、版本历史保留。九条记忆提示仍可恢复默认；修改或移除近期经历后不再用旧正文，重开仍能按需回查旧阶段。真机验收不删真实记忆。
- [ ] **打包更新（#458 / #513）**：只在下次正常升级观察；失败保留可用版本、重新打开仍能启动。不为了清单单独重装。供应商高级参数只核实际使用的接口，不重复验整页。

## 已从日常清单移出

- 本机已见贴纸、弹窗、生活记录、聊天回查、GitHub 只读和花园使用结果，不再要求重走基础功能；这不等于附带的每个异常分支或 B3 的新证据链均已验收。
- 退役 QQ/邮箱/Codex 监视、旧 P7 自动注入、重复的旧阶段检查表和已经完成的隔离工单不再列为待验。尚未立项的手机端和已暂缓的旧方向，也不是本轮验收任务。

## 不属于日常验收

正式历史恢复、重建向量、部署或有删改的维护单独授权。先用副本或 dry-run 核对，保留备份与回退。不为验收重写正式库，也不因为本轮整理重开旧恢复工单。

## 历史

<a id="b-11-自主闲暇自然联想p6-s6-2--工单-463"></a>

旧报告和工单的章节号指向整理前的清单，不是新验收任务：[§0.2 基础体验与缺陷闭环](https://github.com/yecays-ai/veil-agent/blob/89971eb5e1c6e0f2ac3e5bf3f492823e24d60e7b/docs/ACCEPTANCE.md#L158-L165)、[§3 B-11 自主闲暇自然联想（工单 463）](https://github.com/yecays-ai/veil-agent/blob/89971eb5e1c6e0f2ac3e5bf3f492823e24d60e7b/docs/ACCEPTANCE.md#L363-L373)、[§3 B-13 后台认知巩固验收](https://github.com/yecays-ai/veil-agent/blob/89971eb5e1c6e0f2ac3e5bf3f492823e24d60e7b/docs/ACCEPTANCE.md#L383-L395)。

[整理前完整清单（含 B-11、自验、暂缓和历史通过记录）](https://github.com/yecays-ai/veil-agent/blob/89971eb5e1c6e0f2ac3e5bf3f492823e24d60e7b/docs/ACCEPTANCE.md)；当前进度见 [STATUS.md](../STATUS.md)，交接见 [HANDOFF.md](../HANDOFF.md)。

For the shared private note, a wake records the current note (or explicit release) before a pending bubble is published; the bubble is an inspection marker, not the only copy. A rollback to a build before this change still reads wake notes and releases, but will not carry a card-only ordinary-chat note into context. Its text remains in the original timeline record and is readable again after updating.
