# Mobile Device Gateway

Windows 上运行的单手机实例。iPhoneMirror v1.8.3 的 WirelessHost 接收 AirPlay，网关读取解码后的帧。Windows_iPhone_touch 的 HOGP 服务负责蓝牙键鼠。绑定后，网关按蓝牙订阅者单独发送 HID 报文。

## 启动和使用

1. 关闭独立运行的 iPhoneMirror 桌面程序和 Windows_iPhone_touch 面板，释放 AirPlay 端口和 BLE HID 服务。
2. 在工作区根目录运行以下命令。本机安装的依赖可以直接复用。

   ```powershell
   .\.venv-windows-iphone-touch\Scripts\python.exe -m pip install -r mobile_gateway\requirements.txt
   .\.venv-windows-iphone-touch\Scripts\python.exe -m mobile_gateway.server
   ```

3. 打开 [手机控制台](http://127.0.0.1:8765/)，输入 `mobile_gateway/.runtime/token.txt` 中的令牌。若通过 `MOBILE_GATEWAY_TOKEN` 设置令牌，使用该值。
4. iPhone 与电脑接入同一个局域网。从 iPhone 的「控制中心 → 屏幕镜像」选择 **Mobile Agent AirPlay**。蓝牙未自动连接时，在「辅助触控 → 设备 → 蓝牙设备」里连接这台电脑，并确认 Windows 的配对通知。
5. 在网页里确认投屏来源与蓝牙设备是同一部手机，点击「绑定并启用控制」。多个蓝牙设备都在线时，可先断开其余设备以识别目标。

绑定保留到网关进程退出或主动解除。同一设备断线后可以恢复连接。任何一条通道断开时，控制请求返回冲突状态，直到两个通道恢复。网页支持点击、长按、拖动、滚轮和键盘。文本接口按美式键盘发送英文、数字、常用符号和换行，中文等内容可通过 iPhone 输入法输入。

默认投屏档位为 `720p30`，实时视频最多输出 30 fps，网页显示最近的实际帧率。需要尝试更高帧率时，可用 `--airplay-profile 1080p60 --video-fps 45` 启动。实际帧率取决于 iPhone 的投屏输出、网络和电脑的编码速度。画面静止时 iPhone 可能减少送帧。

如需给另一台机器上的 Worker 使用，可用 `--bind <网关电脑的局域网地址>` 绑定指定网卡，并在 Windows 上仅向所需来源放行 TCP 8765。默认只接受本机请求。跨不受信网络时使用 HTTPS 反向代理或加密隧道。

## HTTP 接口

API 请求带 `Authorization: Bearer <token>`。浏览器登录后也可直接使用同源 API 和 [交互文档](http://127.0.0.1:8765/docs)。

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/api/v1/device` | 查询 AirPlay 来源、BLE 订阅者、绑定和最新帧尺寸 |
| POST | `/api/v1/binding` | 传入 `airplay_id` 和 `bluetooth_id`，取得本次绑定的 `id` |
| DELETE | `/api/v1/binding` | 解除绑定 |
| POST | `/api/v1/control` | 输入 `move`、`tap`、`long_press`、`swipe`、`scroll`、`text`、`key` 或 `shortcut` |
| GET / POST | `/api/v1/shortcuts` | 列出或新建自定义快捷键 |
| PUT / DELETE | `/api/v1/shortcuts/{id}` | 修改或删除自定义快捷键 |
| GET | `/api/v1/image.jpg` | 最新 JPEG。响应头含帧号、尺寸和 Unix 时间戳 |
| GET | `/api/v1/tree` | 当前绑定手机的最新视觉结构树 |
| GET | `/api/v1/video.mjpeg` | 实时 MJPEG 视频，无音轨 |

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

- `backend` 标明视觉模型，默认是 `qwen35-9b`。树还包含 `screen`（页面名）和 `screen_state`（可见状态）。执行 Agent 从接口读取文本结构树。
- `frame.id` 是用于解析的画面编号，`latest_frame_id` 是解析完成时网关已收到的最新帧号，`age_ms` 是解析来源帧的年龄。解析期间投屏可能继续更新。
- `tree.children` 的节点含 `role`、`kind`、`text`、`bbox`、`center`、`interactable`。可见的状态和数值放在 `state` 和 `value`。坐标是 0–1 的归一化图像坐标，`bbox` 为 `[x1,y1,x2,y2]`。
- 等新帧超时或解析期间绑定及画面尺寸改变时返回 HTTP 202。绑定未建立、投屏断开或解析失败时返回 HTTP 503。
- `GET /api/v1/tree?compact=true&match=设置|电池&limit=8` 返回精简节点，省略边界框，并可附同行文字。主屏幕图标与标签的对应关系通过 `tap_target` 返回，保留标签自身坐标。无关键词时可传 `since=<page_id>`，页面内容近似相同则返回 `unchanged` 和空节点列表。
- 控制接口返回 `sent_after_frame`。结构树接口支持 `after=<帧号>&wait_ms=3000`，先等待更高帧号的投屏帧，再解析。等待新帧超时返回 HTTP 202。解析时间另计，页面是否到达仍以预期文字或状态为准。

### Qwen 视觉后端

默认复用 Pi 的模型 API 和本机 `pi_agent/.runtime/model-key.txt`。网关通过 OpenAI 兼容的 `POST /chat/completions` 把选中的一帧交给视觉服务，并将输出转换为节点。视觉请求失败时，树接口返回 HTTP 503。

可用 `--vision-url`（包含 `/v1`）、`--vision-model` 和 `--vision-token-file` 配置部署，也可设置对应的 `MOBILE_GATEWAY_VISION_URL`、`MOBILE_GATEWAY_VISION_MODEL`、`MOBILE_GATEWAY_VISION_TOKEN_FILE` 环境变量。直接提供密钥时使用 `MOBILE_GATEWAY_VISION_TOKEN`。
