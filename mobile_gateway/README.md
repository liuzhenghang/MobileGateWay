# Mobile Device Gateway

Windows 上运行的单手机实例。iPhoneMirror v1.8.3 的 WirelessHost 接收 AirPlay，网关读取解码后的帧。Windows_iPhone_touch 的 HOGP 服务负责蓝牙键鼠。绑定后，网关按蓝牙订阅者单独发送 HID 报文。

## 启动和使用

1. 关闭独立运行的 iPhoneMirror 桌面程序和 Windows_iPhone_touch 面板，释放 AirPlay 端口和 BLE HID 服务。
2. 在工作区根目录运行以下命令。本机安装的依赖可以直接复用。

   ```powershell
   .\.venv-windows-iphone-touch\Scripts\python.exe -m pip install -r mobile_gateway\requirements.txt
   .\.venv-windows-iphone-touch\Scripts\python.exe -m mobile_gateway.server
   ```

3. 用网关本机打开 [手机控制台](http://127.0.0.1:8765/)，网页免登录。需要 AI 时先在「模型设置」配置视觉接口。手动控制不依赖模型。
4. iPhone 与电脑接入同一个局域网。从 iPhone 的「控制中心 → 屏幕镜像」选择 **Mobile Agent AirPlay**。蓝牙未自动连接时，在「辅助触控 → 设备 → 蓝牙设备」里连接这台电脑，并确认 Windows 的配对通知。
5. 在网页里确认投屏来源与蓝牙设备是同一部手机，点击「绑定并启用控制」。多个蓝牙设备都在线时，可先断开其余设备以识别目标。

绑定保留到网关进程退出或主动解除。同一设备断线后可以恢复连接。任何一条通道断开时，控制请求返回冲突状态，直到两个通道恢复。网页支持点击、长按、拖动、滚轮和键盘。文本接口按美式键盘发送英文、数字、常用符号和换行，中文等内容可通过 iPhone 输入法输入。

默认投屏档位为 `720p30`，实时视频最多输出 30 fps，网页显示最近的实际帧率。需要尝试更高帧率时，可用 `--airplay-profile 1080p60 --video-fps 45` 启动。实际帧率取决于 iPhone 的投屏输出、网络和电脑的编码速度。画面静止时 iPhone 可能减少送帧。

**默认监听所有 IPv4 网卡，端口 8765。** 任何能访问该端口的人都可看投屏、使用模型、下指令和控制手机。请只对可信设备放行，勿直接暴露公网。只供本机访问可加 `--bind 127.0.0.1`。启动入口不再读取 `MOBILE_GATEWAY_TOKEN` 或生成访问令牌。

## AI 模型与任务

模型配置限网关本机直连 `http://127.0.0.1:8765/` 或 `localhost` 修改。密钥明文写入本机 `mobile_gateway/.runtime/vision.json`，此目录已被 Git 忽略，应限制本机文件访问。接口只返回有无密钥。模型服务会接收任务内容、历史操作与截图，请使用可信服务，操作前关闭敏感页面。所有访客可看到当前指令、画面和决策摘要，请勿在指令里填写凭证。

| 接口 | 示例根地址 | 模型与模式 |
| --- | --- | --- |
| DeepSeek | `https://api.deepseek.com/v1` | `deepseek-flash`，快速关闭思考，复核开启思考 |
| Qwen / llama.cpp | `http://127.0.0.1:8000/v1` | 填服务的真实视觉模型别名，使用 `chat_template_kwargs.enable_thinking` |
| OpenAI 兼容 | 自行填写 | 支持 Chat Completions、Base64 图片和流式响应，复核使用同一模型和不同提示 |

地址以 API 根路径结束，网关自动拼接 `/chat/completions`。修改根地址不会沿用旧密钥。页面保存只校验配置格式，发起任务才实际请求模型。控制台中的首动作耗时从该轮发起推理算到首条完整动作被解析，不含蓝牙执行时间。

也可通过启动参数或环境变量提供完整的模型配置，这将覆盖本地文件并禁止网页改写。提供密钥时请显式指定 API 地址或 `--dialect deepseek`。示例：

```powershell
.\.venv-windows-iphone-touch\Scripts\python.exe -m mobile_gateway.server --vision-url https://api.deepseek.com/v1 --vision-model deepseek-flash --dialect deepseek --vision-token-file C:\Private\model-key.txt
```

参数 `--vision-url`、`--vision-model`、`--vision-token-file`、`--dialect` 对应 `MOBILE_GATEWAY_VISION_URL`、`MOBILE_GATEWAY_VISION_MODEL`、`MOBILE_GATEWAY_VISION_TOKEN_FILE`、`MOBILE_GATEWAY_DIALECT`。也可用 `MOBILE_GATEWAY_VISION_TOKEN` 直接提供密钥。模型配置同时用于结构树与 AI，旧版 Pi 的密钥文件不会被自动读取。

## HTTP 接口

直接调用 [交互文档](http://127.0.0.1:8765/docs) 或以下 API。浏览器需从网关同源页面访问。

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET / PUT | `/api/v1/agent/model` | 查询或在本机保存 `base_url`、`model`、`dialect` 和可选 `token` |
| POST | `/api/v1/agent/tasks` | 提交 `binding_id`、`goal` 及可选 `max_steps`（默认 24，1–60），返回 202 |
| GET | `/api/v1/agent/events` | SSE，连接与变更时推送当前任务快照 |
| GET | `/api/v1/agent/state` | 当前或最近一次任务，包含观察、指令、坐标和结果 |
| POST | `/api/v1/agent/stop` | 取消生成和待执行动作，已发出的操作无法撤回 |
| GET | `/api/v1/device` | 查询 AirPlay 来源、BLE 订阅者、绑定和最新帧尺寸 |
| POST | `/api/v1/binding` | 传入 `airplay_id` 和 `bluetooth_id`，取得本次绑定的 `id` |
| DELETE | `/api/v1/binding` | 解除绑定 |
| POST | `/api/v1/control` | 输入 `move`、`tap`、`long_press`、`swipe`、`scroll`、`text`、`key` 或 `shortcut` |
| GET / POST | `/api/v1/shortcuts` | 列出或新建自定义快捷键 |
| PUT / DELETE | `/api/v1/shortcuts/{id}` | 修改或删除自定义快捷键 |
| GET | `/api/v1/image.jpg` | 最新 JPEG。响应头含帧号、尺寸和 Unix 时间戳 |
| GET | `/api/v1/tree` | 当前绑定手机的最新视觉结构树 |
| GET | `/api/v1/video.mjpeg` | 实时 MJPEG 视频，无音轨 |

绑定后可在 PowerShell 下达任务：

```powershell
$api = 'http://127.0.0.1:8765/api/v1'
$id = (Invoke-RestMethod "$api/device").binding.id
$job = @{binding_id=$id; goal='查看设置中的电池电量'; max_steps=12} | ConvertTo-Json
Invoke-RestMethod "$api/agent/tasks" -Method Post -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($job))
Invoke-RestMethod "$api/agent/state"
```

单个实例只执行一条 AI 任务。运行时拒绝第二条任务、手动 HID 和重新绑定，解除绑定会取消任务。任务状态包括 `idle`、`running`、`done`、`blocked`、`error`、`stopped`。AI 日志中的动作坐标是 0–1000 的整数，网关会转换成控制接口所用的 0–1。AI 没有 Shell、操作电脑或任意网络工具。视觉判断可能出错，请监督执行，必要时点「停止任务」。

开始绑定前可在图像和视频请求里用 `?source=<airplay_id>` 预览。绑定完成后，画面和控制均限定为该实例。

点击示例。使用当前 `frame.width` 和 `frame.height`，坐标以画面左上角为原点并归一化到 0–1。

```json
{
  "binding_id": "<绑定 ID>",
  "action": "tap",
  "x": 0.51,
  "y": 0.42,
  "width": 406,
  "height": 720
}
```

滑动额外传 `to_x`、`to_y`，可选 `duration_ms`。滚动传 `notches`。按键传 `key` 和可选的 `modifiers`。返回 iPhone 主屏幕时传 `"action": "key", "key": "Home"` 和绑定 ID。也可点网页画面上方的「Home」，或聚焦画面后按电脑键盘的 Home。文本传 `text`。方向改变后，先获取新帧，再使用最新的宽高发坐标请求。

打开多任务视图可点击投屏上方的「多任务」，或向控制接口发送 `"action": "key", "key": "AppSwitcher"` 和绑定 ID。网关通过蓝牙双击 iPhone Home。

在网页侧栏展开「配置快捷键」，填写名称、发送给 iPhone 的键和修饰键。可选绑定电脑的 F1–F12，画面聚焦时触发（部分功能键可能被浏览器或系统占用）。例如复制用 `c` + `Meta`（⌘）。也可用 `Home` 或 `AppSwitcher` 作为目标，为系统按钮分配电脑功能键。配置存于 `mobile_gateway/.runtime/shortcuts.json`，保存后立即生效。

API 创建示例为 `{"name":"复制","key":"c","modifiers":["Meta"],"trigger":"F2"}`。执行已保存的快捷键时向控制接口传当前 `binding_id`、`"action": "shortcut"` 和 `"shortcut_id": "<创建时返回的 id>"`。

## 实时视觉结构树

收到 `GET /api/v1/tree` 请求后，网关选取已绑定 iPhone 的最新投屏帧，等待解析完成再返回。同一帧的并发请求共享一次解析，已解析的同一帧直接复用结果。如果解析器正忙，等它结束后再选最新帧。控制台画面下方的「查看结构树」也可打开同一接口。

- `backend` 标明视觉模型，与 AI 任务共用配置。树还包含 `screen`（页面名）和 `screen_state`（可见状态）。执行 Agent 从接口读取文本结构树。
- `frame.id` 是用于解析的画面编号，`latest_frame_id` 是解析完成时网关已收到的最新帧号，`age_ms` 是解析来源帧的年龄。解析期间投屏可能继续更新。
- `tree.children` 的节点含 `role`、`kind`、`text`、`bbox`、`center`、`interactable`。可见的状态和数值放在 `state` 和 `value`。坐标是 0–1 的归一化图像坐标，`bbox` 为 `[x1,y1,x2,y2]`。
- 等新帧超时或解析期间绑定及画面尺寸改变时返回 HTTP 202。绑定未建立、投屏断开或解析失败时返回 HTTP 503。
- `GET /api/v1/tree?compact=true&match=设置|电池&limit=8` 返回精简节点，省略边界框，并可附同行文字。主屏幕图标与标签的对应关系通过 `tap_target` 返回，保留标签自身坐标。无关键词时可传 `since=<page_id>`，页面内容近似相同则返回 `unchanged` 和空节点列表。
- 控制接口返回 `sent_after_frame`。结构树接口支持 `after=<帧号>&wait_ms=3000`，先等待更高帧号的投屏帧，再解析。等待新帧超时返回 HTTP 202。解析时间另计，页面是否到达仍以预期文字或状态为准。
