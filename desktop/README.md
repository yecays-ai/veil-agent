# VEIL Windows 桌面版 0.1

桌面程序以普通 Windows 窗口打开聊天界面，任务栏和 Alt+Tab 均可切换。聊天界面通过本机 Agent 的现有 HTTP API 工作，沿用同一聊天、记忆、预算、审批、自主活动和媒体数据，不复制 Agent 数据或服务。

新版 `desktop/ui` 是主窗口、独立分窗和手机网页的共同前端；`desktop/bookkeeping` 仍是独立账本，两者仅通过现有 API 通信。`npm run build:frontend` 一次构建两份前端。旧 chat.html 与旧叠加 CSS 不再作为运行路径。

## 启动与构建

- 在 VEIL Agent 仓库目录双击 `start-desktop.vbs`。如果本仓库已有打包版，启动 `desktop\dist\VEIL-win32-x64\VEIL.exe`，开发环境下回退到 Electron 源码。
- 首次启动时选择已有的 Agent 文件夹（含 `veil/server/web_launcher.py` 或兼容入口 `web_launcher.py` 及 `.venv`）。桌面程序优先以 `-m veil.server.web_launcher --no-browser` 启动，并兼容旧布局，使用原 Python 环境、配置、聊天、记忆与权限。
- 源码运行需要 Node.js 24：双击仓库根目录 `setup-desktop.bat`，然后双击 `start-desktop.vbs`。构建时在 `desktop` 运行 `npm ci`、`node node_modules/electron/install.js`、`npm run package`。
- 发布时复制完整 `dist\VEIL-win32-x64` 文件夹；不能只复制 `VEIL.exe`。

## 使用

- 聊天窗口默认不置顶，可最小化；通知区域图标可再次打开聊天、查看活动、打开设置或完全退出后台 Agent。
- 聊天保留多条独立消息、历史记录、审批、能力记录、花费/记忆命令、自主活动控制与详情。Memory Dashboard 只有 Agent 返回真实本机地址时才显示；没有接入的入口不显示。
- 支持键盘聊天、收发图片/PDF/视频、取消或发送录音与 Peter 的语音消息。图片原图最大 25 MB，桌面端会缩放/压缩到 Agent 现有 5 MB 入库上限以内。麦克风权限仅限聊天窗口的音频输入。语音识别服务遵循原 Agent/浏览器行为。
- 窗口位置和尺寸写入桌面运行目录的 `desktop.json`；Agent 数据仍保留在原 Agent 目录。

## 可选：电脑语音唤醒

- 在 VEIL 根目录运行 `.venv\Scripts\python.exe scripts\setup_voice_wake.py`，安装独立的 Sherpa-ONNX 语音环境和固定哈希的本地模型（需要支持 tarfile.data_filter 的 Python 3.11 最新补丁版或 3.12+）；不会更改主程序 Python 依赖（[模型来源](https://github.com/k2-fsa/sherpa-onnx)）。
- 右键托盘图标 → 录入/更新唤醒声纹。使用 Windows 默认麦克风，说三句约 3–5 秒的自然语句，句间停顿。录入仅保存本机声纹向量；可在托盘删除。
- 点击开启语音唤醒，再自然地说 “Hey 角色名，帮我放首歌”。默认关闭；退出应用或点击停止即停止监听。目前角色名须能在英文唤醒词词典中查到（如 Peter、Mira），命令支持中文或英文；连贯说出唤醒词与命令。单独叫名字会成为一条语音消息，下一句请再次叫名字。首次需真实使用校准声纹阈值，普通聊天与工具审批不改变。
- 仅当本地唤醒词和声纹均通过时，才通过原有语音消息入口传送这段录音；原生音频模型直接听原声，文字模型用现有 SenseVoice 转写，模型可见语音唤醒来源。未通过的环境音不会保存或上传，不另加语音播报。声纹验证并非强身份认证，仍可能被录音或合成音冒充。

## 桌面壳选型
2026-12-24 在 Lan 的 Windows 电脑上，以相同合成聊天（60 条历史与一次发送）、普通约 1440×900 窗口实测全部子进程私有提交内存（MiB）：Electron 45.0.0 显示/最小化约 150/144；Tauri 2.13.1 约 166/162；pywebview 6.2.1 约 219/216。此前加透明桌宠的对照分别约 169/205/249 MiB。本机保留 Electron，退役旧常驻 PNG 桌宠和自建菜单。数字仅代表合成样机和测试机器，不等同正式全应用内存，也不是跨机器结论。未来 3D 桌宠独立渲染，通过正常桌面启动入口打开同一聊天视图，不另建后端。

## 验收边界

自动测试使用虚构本机服务和录音数据，不调用付费模型，也不访问真实聊天或记忆。真实麦克风、语音识别、图片问答、音色、重启连续性和桌面窗口切换仍需在 Windows 使用者环境体验验收；通过自动测试不代表这些体验已验收。
