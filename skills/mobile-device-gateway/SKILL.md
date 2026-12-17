---
name: mobile-device-gateway
description: 通过本机 Mobile Device Gateway 读取 iPhone 视觉画面并进行可确认的 HID 操作，适用于手机浏览、搜索、内容调研和 App 操作。
---

# Mobile Device Gateway

这是视觉操作 Skill。先读最新 JPEG，再决定动作；不要凭旧画面、文件名或经验猜坐标。每个控制命令默认在动作完成后自动等待并返回一张新观察图。

## 初始化

在同一个工作目录运行以下入口：

```powershell
$py = 'C:/Dev/MobileAgent/.venv-windows-iphone-touch/Scripts/python.exe'
$mobile = 'C:/Users/root/.dsh/skills/mobile-device-gateway/scripts/mobile.py'
& $py -I -X utf8 $mobile status
```

未达到 `control_ready` 时先报告连接、绑定或 HID 状态。遇到登录、验证码、账号限制、付款或本人确认，立即停止并报告。

## 视觉观察和动作循环

1. 获取画面并用 Harness 图片读取能力打开 JSON 返回的 `path`。完整画面固定保存在当前目录 `.mobile-gateway/latest.jpg`，其 `latest.json` 记录 `frame_id`、尺寸、绑定和哈希。
2. 只用刚打开的画面定位目标。操作后脚本会自动请求新帧；结果中的 `observation.path` 是动作后的画面。若需要单独观察，可用 `screenshot --after <sent_after_frame> --wait smart`。
3. 默认使用 `--space pixels` 直接传图片中的像素坐标；也可用旧的 `--space normalized` 传 0–1 坐标。每个坐标都必须来自当前画面的实际尺寸。
4. 点击、滑动、长按、滚动在发送前会检查画面的静态区域是否仍与 `latest.jpg` 一致。检查失败会保存 `.mobile-gateway/stale.jpg` 并停止；重新读取新图后再定位。只有确认目标仍在原位置时才使用 `--force`。
5. 键盘弹出、收起或布局变化后必须重新截图。不要沿用上一张图的键盘坐标。

## 常用命令

```powershell
# 初始观察；需要页面稳定时用 smart 或 stable
& $py -I -X utf8 $mobile screenshot --wait smart

# 像素坐标点击，自动观察动作结果
& $py -I -X utf8 $mobile control tap --space pixels --x 456 --y 238

# 滑动、长按、滚动
& $py -I -X utf8 $mobile control swipe --space pixels --x 300 --y 760 --to-x 300 --to-y 300 --duration-ms 360
& $py -I -X utf8 $mobile control long_press --space pixels --x 300 --y 400 --duration-ms 700
& $py -I -X utf8 $mobile control scroll --space pixels --x 300 --y 500 --notches -5

# Home、多任务、输入
& $py -I -X utf8 $mobile control key --key Home
& $py -I -X utf8 $mobile control key --key AppSwitcher
& $py -I -X utf8 $mobile control text --text 'car sales'
& $py -I -X utf8 $mobile control key --key Enter

# 输入框操作：优先清空/替换，不要批量盲点退格键
& $py -I -X utf8 $mobile control clear
& $py -I -X utf8 $mobile control replace --text 'new search'
& $py -I -X utf8 $mobile control backspace --repeat 5
```

`clear` 通过 Meta+A 和 Backspace 组合完成，`replace` 会清空后输入新文本。输入前仍须确认画面中输入框已聚焦；文本受网关键盘映射支持范围限制。

## 稳定帧、裁剪和放大

`--after` 只保证拿到新帧，`--wait smart` 会比较画面边缘、顶部和底部等较稳定区域；弹窗、键盘和页面切换后可用 `--wait stable --settle-ms 500`。视频中央区域不参与稳定判断，因此不应把它当成视频暂停证明。

```powershell
& $py -I -X utf8 $mobile screenshot --wait stable --settle-ms 500
& $py -I -X utf8 $mobile screenshot --crop 0,650,608,430 --scale 2
& $py -I -X utf8 $mobile screenshot --crop 20,100,568,300 --scale 3 --save-as .mobile-gateway/search-large.jpg
```

裁剪参数是原始画面的 `x,y,w,h` 像素。放大图只用于阅读，点击仍要把坐标换算回原始 `latest.jpg`。`--save-history` 可保留按帧号命名的原图。

## 可中断动作序列

需要连续操作时使用 JSON 数组。每个动作默认重新校验并观察，失败立即停止并返回已完成步骤；`--max-actions` 防止失控循环。

```powershell
& $py -I -X utf8 $mobile batch --max-actions 8 --json '[
  {"action":"tap","space":"pixels","x":300,"y":740},
  {"action":"swipe","space":"pixels","x":300,"y":760,"to_x":300,"to_y":300},
  {"action":"key","key":"Home"}
]'
```

网关返回 4xx/5xx 时脚本会保留响应中的具体 `detail`，不要只重复同一个动作。控制结果未知时先重新截图确认，避免重复提交。
