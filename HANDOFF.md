# HANDOFF

## 当前接手

- **前端工作区 PR 候选**：仅在隔离分支 `refactor/frontend-workspace-convergence`，不得直接部署；已对齐 #690 合并后主线，Lan 已授权合并部署。核对六页共用宿主与 target 单次请求、原生弹窗取消/焦点、受信脱窗复制、CSS 输入栏/时间线/贴纸收敛与双方同文案语音互动通知（原语音条不重复附带收听回执）、页面无透明闪烁与慢请求返回不清空。验证范围见 STATUS；集中一份提交。

- 先查 [STATUS.md](STATUS.md) 的正式版本，再查 [验收清单](docs/ACCEPTANCE.md) 的已验范围和待验项。提交合入、正式进程运行、Lan 真机签收分别记；有新的验证，只更新对应条目，不在此叠写版本日志。
- **Brain / Dream**：12 月 29 日随正常使用回看正式记忆，核对召回是否拿到最新正文、证据是否可回查、Dream 有没有真实整理或正确跳过、故障和恢复是否可辨。不要为验收改写正式旧记忆。若需退回旧程序，用对应升级前完整冷备在隔离副本验证；不要拿升级后的正式库直接喂给旧代码。
- **S3 模型底座 / 媒体链**：#688 合并后先查 STATUS 的正式版本，再按验收清单核对模型协议与模态路由、生图/脸部参考、内联录音条、桌面/手机模型设置。旧 schema 1 的模型配置不再自动迁移；恢复很旧的冷备前先在隔离副本核对 `models.json` 能否载入。
- **真机**：用本人 iPhone 验输入/图文顺序、收到与重开后的表现、已读和心笺范围。Lan 已确认实体出纸及 QQ 基本功能，不重复要求签收；细分边界见验收清单。
- **工具与费用**：P6 的实机完整体验仍按 [验收清单](docs/ACCEPTANCE.md) 走；首轮/展开看实际工具定义，计费按同一请求的 reserve、dispatch、settle 核对，不看总余额猜。使用正式账号、付费模型或第三方写操作前，按各自授权范围执行。
- **部署交接**：更新前核对正式源码与目标主线、备份并验证，保留正式机器上已有的打印热修。更新后核对包与源码、后端及手机网关；只记录实测，不把 CI 当上线。
- **原生能力替换**：#684 已部署 f4bbdb3d；正式后端实际高完整性，手机网关和工具目录已连通，Lan 真机功能签收见验收清单。 Lan 实测暂停音乐成功但耗时约两分钟且普通点按弹审批卡，桌面体验仍待复验。联调方式见下节。
- **S4 数据维护**：已对齐 #684，待合并和部署。保留现行冷备格式、自动更新前备份、SQLite 永久删除和费用完整性；共用恢复回滚与桌面打包入口。移除已无消费者的诊断链接、人工接手和人工核实入口；真正未知的操作仍阻止重放。退役的小红书侧车私有运行目录及旧经历反馈不再纳入冷备或恢复，不修改现有原件；普通 workspace 同名文件照常保留。见 [备份与恢复](docs/backup-and-restore.md)。

## 原生能力替换联调（已部署，真机功能待验）

- **Chrome / Chrome Bridge MCP**：复用 [ShalomObongo/chrome-bridge-mcp](https://github.com/ShalomObongo/chrome-bridge-mcp/tree/4a19963) 固定提交 `4a19963`，不再运行 Playwright MCP。用 Node.js 20+ 在固定安装目录 `%LOCALAPPDATA%\VEIL\chrome-bridge` 执行 `npm ci --ignore-scripts`，再执行 `node ./node_modules/typescript/bin/tsc -p tsconfig.json`；VEIL 只启动该处的 `dist/index.js`，不运行上游会改其他客户端设置的向导。首次在日常 Chrome 的扩展页开启开发者模式，加载同目录下 `extension`，将该安装实际显示的扩展 ID 写入实例 `.env` 的 `CHROME_BRIDGE_EXTENSION_ID`。在扩展面板将端口设为 `18787`，将同一个独立非空 token 填进扩展和实例 `.env` 的 `CHROME_BRIDGE_TOKEN` 后保存重连；不要发聊天或入仓。后续使用现有 Chrome 登录态，无需逐次选签；`web` 常用工具与 `web_advanced` 高级操作分别按需展开（21项完整保留）；若 Chrome 已关闭，Peter 在聊天或自主活动通过现有 `windows_discover_apps`、`windows_launch` 启动，再用 `browser_new_tab`；无需 Lan 预开浏览器。可后台新开标签，但点击、输入等交互可能主动聚焦。搜索框输入、搜索、商品规格和明确的加入购物车可直接执行；下单付款及发帖、发消息等对外动作沿用一次审批；明确注销、删除等动作链接也需审批，普通链接与搜索不增加弹窗；具有关联表单的发布审批展示可核对正文、主题和对象，结账展示可核对金额；无法识别时明示，敏感字段不显示。批准前后的最后一次观察比对页面目标与可见提交值；第三方页面可在随后独立原生点击前改变，不宣称浏览器原生提交具有事务原子性。Stop 不撤销已发出的动作。
- **GitHub 官方 MCP**：使用本机 v1.14.0 stdio，91 项保留在同一官方目录：`github` 57 项只读，`github_write` 34 项写入/未标只读。候选本地按需展开先列名称，再选最多 3 项且不超 12KB；普通聊天首轮不加载，子 Agent 继承已选的只读工具。可执行文件放入 PATH、`.deps/github-mcp-server/` 或 Go bin，否则需安装 Go。实例 `.env` 支持 `GITHUB_PERSONAL_ACCESS_TOKEN`、`GH_TOKEN`、`GITHUB_TOKEN`，不读取旧 `VEIL_GITHUB_READONLY_TOKEN` 或进程全局凭据。GitHub 需本实例 PAT 和可用启动命令；Chrome 需安装完成及本实例配对，缺先决条件不自动启用，不恢复旧专用开关。只向程序登记的官方启动定义注入凭据，自建同名服务仍用自己的权限。首次升级原子写回剔除旧适配器配置；同次可用替代服务沿用原关闭状态，后续新安装使用当前授权；MCP 总开关不变，旧载荷不再接受。角色关闭 web 不启动这两项受管服务。正式角色旧小红书工具分组部署时一次归一为 web。
- **通用桌面控制**：已启用角色的聊天和自主活动复用普通应用发现、原生启动与观察；支持注册商店应用，普通 UIA 与基于截图的坐标点击/滚动，不建立每应用新名单。实际网易云商店版已用本机标准 Python 高完整性进程运行候选，打开、选曲（LAUV — I Like Me Better）和播放进度均验证；正式 Peter 的高完整性现在是硬前提：工作区脚本若带 Medium 完整性标签，VEIL.exe 与 venv Python 会被降成 Medium，`SetCursorPos` 对 High 完整性的网易云、Chrome 等窗口失败。当前本地已把 `VEIL.exe`、`.venv\Scripts\python*.exe`（以及 `.venv\Scripts`、`desktop\dist` 目录）标为 High，桌面快捷方式改为直接启动 VEIL.exe；更新或重建后须复查标签与后端进程完整性。视觉点击不再按控件名白名单放行：普通播放、暂停、切歌等直接执行，普通点击悬停前后只比较风险等级；需要批准的点击仍核对批准时的目标。明确的发布、发送、保存等风险上下文及含糊确认保留审批或拒绝边界。只读截图沿用原角色观察开关，不逐任务弹窗。
- **小红书**：在同一个 Chrome Bridge 中使用 Lan 已登录的小红书，支持查看账号入口、信息流、搜索、笔记正文、评论和图片。本轮清退旧专用适配、构建和登录脚本，不清理原账户数据。截图通过已有 `capture_ref` 发给 Lan；原图可从页面已显示的公开图片地址保存到 Lab，再用 `send_message(file=...)` 分享。登录过期由 Lan 在 Chrome 正常续登，外部发帖、评论等操作沿用已有审批。
- **Lab Python**：`python_sandbox` / `run_lab_python` / `tinker_in_lab` 已移除；脚本走宿主 `run_command`，Lab 预览/小游戏保留。旧角色配置残留键会被忽略，不会重新注册入口；原无宿主执行权限的自主轮不再可运行 Docker Python（保留写脚本、预览、小游戏）。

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
