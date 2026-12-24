# 当前状态

## 正式运行

- **2026-12-24 核对**：正式本机源码为 `675ce041`（[#696](https://github.com/yecays-ai/veil-agent/pull/696)），含 #695 及此前已合入功能。此前 07:35 #695 部署核过桌面、高完整性后端、冷备（4,288 文件）、手机 HTTPS 与账本 API；#696 更新后有正式聊天、账本及工具运行记录。本次只读核对源码和本地记录，未重启、未写数据，未重新取得健康接口响应；不将此记作新的完整部署健康检查。
- **用户签收**：实体打印、QQ 基本私聊与说说、原生听音和重听通知、网易云播放、VPN 连接、淘宝到扫码待付款订单、跨日心境延续均有独立真实反馈。各功能最终签收范围与未验边界见 [验收清单](docs/ACCEPTANCE.md)。

## 当前进度

- **工具展开与校验异常（修复候选，未部署）**：取消目录固定三项限制，保留现有定义大小与权限边界；普通组不会因目录选项被拒绝。钱包及账本的可恢复拒绝由通用工具执行入口返回给模型，错误分类列出可选 ID；未知结果与预算/存储硬故障仍分别处理。12-25 本机正式后端一度因记账分类校验退出，原启动器恢复后手机网关 ready；修复候选需通过隔离回归和实际使用验收。

- **普通桌面窗口（[#699](https://github.com/yecays-ai/veil-agent/pull/699)，80d2272e 已部署）**：保留 Electron，删除旧 PNG 桌宠和独立 HTML 菜单，窗口默认不置顶、正常任务栏与最小化/恢复，原生通知区保留打开聊天、活动、设置、完整退出。正式 Peter ready，窗口非置顶、非工具窗、可最小化，高完整性保留；独立样机实测与隔离验证见 [桌面说明](desktop/README.md)。未来 3D 桌宠走同一聊天启动入口。
- **上下文滚动（本地候选，未合并部署）**：只生成、注入最新已退出原文窗口的一个20轮摘要块，停止旧块回填；最近两批用户消息保留图片，旧图仅保留聊天ID和原文，通过现有聊天搜索回看原图和相册。正式最新请求12块摘要16,061字符，最新一块1,624字符；该模块减约90%，不是整轮token减90%。211项隔离回归通过；未产生实际 API 开销。

- **共同账本（[#695](https://github.com/yecays-ai/veil-agent/pull/695)、[#696](https://github.com/yecays-ai/veil-agent/pull/696)，已部署）**：统一双人账本、现有虚拟零钱、手机入口、默认支付宝账面转账投影、独立 API 费用预算展示；不涉及实际支付，不重复记账或扣虚拟零钱。账户指定收支联动余额，手动校准不改变流水，取消真实账户间转账。#696 修复预算页、翻转和手机贴纸/输入；沿用 Studio 的账本 UI 和共用 HTTP 身份验证，旧预算 JS/CSS 退役。正式账本未导入旧流水。12-24 用户发现新收支未绑定账户及遗留独立预算入口；候选统一为记账内预算入口，新增收支默认支付宝并可选择其他账户，历史未关联记录由用户指定；普通收支写入原互动时间线，不唤醒，用户奖励零钱立即走原系统通知唤醒队列，待合并部署与自然使用验收。旧 ezBookkeeping 预览零流水，服务和自动启动停用，数据保留。独立新版聊天前端尚在本机设计/验收，未合并部署；先完成电脑版，再移植手机版。
- **聊天与媒体（[#680](https://github.com/yecays-ai/veil-agent/pull/680)、[#688](https://github.com/yecays-ai/veil-agent/pull/688)、[#690](https://github.com/yecays-ai/veil-agent/pull/690)、[#691](https://github.com/yecays-ai/veil-agent/pull/691)，已部署）**：收敛消息处理读取、输入归属、语音即时显示与交互回执；统一 OpenAI 兼容和 Gemini 原生协议、原音优先、后台转写、PDF/视频/YouTube、可选生图及脸部参考。工作区共用页面、删重叠 CSS，#691 生产净减 223 行。真实原音与重听已签收，剩余模型线路、双端布局、通知边界随实际使用验收。
- **执行平台（[#684](https://github.com/yecays-ai/veil-agent/pull/684)、[#687](https://github.com/yecays-ai/veil-agent/pull/687)、[#689](https://github.com/yecays-ai/veil-agent/pull/689)、[#692](https://github.com/yecays-ai/veil-agent/pull/692)、[#694](https://github.com/yecays-ai/veil-agent/pull/694)，已部署）**：真实 Chrome Bridge 21 项、官方 GitHub MCP 91 项按需发现、通用桌面控制与原生普通输入；旧浏览器、Guest、只读 GitHub、旧小红书侧车、Lab Docker Python 已移除。#694 原生输入、UIA 选择、QQ 已确认未读轮询、图片附言与转账/礼物体验已随主线部署，不是本地候选。普通操作按授权直接执行；敏感写入、真实付款、主线合并保留原边界。已真实操作网易云、VPN、浏览器、GitHub 读取，剩余细分场景见验收清单。
- **Brain、Dream 与数据维护（[#681](https://github.com/yecays-ai/veil-agent/pull/681)、[#682](https://github.com/yecays-ai/veil-agent/pull/682)、[#686](https://github.com/yecays-ai/veil-agent/pull/686)，已部署）**：现行冷备与恢复共用回滚，SQLite 永久删除标记不复活，去除退休运行残留与重复维护。正式 Dream、召回、自主活动已有运行结果；12-29 复查真实记忆效果，自然联想不足另记优化。Lan 无日常旧备份回滚需求，正式恢复不为验收而执行。
- **隔离回归与未完成项**：P6 F 整体场景此前暂缓，不能用 #651 或单项真实操作代签；大规模历史测试与统计归历史链接。新 UI 仅本地候选，未发布。未验收项只在 [ACCEPTANCE.md](docs/ACCEPTANCE.md) 维护。

## 历史

- [2026-12-24 更新前状态与详细统计](https://github.com/yecays-ai/veil-agent/blob/675ce041a8d3e8c4c87cd5e171d140bfa0d0e621/STATUS.md)。
- [2026-12-22 清理前状态及旧施工记录](https://github.com/yecays-ai/veil-agent/blob/e4399bd1cf455580291683d7b7da4450e1c5834c/STATUS.md)。
- [2026-12-13 历史状态](https://github.com/yecays-ai/veil-agent/blob/34dd32cdc170209b5d611753cf93fc8a36a9af02/STATUS.md)。历史「未部署」不代表当前版本；维护站独立发布。
