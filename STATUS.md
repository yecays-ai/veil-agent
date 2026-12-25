# 当前状态

## 正式运行

- **2026-12-25 14:13 核对**：正式源码为 `e38fd8f9`（[#702](https://github.com/yecays-ai/veil-agent/pull/702)），已合并并通过正式更新流程部署。4,394 个文件冷备成功，桌面构建版本与源码一致，Peter ready；手机 HTTPS 重新启动，主页、聊天及 JS 资产均 200。
- **用户签收**：实体打印、QQ 基本私聊与说说、原生听音和重听通知、网易云播放、VPN 连接、淘宝到扫码待付款订单、跨日心境延续均有独立真实反馈。各功能最终签收范围与未验边界见 [验收清单](docs/ACCEPTANCE.md)。

## 当前进度

- **工具展开与校验异常（[#701](https://github.com/yecays-ai/veil-agent/pull/701)，已部署）**：取消目录固定三项限制，保留定义大小和权限边界；普通组不受目录选项限制。钱包及账本可恢复拒绝由通用执行入口返回模型；未知结果与预算/存储硬故障仍独立处理。隔离 211 项通过，真实后续使用待观察。

- **普通桌面窗口（[#699](https://github.com/yecays-ai/veil-agent/pull/699)，80d2272e 已部署）**：保留 Electron，删除旧 PNG 桌宠和独立 HTML 菜单，窗口默认不置顶、正常任务栏与最小化/恢复，原生通知区保留打开聊天、活动、设置、完整退出。正式 Peter ready，窗口非置顶、非工具窗、可最小化，高完整性保留；独立样机实测与隔离验证见 [桌面说明](desktop/README.md)。未来 3D 桌宠走同一聊天启动入口。
- **上下文滚动（[#700](https://github.com/yecays-ai/veil-agent/pull/700)，46a0b8c3 已部署）**：只注入最新退出原文窗口的一个 20 轮摘要块，最近两批保留图片，旧图仅留聊天 ID 供检索。正式普通聊天输入与费用的同模型观察各约减 39%，模型等待约减 51%；缓存随后恢复。

- **共同账本（[#698](https://github.com/yecays-ai/veil-agent/pull/698)，8471c5ea 已部署）**：各账户收支与余额联动，默认支付宝只是账面账户；手动校准不改流水。普通收支写互动时间线但不唤醒，用户奖励零钱走原通知唤醒。账本及 API 预算共用单一入口、不重复计费，不涉及真实支付。新版独立账本在候选进一步收敛，待上线后体验签收。
- **聊天与媒体（[#680](https://github.com/yecays-ai/veil-agent/pull/680)、[#688](https://github.com/yecays-ai/veil-agent/pull/688)、[#690](https://github.com/yecays-ai/veil-agent/pull/690)、[#691](https://github.com/yecays-ai/veil-agent/pull/691)，已部署）**：收敛消息处理读取、输入归属、语音即时显示与交互回执；统一 OpenAI 兼容和 Gemini 原生协议、原音优先、后台转写、PDF/视频/YouTube、可选生图及脸部参考。工作区共用页面、删重叠 CSS，#691 生产净减 223 行。真实原音与重听已签收，剩余模型线路、双端布局、通知边界随实际使用验收。
- **执行平台（[#684](https://github.com/yecays-ai/veil-agent/pull/684)、[#687](https://github.com/yecays-ai/veil-agent/pull/687)、[#689](https://github.com/yecays-ai/veil-agent/pull/689)、[#692](https://github.com/yecays-ai/veil-agent/pull/692)、[#694](https://github.com/yecays-ai/veil-agent/pull/694)，已部署）**：真实 Chrome Bridge 21 项、官方 GitHub MCP 91 项按需发现、通用桌面控制与原生普通输入；旧浏览器、Guest、只读 GitHub、旧小红书侧车、Lab Docker Python 已移除。#694 原生输入、UIA 选择、QQ 已确认未读轮询、图片附言与转账/礼物体验已随主线部署，不是本地候选。普通操作按授权直接执行；敏感写入、真实付款、主线合并保留原边界。已真实操作网易云、VPN、浏览器、GitHub 读取，剩余细分场景见验收清单。
- **Brain、Dream 与数据维护（[#681](https://github.com/yecays-ai/veil-agent/pull/681)、[#682](https://github.com/yecays-ai/veil-agent/pull/682)、[#686](https://github.com/yecays-ai/veil-agent/pull/686)，已部署）**：现行冷备与恢复共用回滚，SQLite 永久删除标记不复活，去除退休运行残留与重复维护。正式 Dream、召回、自主活动已有运行结果；12-29 复查真实记忆效果，自然联想不足另记优化。Lan 无日常旧备份回滚需求，正式恢复不为验收而执行。
- **新版界面（#702 已部署）**：Lan 确认本地桌面预览并授权合并部署。React 共用消息和业务底座、原小手机主页独立、账本独立；旧聊天脚本与叠加 CSS 退役。关系交互、历史心情、记忆治理及自主活动接话回执均纳入真实数据链路；隔离回归与五套 CI 通过，真实手机和麦克风日常体验仍待签收。

- **#703 MCP、Hub 与质量检查收敛（候选）**：MCPServices 1164→748，stdio 连接与 Fetch 共用；Hub 907→859，语音去重与相册清理归一。架构行数和单工具说明保留统计预警，不再硬拦纯大小；保留 Brain、权限、费用、工具隔离、隐私和真实行为保护。隔离回归通过，未部署。

## 历史

- [2026-12-24 更新前状态与详细统计](https://github.com/yecays-ai/veil-agent/blob/675ce041a8d3e8c4c87cd5e171d140bfa0d0e621/STATUS.md)。
- [2026-12-22 清理前状态及旧施工记录](https://github.com/yecays-ai/veil-agent/blob/e4399bd1cf455580291683d7b7da4450e1c5834c/STATUS.md)。
- [2026-12-13 历史状态](https://github.com/yecays-ai/veil-agent/blob/34dd32cdc170209b5d611753cf93fc8a36a9af02/STATUS.md)。历史「未部署」不代表当前版本；维护站独立发布。
