# MobileGateWay

在 Windows 上通过 AirPlay 接收 iPhone 画面，使用蓝牙 HID 控制手机。提供网页控制台和 HTTP API。

## 本机部署

准备 Python 3.12、支持 BLE 外围设备模式的蓝牙适配器和 iPhoneMirror v1.8.3。将 iPhoneMirror 解压到项目根目录的 iPhoneMirror-v1.8.3-win-x64 文件夹，或启动时通过 --airplay-host 指定 WirelessHost 可执行文件。

```powershell
py -3.12 -m venv .venv-windows-iphone-touch
.\.venv-windows-iphone-touch\Scripts\python.exe -m pip install -r mobile_gateway\requirements.txt
.\.venv-windows-iphone-touch\Scripts\python.exe -m mobile_gateway.server --airplay-profile 1080p60 --video-fps 60
```

按[网关说明](mobile_gateway/README.md)完成投屏和蓝牙绑定。访问令牌在首次启动时生成。调用视觉结构树接口时，网关会把当前画面发送到配置的视觉模型服务，请先确认服务地址并在本机配置密钥。

## 组件

- [Windows 蓝牙 HID](Windows_iPhone_touch/README.md)
- [Pi 手机执行 Agent](pi_agent/README.md)
- [DeepSeek Harness 截图操作 Skill](skills/mobile-device-gateway/SKILL.md)，复制到用户目录下的 .dsh/skills/，按本机安装位置调整说明和脚本中的路径。
- [可选 MCP 服务](mobile_mcp/server.py)，在 mobile_mcp 目录用 Python 安装 requirements.txt 中的依赖后，通过 stdio 启动。
