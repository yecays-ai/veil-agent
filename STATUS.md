# 当前状态

## 正式运行

- **2026-12-26 22:59 部署**：正式运行版本为 `ea57b1b6`（含 [#719](https://github.com/yecays-ai/veil-agent/pull/719)–[#723](https://github.com/yecays-ai/veil-agent/pull/723)）；冷备成功，桌面及手机 HTTPS ready，订阅授权和模型列表正常。#724、#725 已合并、未部署；礼物、转账、删除提示与日历仍按验收清单观察。
- **用户签收**：12-26 Lan 实际查看新版电脑与手机界面并提供真实截图，确认新版视觉方向；07:27 Lan 确认新版聊天正常、悄悄话需 Peter 主动打开才能查看正文、账本正常；桌面语音唤醒已真机成功执行放歌（其余语音唤醒体验边界单列于验收清单）。此前实体打印、QQ 基本私聊与说说、原生听音和重听通知、网易云播放、VPN 连接、淘宝到扫码待付款订单、跨日心境延续均有真实反馈；完整验收边界见 [验收清单](docs/ACCEPTANCE.md)。

## 当前进度

- **Lan’s Footprints（iPhone）**　多 App 打开和前台离开已在独立入口实测。Wi-Fi 锁屏感知已在拔线状态下从已信任的 iPhone 读取锁定与解锁，核对独立入口的时间线。手机独立时间线按自然日折叠；仅角色主动查 check_phone 时可读，默认最近3条，可翻昨天；不进入聊天框或自动请求上下文，不另唤醒。12-27 正式部署 #737，Lan 真机已验证 App 与电量同步上报；无线锁屏组件已安装，待开启验收。同一 App 记录附当时电量及充电状态。双人统计小组件使用已记录的 App 区间、VEIL 前台/聊天页停留和自主工具记录；角色通过 check_phone 的 stats 与 my_log 的 today_stats 按需查询。快捷指令共用原配对上报地址，支持“记录 名称 内容”扩展纯文本事实，按 topic 查询。 手机截图申请 #742 已部署且真机图片送达正式聊天；本次收尾改为只发手机通知，用户在当前 App 点控制中心的「同意查岗」再确认，无需进入聊天或点击审批卡。图片复用原媒体链路，独立审批回执不进入聊天或额外唤醒；配对后两项手机工具常驻。新通知展示待真机验收。 #746 在原地址上接入按角色授权的长期日统计与睡眠托付。足迹可查周、月和自选区间，连续睡眠自动计入，多段待确认。隔离 iPhone 已验证旧快捷指令、按来源核对步数、日结重读和停用拒收。日常清单优先重读近三日，每批至多 32 项，轮转补历史缺口。新睡眠记录在正常自主活动中提供最近一晚与两周分段均值、覆盖晚数，是否联系由角色决定。约定复查需先查到覆盖最新完整夜的统计，关联消息写入后才完成。明确托付未送达时保留，不另发定时系统消息。新清单未上真机，未合并、未部署。
- **模型与用量**　#723 的订阅聊天已真机签收，#726 已合入文本用途的订阅计费。费用与路由复审修复了活动串用聊天线路、切模预留、跨日结算、生图叫停、重复故障切换和失败回执。已用隔离账本与模拟接口验证，待合并、部署及实际体验验收。
- **双端前端（[#702](https://github.com/yecays-ai/veil-agent/pull/702)、[#706](https://github.com/yecays-ai/veil-agent/pull/706)、[#710](https://github.com/yecays-ai/veil-agent/pull/710)、[#712](https://github.com/yecays-ai/veil-agent/pull/712)，已部署）**：桌面与手机共享聊天及业务底座；手机桌面、Dock、壁纸、小组件和安全区独立，账本通过原 API 接入。旧聊天 HTML、重复 CSS 和被替代的前端路径退役。[#741](https://github.com/yecays-ai/veil-agent/pull/741) 已隔离验证礼物预览、切页草稿、收藏与已读、聊天搜索、独立主页、日历和账本跨端同步、窄屏活动页及并发编辑保护，待合并与真机验收。工具/已读回执、引用、重生成、批量删除、双向拍一拍、备注、签名、拉黑、收藏、悄悄话、语音及通知均接入；新版聊天和悄悄话已由 Lan 签收，其余细分边界周五整理，不以自动测试代替体验。
- **记忆与自主活动（[#704](https://github.com/yecays-ai/veil-agent/pull/704)、[#707](https://github.com/yecays-ai/veil-agent/pull/707)、[#708](https://github.com/yecays-ai/veil-agent/pull/708)、[#714](https://github.com/yecays-ai/veil-agent/pull/714)、[#718](https://github.com/yecays-ai/veil-agent/pull/718)，已部署）**：恢复自然联想，自动经历整理不再受普通聊天输出上限约束，截断可缩批恢复；保留自然段及同一事件连续性，诊断区分 embedding 等待与请求未发送原因。#714 完成角色解耦、账本依赖对齐、自主活动拆分与历史工单清理；#718 增强自主唤醒召回线索、补齐周待办跨日跟进闭环并优化沉默提示。新一轮修复已在隔离环境验证经历按输入窗口分批、断点续读、Dream 截断恢复、跨日计次和自主活动衔接，尚未部署。2027-01-01 随正常使用复查。
- **工具（[#701](https://github.com/yecays-ai/veil-agent/pull/701)、[#703](https://github.com/yecays-ai/veil-agent/pull/703)、[#709](https://github.com/yecays-ai/veil-agent/pull/709)、[#717](https://github.com/yecays-ai/veil-agent/pull/717)，已部署）**：普通组直接展开，大目录按定义预算选择；MCP 生命周期、Hub 相册清理与语音并发归一；Peter 自选内置真实工具名，取消运行时别名层；#717 优化通用桌面工具执行效率与观察边界。旧记录读取与副作用防重放兼容保留，权限与分组不变。后续维护已隔离验证执行结果与回执裁剪分开记录、聊天插话按当前批次结算、分泡中途停止保留已发部分，尚未部署。
- **普通窗口与上下文（[#699](https://github.com/yecays-ai/veil-agent/pull/699)、[#700](https://github.com/yecays-ai/veil-agent/pull/700)，已部署）**：退役常驻 PNG 桌宠；保留 Electron 普通窗口、任务栏、最小化、通知区。滚动摘要不再累积，旧图以聊天 ID 供回查；同模型正式观察输入与费用各约减 39%，模型等待约减 51%，缓存随后恢复。
- **共同账本（[#698](https://github.com/yecays-ai/veil-agent/pull/698) 及新版前端，已部署）**：收支与选择的账户余额联动，手动校准不改流水；普通记账静默投影，零钱奖励触发既有通知唤醒。API 消耗只读原费用记录，不重复计费，不涉及真实支付；Lan 已确认新版账本正常。后续修订已隔离验证双端流水与分类改删、小票与欠款目标、历史转账收退与回执恢复、跨月刷新和年报明细、费用分类对账及 JSON 重导，未部署。
- **执行平台与媒体**：Chrome Bridge、官方 GitHub MCP、Windows 通用控制、原音优先与后台转写已部署；真实使用与未验边界集中在验收清单。小红书自动浏览按 Lan 当前决定暂停。电脑端可选本地语音唤醒（[#715](https://github.com/yecays-ai/veil-agent/pull/715)、[#716](https://github.com/yecays-ai/veil-agent/pull/716)）已部署并真机成功执行放歌，剩余体验边界见验收清单；手机语音唤醒、通话及未来 3D 桌宠尚未施工。

## 历史

- [2026-12-25 #710 合并时的旧状态及详细证据](https://github.com/yecays-ai/veil-agent/blob/685d3bb7074d6f258cf2fceae3d7217d653d1e76/STATUS.md)。
- [2026-12-24 更新前状态与详细统计](https://github.com/yecays-ai/veil-agent/blob/675ce041a8d3e8c4c87cd5e171d140bfa0d0e621/STATUS.md)。
- [2026-12-22 清理前状态及旧施工记录](https://github.com/yecays-ai/veil-agent/blob/e4399bd1cf455580291683d7b7da4450e1c5834c/STATUS.md)。
