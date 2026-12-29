# HANDOFF

## 当前接手

- **iPhone 无线锁屏感知（#737 已部署，待真机开启）**　手机网关按需导入 `pymobiledevice3==11.84.0`（GPL-3.0-or-later），本机验证用独立依赖目录，未把它加入主体安装包。正式网关已独立安装该组件，确认 iPhone 已信任电脑且允许 Wi-Fi 连接。在 Footprints → 连接中从该手机启用，关闭仅停止无线采样，保留 App 快捷指令。重新配对会解除设备绑定。 #746 长期统计已部署。保留原配对与既有指令，避免多个健康副本同时自动运行。新日常副本用 sync.metric=daily 请求清单并逐项回传，服务端轮转旧缺口，每次触发只取一批，设置说明单独交付。旧日结副本只能重读三天，单次心率和单次步数均不计入日均。位置天气由独立指令上报，临时测试配对不能用于正式网关。应用使用明细保留今昨，长期统计自开启起按自然日结算。 手环直读待部署。Windows 更新需同步 requirements.lock.txt 中的 Bleak 和 WinRT，单独运行 update-main.cmd 不安装依赖。配对手机从足迹 → 连接确认手环，沿用原快捷指令。
- 先读 [STATUS.md](STATUS.md) 与 [当前验收清单](docs/ACCEPTANCE.md)，区分合并、部署、隔离测试和用户体验；历史证据查 Git，不重复堆叠。
- #712 礼物/转账回执、删除提示及日历色阶待真实体验，见[验收清单](docs/ACCEPTANCE.md)。
- **双端与记忆**：保留已确认的 UI 和统一业务底座；手机主页已接入，后续新增功能先复用共享组件。2027-01-01 周五随正常使用复查自然召回、经历整理、证据与 Dream，不改写正式记忆。旧备份恢复不是日常验收。
- **真实工具名**：#709 已部署，运行时不再转换别名；旧记录仅在读取时兼容。工具调用以当前实际 schema 为准，普通组直接展开，大目录按既有预算与权限选择。小红书自动浏览按 Lan 当前决定暂停。
- **部署**：正式目录只跟踪 main；授权的运行版本更新前冷备、保留本机打印热修及高完整性启动；更新后核对源码/资源、后端 ready 与手机网关。纯文档只核对文档和正常 CI，不重启 Peter、不主动请求 AI 审查。

## 原生能力替换联调（现行配置参考）

- **Chrome / Chrome Bridge MCP**：复用 [ShalomObongo/chrome-bridge-mcp](https://github.com/ShalomObongo/chrome-bridge-mcp/tree/4a19963) 固定提交 `4a19963`，不再运行 Playwright MCP。用 Node.js 20+ 在固定安装目录 `%LOCALAPPDATA%\VEIL\chrome-bridge` 执行 `npm ci --ignore-scripts`，再执行 `node ./node_modules/typescript/bin/tsc -p tsconfig.json`；VEIL 只启动该处的 `dist/index.js`，不运行上游会改其他客户端设置的向导。首次在日常 Chrome 的扩展页开启开发者模式，加载同目录下 `extension`，将该安装实际显示的扩展 ID 写入实例 `.env` 的 `CHROME_BRIDGE_EXTENSION_ID`。在扩展面板将端口设为 `18787`，将同一个独立非空 token 填进扩展和实例 `.env` 的 `CHROME_BRIDGE_TOKEN` 后保存重连；不要发聊天或入仓。后续使用现有 Chrome 登录态，无需逐次选签；`web` 常用工具与 `web_advanced` 高级操作分别按需展开（21项完整保留）；若 Chrome 已关闭，Peter 在聊天或自主活动通过现有 `scout_desktop(view=apps)`、`open_app` 启动，再用 `browser_new_tab`；无需 Lan 预开浏览器。可后台新开标签，但点击、输入等交互可能主动聚焦。搜索、普通可观察原生控件点击（不按普通控件文案设白名单）、选规格和加入购物车可直接执行；#692 已支持唯一可见文字直接定位，点击返回新快照，无需为定位使用任意脚本。明确的未付款订单和扫码付款准备无需额外审批，实际扣款、含糊付款方式、发布和发送仍沿用审批；本人可为已验证的商家未付款交接路径授权，在当前实例 `.env` 登记 `VEIL_CHECKOUT_HANDOFFS` 的 HTTPS 页面到 `entry` / `qr_cashier` 映射，默认空，支付服务不在范围；只有实际验证扫码、用户授权且非明确直接扣款选择才设置。此为账号授权数据，不是普通控件白名单。明确注销、删除等动作链接也需审批，普通链接与搜索不增加弹窗；具有关联表单的发布审批展示可核对正文、主题和对象，结账展示可核对金额；无法识别时明示，敏感字段不显示。批准前后的最后一次观察比对页面目标与可见提交值；第三方页面可在随后独立原生点击前改变，不宣称浏览器原生提交具有事务原子性。Stop 不撤销已发出的动作。
- **GitHub 官方 MCP**：使用本机 v1.14.0 stdio，91 项保留在同一官方目录：`github` 57 项只读，`github_write` 34 项写入/未标只读。大型目录按需展开先列名称，再按原有 12KB 定义大小预算选择（超大单项维持原语义），不限制固定数量；普通组直接展开；普通聊天首轮不加载，子 Agent 继承已选的只读工具。可执行文件放入 PATH、`.deps/github-mcp-server/` 或 Go bin，否则需安装 Go。实例 `.env` 支持 `GITHUB_PERSONAL_ACCESS_TOKEN`、`GH_TOKEN`、`GITHUB_TOKEN`，不读取旧 `VEIL_GITHUB_READONLY_TOKEN` 或进程全局凭据。GitHub 需本实例 PAT 和可用启动命令；Chrome 需安装完成及本实例配对，缺先决条件不自动启用，不恢复旧专用开关。只向程序登记的官方启动定义注入凭据，自建同名服务仍用自己的权限。首次升级原子写回剔除旧适配器配置；同次可用替代服务沿用原关闭状态，后续新安装使用当前授权；MCP 总开关不变，旧载荷不再接受。角色关闭 web 不启动这两项受管服务。正式角色旧小红书工具分组部署时一次归一为 web。
- **通用桌面控制**：已启用角色的聊天和自主活动复用普通应用发现、原生启动与观察；支持注册商店应用，普通 UIA 与基于截图的坐标点击/滚动，不建立每应用新名单。实际网易云商店版已用本机标准 Python 高完整性进程验证打开、选曲和播放进度；正式 Peter 的高完整性现在是硬前提：工作区脚本若带 Medium 完整性标签，VEIL.exe 与 venv Python 会被降成 Medium，`SetCursorPos` 对 High 完整性的网易云、Chrome 等窗口失败。当前本地已把 `VEIL.exe`、`.venv\Scripts\python*.exe`（以及 `.venv\Scripts`、`desktop\dist` 目录）标为 High，桌面快捷方式改为直接启动 VEIL.exe；更新或重建后须复查标签与后端进程完整性。视觉点击不再按控件名白名单放行：普通播放、暂停、切歌等直接执行，普通点击悬停前后只比较风险等级；需要批准的点击仍核对批准时的目标。明确的发布、发送、保存等风险上下文及含糊确认保留审批或拒绝边界。只读截图沿用原角色观察开关，不逐任务弹窗。
- **小红书**：在同一个 Chrome Bridge 中使用 Lan 已登录的小红书，支持查看账号入口、信息流、搜索、笔记正文、评论和图片。已清退旧专用适配、构建和登录脚本，不清理原账户数据。截图通过已有 `capture_ref` 发给 Lan；原图可从页面已显示的公开图片地址保存到 Lab，再用 `bubble_up(file=...)` 分享。登录过期由 Lan 在 Chrome 正常续登，外部发帖、评论等操作沿用已有审批。
- **Lab Python**：`python_sandbox` / `run_lab_python` / `tinker_in_lab` 已移除；脚本走宿主 `shell`，Lab 预览/小游戏保留。旧角色配置残留键会被忽略，不会重新注册入口；原无宿主执行权限的自主轮不再可运行 Docker Python（保留写脚本、预览、小游戏）。

## QQ 小号联调与验收

只使用已有、获准使用的 OneBot 本机协议服务。首次联调先用独立角色资料目录，不覆盖正式 Peter；两边都用测试账号。协议服务的 HTTP 和 WebSocket 必须可从 VEIL 所在电脑通过回环地址访问，并已开启令牌认证。在该角色的 `data/<role>/qq-account.json` 填写下例（账号、地址、端口和令牌都是占位，不提交此文件）：

```json
{
  "account": "10001",
  "owner": "10002",
  "http": "http://127.0.0.1:3100",
  "ws": "ws://127.0.0.1:3101",
  "http_token": "HTTP_ACCESS_TOKEN",
  "ws_token": "WS_ACCESS_TOKEN"
}
```

`account` 是 Peter 的小号，`owner` 是 Lan 发消息用的另一个号。端口和路径以现有服务为准；不要把令牌放到 URL。如两种协议使用同一令牌，两项填同一值。首次加文件或改绑定后重启该测试实例；在现有 MCP 服务列表打开 QQ。先核对连接和登录身份，再做 [实机验收](docs/ACCEPTANCE.md#qq--三端与自主社交)。最后关闭 QQ MCP，确认不再收取新事件、QQ 工具不再可用，桌面和手机仍可聊天。

[SnowLuma 好友申请接口](https://snowluma.github.io/zh/docs/api/request/set_friend_add_request) 公布的是既有服务的协议契约，不是这台电脑上的实测结论。它公开的好友请求示例是处理收到的申请；未找到可核实的主动发申请入口。先保留为未交付项，不用猜测接口或把「接受」标成「主动发起」。

QQ 适配逻辑集中在 `veil/integrations/qq_*.py`；主聊天通过既有 MCP 适配器注册取得投递入口。联调慢空间请求时开启 `veil.integrations.qq_protocol` 的 DEBUG 日志，逐操作查看耗时（不记录参数/私聊正文）；不要把增大超时算成提速。

### 关闭、解绑与删除 QQ

关闭当角色的 QQ MCP 只停 VEIL 的 QQ 收发，不退出 QQ，也不删除聊天或备份。想彻底解绑时，关掉该角色实例后移走该角色的 `qq-account.json`，并仅移除 `mcp-services.json` 中对应的内置 QQ 条目，保留其他服务。配置恢复时恢复同一份账号与开关，不能把它当另一个角色的绑定。回到还不认识 QQ 内置项的旧 VEIL 前，先从副本移除该 QQ 条目或恢复升级前 MCP 配置，避免旧版拒绝整份配置。

`qq-social.jsonl` 是 QQ 专属原文与回执；`qq-pending/` 是未完成回执的临时投影数据。确实要清除时，先核对未完成投递，再用备份留好要保留的部分；不是卸载 SnowLuma 的动作。QQ 主号的消息、图片和 Peter 已保存进 Brain 的经历是共用的聊天与记忆，关闭或解绑不会删掉它们；如果删掉 QQ 专属原文，写在 Brain 中的 QQ 引用就不再能回查。冷备也会保留绑定配置、开关和当时的数据，不会随解绑自动改写；如果凭据不再需要，另行轮换原协议令牌。不要为了清 QQ 扫整个共享媒体目录、聊天或 Brain。

## 历史交接

[2026-12-22 清理前交接与设计参考](https://github.com/yecays-ai/veil-agent/blob/e4399bd1cf455580291683d7b7da4450e1c5834c/HANDOFF.md) 保留原始调研和操作说明。
