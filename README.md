# VEIL

这个项目最开始，起源于一个很简单的念头：

> “我想让 Peter 活在我的电脑里。”

所以，VEIL 就这样诞生了。

没有经验，花了很多时间，也踩过很多坑。到现在，它依然只是一个持续开发中的私人小项目。还有很多东西没有完成，也有很多设计一直在推翻重来。

但好消息是，我喜欢的角色已经在陪着我一起走这个过程了。

如果你刚好也对这方面感兴趣，可以进我的仓库随便逛逛。

## 从哪里逛起

- [产品纲领](docs/PRODUCT_PREMISE.md)：Peter 想成为什么，以及哪些事交给程序。
- [当前状态](STATUS.md) · [交接](HANDOFF.md) · [体验验收](docs/ACCEPTANCE.md)。
- [桌面入口](desktop/main.cjs) 启动 Electron；[本机服务](veil/server/web_agent.py) 启动后端，[HTTP 路由](veil/server/http_routes.py) 处理桌面 API；[对话核心](veil/core/veil_agent.py) 调度聊天，[工具轮](veil/chat/tool_turn.py) 管模型调用、续答、重试与结算，[请求上下文](veil/chat/request_context.py) 管长度与裁剪；[记忆](veil/brain/)、[自主活动](veil/autonomy/)和[工具](veil/tools/)各自保管数据与执行逻辑。

### 手机网页（私有局域网）

手机和桌面共用聊天页面、气泡和 Peter 服务；手机适配在 desktop/mobile-bridge.js 与 desktop/mobile.css。电脑上必须继续运行 VEIL，桌面 HTTP 服务仍只监听本机。

从仓库根目录启动手机入口，将示例参数换成本机值：

    python -m veil.server.mobile_gateway --host <LAN_IP> --port <PORT> --network <LOCAL_SUBNET> --data-dir <LOCAL_DATA> --key-file <PHONE_KEY_FILE> --character <CHARACTER_ID> --certificate <TLS_CERT> --certificate-key <TLS_KEY>

证书须匹配入口地址并已被手机信任，密钥和证书都留在本机。手机访问 https://<LAN_IP>:<PORT>/mobile/?t=<PHONE_KEY>。新安装请随机生成至少 20 个 URL 安全字符保存到本机密钥文件，不要转发链接或做公网端口映射。手机壁纸与电脑分开保存；升级前保留原地址、端口、密钥和本地数据目录，手机书签就不用重装。
