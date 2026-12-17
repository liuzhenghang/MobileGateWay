# MobileGateWay

在 Windows 上用 AirPlay 接收 iPhone 画面，用蓝牙 HID 操作手机。Web 控制台支持手动接管和 AI 任务，可同时查看实时画面、模型观察、动作坐标和核验结果。内置的 MiniSkydive 手机版只使用投屏和 HID，无需 macOS、麦克风、Pi 或 MCP。

> **开放访问**　默认监听 `0.0.0.0:8765`，网页和控制 API 免登录。任何能访问此端口的人都能看屏幕、操作手机、查看当前任务并消耗模型额度。请在可信局域网使用，限制防火墙来源，不要将端口映射到公网。仅在本机使用时加 `--bind 127.0.0.1`。

## 本机部署

准备 Python 3.12、支持 BLE 外围设备模式的蓝牙适配器和 iPhoneMirror v1.8.3。将 iPhoneMirror 解压到项目根目录的 iPhoneMirror-v1.8.3-win-x64 文件夹，或启动时通过 --airplay-host 指定 WirelessHost 可执行文件。

```powershell
py -3.12 -m venv .venv-windows-iphone-touch
.\.venv-windows-iphone-touch\Scripts\python.exe -m pip install -r mobile_gateway\requirements.txt
.\.venv-windows-iphone-touch\Scripts\python.exe -m mobile_gateway.server --airplay-profile 1080p60 --video-fps 60
```

1. 在网关电脑打开 [手机控制台](http://127.0.0.1:8765/)，点「模型设置」。默认填入 DeepSeek 的地址和 `deepseek-flash`，输入模型 API Key 后保存。也可以选择 OpenAI 兼容或 Qwen 接口，填写支持图片的模型名、根地址和可选密钥。
2. 按[网关说明](mobile_gateway/README.md)连接 AirPlay 和蓝牙，确认两个通道属于同一部 iPhone，再点「绑定并启用控制」。
3. 在「AI 任务」输入「打开设置，查看电池电量并告诉我」，点击执行或按 Ctrl + Enter。右侧按轮次显示首动作耗时、坐标、HID 发送状态和最终结果。点停止可手动接管。其他设备用 `http://网关电脑的局域网IP:8765/` 访问。

## 快速操作

从 [MiniSkydive 去语音分支](https://github.com/liuzhenghang/MiniSkydive/tree/6fd4f8b0fcc6cd08c6319d5dadf5763a9b63faf0) 移植了流式动作队列、快慢模式、画面变化检测、循环检测和上下文压缩，按手机输入协议改写。授权见 [LICENSE](mobile_gateway/skydive/LICENSE) 和 [NOTICE](mobile_gateway/skydive/NOTICE)。

- 快速模式通过 SSE 接收逐行 JSON。每解析出一个合法动作就交给 HID，模型可以继续生成后续动作。一次推理最多连续发出 6 个动作，例如聚焦搜索框、输入、回车。
- 滑动、长按、Home、回车等结束当前动作组。检测到明显画面变化或旋转时丢弃未执行的动作。动作组结束后检查新帧，静态画面超时则停下。连续 12 步、检测到循环或模型报告完成时进入复核。
- 仅在任务执行或请求结构树时调用视觉模型。AI 直接读取最新 JPEG，历史步骤保留文字摘要。日志只保留最近一个任务，重启后清空。关闭网页不停止任务，刷新可重新接入。

## 组件

- [Windows 蓝牙 HID](Windows_iPhone_touch/README.md)
- [Pi 手机执行 Agent](pi_agent/README.md)
- [DeepSeek Harness 截图操作 Skill](skills/mobile-device-gateway/SKILL.md)，复制到用户目录下的 .dsh/skills/，按本机安装位置调整说明和脚本中的路径。
- [可选 MCP 服务](mobile_mcp/server.py)，在 mobile_mcp 目录用 Python 安装 requirements.txt 中的依赖后，通过 stdio 启动。
