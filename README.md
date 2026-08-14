# Jules 语音电话

独立于会议室和 Telegram 的本机一对一语音页面。

- 地址：`http://localhost:8801/`
- GitHub Pages 启动页：`https://yousef0755.github.io/jules-live-call/`
- 模型：`gpt-5.6-sol`
- 推理：`high`
- 麦克风：浏览器本地采集，停顿约 1 秒自动送出
- 识别：本机 Faster Whisper
- 语音：Edge TTS
- 安全：服务只监听 `127.0.0.1`；模型进程使用只读沙箱

GitHub Pages 只提供随时可访问的启动页。真正的模型、语音识别和私人会话保留在老板自己的 Mac 上，不向公开网页发送 Codex 登录信息。
