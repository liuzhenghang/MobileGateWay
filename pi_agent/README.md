# Pi 手机执行 Agent

此目录安装了 Pi 1.9.1。执行模型是 `qwen35-9b`，通过 `https://ai.v.qxhua21.cn/v1` 调用。手机操作由当前 Windows 电脑上的 Mobile Device Gateway 负责，地址为 `http://127.0.0.1:8765`。

在 `C:\Dev\MobileAgent` 的 PowerShell 运行：

```powershell
.\pi_agent\Start-MobileAgent.ps1
```

启动后直接输入手机任务。观察手机使用结构树，也可读连接状态、发送手机 HID 操作。用 `-ReadOnly` 只开放读取。会话文件保存在本目录的 `.runtime/profile` 下。

```powershell
.\pi_agent\Start-MobileAgent.ps1 -Print -ReadOnly -Prompt '读取手机连接状态和当前结构树，只报告节点数。'
.\pi_agent\Start-MobileAgent.ps1 -Json -ReadOnly -Prompt '检查手机是否可控制。'
```

`-Print` 只输出回答，`-Json` 输出 Pi 的 JSONL 事件。两者均不保存会话，适合脚本调用。交互式运行可以用 Pi 的 `/resume` 恢复已有会话。

| 工具 | 用途 |
| --- | --- |
| `mobile_status` | 读取投屏、蓝牙和绑定状态 |
| `mobile_tree` | 默认读精简结构树，可按文字过滤，重复结果只返回 `unchanged` |
| `mobile_control` | 支持用节点 ID 点击关联图标，可传 `expect` 等待新页面出现目标文字 |
| `consult_expert` | 可选，发出文字咨询，由 Worker 执行和验收 |

模型密钥放在 `.runtime/model-key.txt`，网关令牌从 `mobile_gateway/.runtime/token.txt` 读取。Pi 只加载手机工具的扩展，启动器显式限制模型可调用的工具。模型上下文配置从 16K、最多 4K 输出起步。

如要启用专家咨询，使用另一组授权配置，在启动前设置 `MOBILE_PI_EXPERT_URL`（OpenAI 兼容 API 根路径，例如 `https://example.com/v1`）、`MOBILE_PI_EXPERT_MODEL` 和 `MOBILE_PI_EXPERT_TOKEN`。专家调用只传咨询所需的文字与上下文。

如果 `mobile_status` 显示投屏未连接，请从 iPhone 控制中心连接网关的 AirPlay 接收器。如果投屏和蓝牙都在线但尚未绑定，在 [手机控制台](http://127.0.0.1:8765/) 点击「绑定并启用控制」。
