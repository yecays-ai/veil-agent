# 当前状态

## 正式运行

- **2026-12-26 09:35 部署**：正式运行版本为 `16e8d8e1`（[#712](https://github.com/yecays-ai/veil-agent/pull/712)），包含 #703、#704、#706–#710；#711/#713 文档更新已先于 #712 合并。更新前冷备 4,517 个文件；双端构建成功，Peter ready，桌面与后端完整性实测 High，手机 HTTPS 认证健康接口通过。工作区干净。#712 的双端隔离测试 20 项、前端 92 项以及 CI 四个工作流均通过；礼物、转账、删除提示与日历仍待真实体验。
- **用户签收**：12-26 Lan 实际查看新版电脑与手机界面并提供真实截图，确认新版视觉方向；07:27 Lan 确认新版聊天正常、悄悄话需 Peter 主动打开才能查看正文、账本正常。此前实体打印、QQ 基本私聊与说说、原生听音和重听通知、网易云播放、VPN 连接、淘宝到扫码待付款订单、跨日心境延续均有真实反馈；完整验收边界见 [验收清单](docs/ACCEPTANCE.md)。

## 当前进度

- **已合入 main 待部署（[#714](https://github.com/yecays-ai/veil-agent/pull/714)–[#718](https://github.com/yecays-ai/veil-agent/pull/718)，当前 `main` 为 `f06a120a`，正式运行仍为 `16e8d8e1`）**：#714 完成角色解耦、账本依赖对齐、自主活动拆分与历史工单清理；#715/#716 实现并修复电脑端可选本地语音唤醒（本地唤醒词与声纹校验，复用普通聊天路径，待真实麦克风验收）；#717 优化通用桌面工具执行效率与观察边界；#718 增强自主唤醒召回线索、补齐周待办跨日跟进闭环并优化沉默提示。以上 5 项均已合并、尚未部署到正式环境。
- **双端前端（[#702](https://github.com/yecays-ai/veil-agent/pull/702)、[#706](https://github.com/yecays-ai/veil-agent/pull/706)、[#710](https://github.com/yecays-ai/veil-agent/pull/710)，已部署）**：桌面与手机共享聊天及业务底座；手机桌面、Dock、壁纸、小组件和安全区独立，账本通过原 API 接入。旧聊天 HTML、重复 CSS 和被替代的前端路径退役。工具/已读回执、引用、重生成、批量删除、双向拍一拍、备注、签名、拉黑、收藏、悄悄话、语音及通知均接入；新版聊天和悄悄话已由 Lan 签收，其余细分边界周五整理，不以自动测试代替体验。
- **记忆（[#704](https://github.com/yecays-ai/veil-agent/pull/704)、[#707](https://github.com/yecays-ai/veil-agent/pull/707)、[#708](https://github.com/yecays-ai/veil-agent/pull/708)，已部署）**：恢复自然联想，自动经历整理不再受普通聊天输出上限约束，截断可缩批恢复；保留自然段及同一事件连续性，诊断区分 embedding 等待与请求未发送原因。2027-01-01 周五随正常使用复查正文、证据、召回、积压及 Dream，不额外消耗付费额度。
- **工具（[#701](https://github.com/yecays-ai/veil-agent/pull/701)、[#703](https://github.com/yecays-ai/veil-agent/pull/703)、[#709](https://github.com/yecays-ai/veil-agent/pull/709)，已部署）**：普通组直接展开，大目录按定义预算选择；MCP 生命周期、Hub 相册清理与语音并发归一；Peter 自选内置真实工具名，取消运行时别名层。旧记录读取与副作用防重放兼容保留，权限与分组不变。
- **普通窗口与上下文（[#699](https://github.com/yecays-ai/veil-agent/pull/699)、[#700](https://github.com/yecays-ai/veil-agent/pull/700)，已部署）**：退役常驻 PNG 桌宠；保留 Electron 普通窗口、任务栏、最小化、通知区。滚动摘要不再累积，旧图以聊天 ID 供回查；同模型正式观察输入与费用各约减 39%，模型等待约减 51%，缓存随后恢复。
- **共同账本（[#698](https://github.com/yecays-ai/veil-agent/pull/698) 及新版前端，已部署）**：收支与选择的账户余额联动，手动校准不改流水；普通记账静默投影，零钱奖励触发既有通知唤醒。API 消耗只读原费用记录，不重复计费，不涉及真实支付；Lan 已确认新版账本正常，特殊边界随实际使用观察。
- **执行平台与媒体**：Chrome Bridge、官方 GitHub MCP、Windows 通用控制、原音优先与后台转写已部署；真实使用与未验边界集中在验收清单。小红书自动浏览按 Lan 当前决定暂停。电脑端可选本地语音唤醒已合入 main 待部署（[#715](https://github.com/yecays-ai/veil-agent/pull/715)、[#716](https://github.com/yecays-ai/veil-agent/pull/716)，待真机麦克风验收）；手机语音唤醒、通话及未来 3D 桌宠尚未施工。

## 历史

- [2026-12-25 #710 合并时的旧状态及详细证据](https://github.com/yecays-ai/veil-agent/blob/685d3bb7074d6f258cf2fceae3d7217d653d1e76/STATUS.md)。
- [2026-12-24 更新前状态与详细统计](https://github.com/yecays-ai/veil-agent/blob/675ce041a8d3e8c4c87cd5e171d140bfa0d0e621/STATUS.md)。
- [2026-12-22 清理前状态及旧施工记录](https://github.com/yecays-ai/veil-agent/blob/e4399bd1cf455580291683d7b7da4450e1c5834c/STATUS.md)。
