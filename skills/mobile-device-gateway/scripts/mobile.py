import argparse
import hashlib
import json
import sys
import tempfile
import time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


TOKEN_FILE = Path("C:/Dev/MobileAgent/mobile_gateway/.runtime/token.txt")
BASE = "http://127.0.0.1:8765/api/v1/"
POINTERS = ("tap", "move", "long_press", "swipe", "scroll")
KEY_ACTIONS = ("text", "key", "shortcut")
OBSERVE_WAIT = ("none", "smart", "stable")


class GatewayError(RuntimeError):
    def __init__(self, message, code=None, detail=None):
        super().__init__(message)
        self.code = code
        self.detail = detail


class RejectRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


HTTP = build_opener(ProxyHandler({}), RejectRedirect())


def request(route, body=None, query=None):
    if route not in ("device", "image.jpg", "control"):
        raise ValueError("不支持此网关接口。")
    try:
        token = TOKEN_FILE.read_text(encoding="utf-8-sig").strip()
    except OSError as exc:
        raise GatewayError("找不到手机网关令牌文件。", detail=str(exc)) from exc
    if not token:
        raise GatewayError("手机网关令牌为空。")
    url = BASE + route
    if query:
        url += "?" + urlencode({k: v for k, v in query.items() if v is not None})
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = Request(url, data=payload, method="POST" if body is not None else "GET", headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json",
        "Cache-Control": "no-store",
    })
    try:
        with HTTP.open(req, timeout=9) as response:
            if route == "image.jpg":
                if response.headers.get_content_type() != "image/jpeg":
                    raise GatewayError("网关没有返回 JPEG。")
                return {
                    "bytes": response.read(),
                    "frame_id": int(response.headers["X-Frame-Id"]),
                    "width": int(response.headers["X-Frame-Width"]),
                    "height": int(response.headers["X-Frame-Height"]),
                    "timestamp": float(response.headers.get("X-Frame-Timestamp", "0")),
                }
            return json.load(response)
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        detail = raw.strip()
        try:
            payload = json.loads(raw)
            detail = payload.get("detail") or payload.get("message") or raw
        except (TypeError, ValueError):
            pass
        detail = " ".join(str(detail).split())[:500]
        message = f"手机网关 HTTP {exc.code}: {detail or '未提供错误详情'}"
        raise GatewayError(message, code=exc.code, detail=detail) from exc
    except (URLError, TimeoutError) as exc:
        message = "控制结果未知，请重新截图确认。" if body is not None else "无法读取手机网关。"
        raise GatewayError(message, detail=str(exc)) from exc


def _folder():
    folder = Path.cwd() / ".mobile-gateway"
    folder.mkdir(exist_ok=True)
    return folder


def _atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        handle.write(data)
        temporary = Path(handle.name)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _image_score(first, second, boxes=None):
    """Return a normalized mean pixel difference, optionally over static regions."""
    from PIL import Image, ImageChops, ImageStat

    with Image.open(BytesIO(first)) as left, Image.open(BytesIO(second)) as right:
        left = left.convert("L")
        right = right.convert("L").resize(left.size, Image.LANCZOS)
        if boxes is None:
            boxes = [(0, 0, left.width, left.height)]
        scores = []
        for box in boxes:
            a = left.crop(box).resize((64, 64), Image.LANCZOS)
            b = right.crop(box).resize((64, 64), Image.LANCZOS)
            scores.append(sum(ImageStat.Stat(ImageChops.difference(a, b)).mean) / 255)
        return sum(scores) / len(scores)


def _static_score(first, second, width, height):
    # Avoid the central video/content area while detecting keyboard, modal and page changes.
    boxes = [
        (0, 0, width, max(1, int(height * .22))),
        (0, int(height * .78), width, height),
        (0, int(height * .20), max(1, int(width * .18)), int(height * .80)),
        (int(width * .82), int(height * .20), width, int(height * .80)),
    ]
    return _image_score(first, second, boxes)


def _parse_crop(value, width, height):
    if not value:
        return None
    try:
        x, y, w, h = (int(part.strip()) for part in value.split(","))
    except (TypeError, ValueError) as exc:
        raise ValueError("--crop 应为 x,y,w,h 像素坐标。") from exc
    if w <= 0 or h <= 0 or x < 0 or y < 0 or x + w > width or y + h > height:
        raise ValueError(f"裁剪区域超出 {width}x{height} 画面。")
    return x, y, w, h


def _write_capture(image, frame, binding, args, previous=None):
    from PIL import Image

    folder = _folder()
    raw = image["bytes"]
    digest = hashlib.sha256(raw).hexdigest()
    latest = folder / "latest.jpg"
    unchanged = bool(previous and previous.get("sha256") == digest)
    if not unchanged:
        _atomic_write(latest, raw)
    metadata = {
        "frame_id": frame["frame_id"], "width": frame["width"], "height": frame["height"],
        "binding": binding, "timestamp": frame.get("timestamp", 0), "sha256": digest,
        "unchanged": unchanged,
    }
    _atomic_write(latest.with_suffix(".json"), json.dumps(metadata, ensure_ascii=False).encode("utf-8"))

    view_path = latest
    crop = _parse_crop(args.crop, frame["width"], frame["height"])
    scale = max(1, int(args.scale or 1))
    if crop or scale != 1:
        with Image.open(BytesIO(raw)) as picture:
            view = picture.crop((crop[0], crop[1], crop[0] + crop[2], crop[1] + crop[3])) if crop else picture.copy()
            if scale != 1:
                view = view.resize((view.width * scale, view.height * scale), Image.LANCZOS)
            buffer = BytesIO()
            view.save(buffer, format="JPEG", quality=92)
        view_path = folder / "view.jpg"
        _atomic_write(view_path, buffer.getvalue())
        metadata["view"] = {
            "x": crop[0] if crop else 0, "y": crop[1] if crop else 0,
            "width": crop[2] if crop else frame["width"],
            "height": crop[3] if crop else frame["height"], "scale": scale,
        }
    if args.save_as:
        save_path = Path(args.save_as)
        if not save_path.is_absolute():
            save_path = Path.cwd() / save_path
        _atomic_write(save_path, view_path.read_bytes())
        view_path = save_path
    if args.save_history:
        _atomic_write(folder / "history" / f"frame-{frame['frame_id']}.jpg", raw)
    return {**metadata, "path": str(view_path)}


def screenshot(after=None, wait="none", settle_ms=300, timeout_ms=3000, crop=None,
               scale=1, save_as=None, save_history=False):
    device = request("device")
    if not device["binding"] or not device["frame"]:
        raise GatewayError("请先连接投屏并绑定手机。")
    deadline = time.monotonic() + timeout_ms / 1000
    chosen = None
    while True:
        chosen = request("image.jpg")
        if after is None or chosen["frame_id"] > after:
            break
        if time.monotonic() >= deadline:
            raise GatewayError("还没有收到操作后的新画面，请稍后重新截图。")
        time.sleep(.12)

    stable = wait == "none"
    if wait in {"smart", "stable"}:
        stable_deadline = min(deadline, time.monotonic() + max(settle_ms, 2000) / 1000)
        previous = chosen
        same = 0
        threshold = .045 if wait == "smart" else .022
        started = time.monotonic()
        while time.monotonic() < stable_deadline:
            time.sleep(.10)
            current = request("image.jpg")
            score = _static_score(previous["bytes"], current["bytes"], current["width"], current["height"])
            previous = current
            chosen = current
            if score <= threshold:
                same += 1
                if same >= 2 and (time.monotonic() - started) * 1000 >= settle_ms:
                    stable = True
                    break
            else:
                same = 0
    current = request("device")
    if current["binding"] != device["binding"] or not current["frame"]:
        raise GatewayError("手机绑定已变化，请重新截图。")
    args = SimpleNamespace(crop=crop, scale=scale, save_as=save_as, save_history=save_history)
    folder = _folder()
    previous_meta = json.loads((folder / "latest.json").read_text(encoding="utf-8")) if (folder / "latest.json").exists() else None
    result = _write_capture(chosen, chosen, device["binding"]["id"], args, previous_meta)
    result.update({"wait": wait, "stable": stable})
    _atomic_write(folder / "latest.json", json.dumps(result, ensure_ascii=False).encode("utf-8"))
    return result


def _read_observed():
    path = _folder() / "latest.json"
    if not path.exists():
        raise ValueError("请先截图并查看图片。")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("latest.json 无法读取，请重新截图。") from exc


def _unit(value, axis, frame, space):
    if value is None:
        return None
    if space == "normalized":
        result = float(value)
    elif space == "pixels":
        limit = frame["width"] if axis == "x" else frame["height"]
        if value < 0 or value > limit:
            raise ValueError(f"{axis} 像素坐标必须在 0 到 {limit} 之间。")
        result = float(value) / limit
    else:
        result = float(value) / 1000
    if not 0 <= result <= 1:
        raise ValueError(f"{axis} 坐标必须落在画面范围内。")
    return round(result, 6)


def _verify_pointer_frame(observed, device, args):
    binding = device["binding"]["id"]
    frame = device["frame"]
    expected = args.frame_id if args.frame_id is not None else observed["frame_id"]
    if (observed.get("binding") != binding or observed["frame_id"] != expected
            or observed["width"] != frame["width"] or observed["height"] != frame["height"]):
        raise ValueError("截图编号、绑定或方向不匹配，请重新截图。")
    if args.force:
        return
    latest = (_folder() / "latest.jpg").read_bytes()
    current = request("image.jpg")
    score = _static_score(latest, current["bytes"], frame["width"], frame["height"])
    if score > .20:
        stale = _folder() / "stale.jpg"
        _atomic_write(stale, current["bytes"])
        _atomic_write(_folder() / "stale.json", json.dumps({
            "frame_id": current["frame_id"], "width": current["width"],
            "height": current["height"], "score": round(score, 4), "path": str(stale),
        }, ensure_ascii=False).encode("utf-8"))
        raise ValueError(f"点击前画面已变化（差异 {score:.2f}），请先读取 {stale} 再定位。")


def _body_for(args, device, action=None):
    frame = device["frame"]
    action = action or args.action
    body = {
        "action": action, "binding_id": device["binding"]["id"],
        "width": frame["width"], "height": frame["height"],
        "x": _unit(args.x, "x", frame, args.space),
        "y": _unit(args.y, "y", frame, args.space),
        "to_x": _unit(args.to_x, "x", frame, args.space),
        "to_y": _unit(args.to_y, "y", frame, args.space),
        "text": args.text, "key": args.key, "modifiers": args.modifier,
        "shortcut_id": args.shortcut_id, "duration_ms": args.duration_ms,
        "notches": args.notches,
    }
    return {key: value for key, value in body.items() if value is not None}


def _send(args, action=None, observe=True):
    device = request("device")
    if not device["control_ready"] or not device["binding"] or not device["frame"]:
        raise GatewayError("手机未处于可控制状态，请查看 status。")
    action = action or args.action
    if action in POINTERS:
        observed = _read_observed()
        if args.x is None or args.y is None:
            raise ValueError("请提供坐标；使用 --space pixels 可直接传像素坐标。")
        _verify_pointer_frame(observed, device, args)
        if action == "swipe" and (args.to_x is None or args.to_y is None):
            raise ValueError("请提供 swipe 的终点坐标。")
    if action == "text" and not args.text:
        raise ValueError("请提供非空文本。")
    if action == "key" and not args.key:
        raise ValueError("请提供 --key。")
    if action == "shortcut" and not args.shortcut_id:
        raise ValueError("请提供 --shortcut-id。")
    sent = request("control", body=_body_for(args, device, action))
    result = {"sent": True, "action": action, "sent_after_frame": sent["sent_after_frame"]}
    if observe:
        result["observation"] = screenshot(
            after=sent["sent_after_frame"], wait=args.wait, settle_ms=args.settle_ms,
            timeout_ms=args.timeout_ms, crop=None, scale=1, save_as=None, save_history=False,
        )
    return result


def control(args):
    if args.action == "clear":
        args.key, args.modifier = "a", ["Meta"]
        _send(args, "key", observe=False)
        args.key, args.modifier = "Backspace", []
        return _send(args, "key", observe=args.observe)
    if args.action == "replace":
        if not args.text:
            raise ValueError("replace 需要 --text。")
        args.key, args.modifier = "a", ["Meta"]
        _send(args, "key", observe=False)
        args.key, args.modifier = "Backspace", []
        _send(args, "key", observe=False)
        args.text = args.text
        return _send(args, "text", observe=args.observe)
    if args.action == "backspace":
        count = max(1, args.repeat)
        result = None
        args.key, args.modifier = "Backspace", []
        for index in range(count):
            result = _send(args, "key", observe=args.observe and index == count - 1)
        return result
    return _send(args, observe=args.observe)


def batch(args):
    try:
        specs = json.loads(args.json_actions)
    except ValueError as exc:
        raise ValueError("--json 必须是动作数组。") from exc
    if not isinstance(specs, list) or not specs:
        raise ValueError("--json 必须是非空动作数组。")
    results = []
    defaults = {
        "action": None, "x": None, "y": None, "to_x": None, "to_y": None,
        "space": "normalized", "frame_id": None, "text": None, "key": None,
        "shortcut_id": None, "modifier": [], "duration_ms": None, "notches": None,
        "repeat": 1, "force": False,
    }
    try:
        for index, spec in enumerate(specs[:args.max_actions]):
            if not isinstance(spec, dict) or "action" not in spec:
                raise ValueError(f"第 {index + 1} 个动作缺少 action。")
            values = {**defaults, **vars(args)}
            values.update(spec)
            values["observe"] = bool(spec.get("observe", args.observe))
            values["modifier"] = spec.get("modifier", spec.get("modifiers", []))
            item = SimpleNamespace(**values)
            try:
                results.append(control(item))
            except (GatewayError, RuntimeError, ValueError) as exc:
                raise RuntimeError(json.dumps({"stopped_at": index, "completed": results, "error": str(exc)}, ensure_ascii=False)) from exc
    except KeyboardInterrupt:
        return {"interrupted": True, "completed": results, "count": len(results)}
    return {"completed": results, "count": len(results)}


def _status():
    device = request("device")
    return {
        "control_ready": device["control_ready"], "receiver": device["receiver"],
        "airplay_connected": bool(device["airplay"]),
        "bluetooth_connected": bool(device["bluetooth"]["peers"]),
        "bound": device["binding"] is not None, "frame": device["frame"],
    }


def _add_control_args(parser):
    parser.add_argument("action", choices=(*POINTERS, *KEY_ACTIONS, "clear", "replace", "backspace"))
    for field in ("x", "y", "to-x", "to-y"):
        parser.add_argument("--" + field, type=float)
    parser.add_argument("--space", choices=("normalized", "pixels", "1000"), default="normalized")
    parser.add_argument("--frame-id", type=int)
    for field in ("text", "key", "shortcut-id"):
        parser.add_argument("--" + field)
    parser.add_argument("--modifier", "--modifiers", action="append", choices=("Control", "Shift", "Alt", "Meta"), default=[])
    parser.add_argument("--duration-ms", type=int)
    parser.add_argument("--notches", type=int)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--force", action="store_true", help="跳过点击前的静态区域一致性检查")
    parser.add_argument("--no-observe", dest="observe", action="store_false", default=True)
    parser.add_argument("--wait", choices=OBSERVE_WAIT, default="smart")
    parser.add_argument("--settle-ms", type=int, default=300)
    parser.add_argument("--timeout-ms", type=int, default=3000)


def main():
    parser = argparse.ArgumentParser(description="通过 Mobile Device Gateway 观察并控制 iPhone。")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status")
    capture = commands.add_parser("screenshot")
    capture.add_argument("--after", type=int)
    capture.add_argument("--wait", choices=OBSERVE_WAIT, default="none")
    capture.add_argument("--settle-ms", type=int, default=300)
    capture.add_argument("--timeout-ms", type=int, default=3000)
    capture.add_argument("--crop", help="x,y,w,h 像素区域")
    capture.add_argument("--scale", type=int, default=1)
    capture.add_argument("--save-as")
    capture.add_argument("--save-history", action="store_true")
    operate = commands.add_parser("control")
    _add_control_args(operate)
    grouped = commands.add_parser("batch", help="逐个执行动作，每一步都重新观察并在失败时停止")
    grouped.add_argument("--json", dest="json_actions", required=True)
    grouped.add_argument("--max-actions", type=int, default=32)
    grouped.add_argument("--wait", choices=OBSERVE_WAIT, default="smart")
    grouped.add_argument("--settle-ms", type=int, default=300)
    grouped.add_argument("--timeout-ms", type=int, default=3000)
    grouped.add_argument("--no-observe", dest="observe", action="store_false", default=True)
    args = parser.parse_args()
    if args.command == "status":
        return _status()
    if args.command == "screenshot":
        return screenshot(args.after, args.wait, args.settle_ms, args.timeout_ms,
                          args.crop, args.scale, args.save_as, args.save_history)
    if args.command == "control":
        return control(args)
    return batch(args)


if __name__ == "__main__":
    try:
        print(json.dumps(main(), ensure_ascii=False, separators=(",", ":")))
    except (OSError, GatewayError, RuntimeError, ValueError) as exc:
        payload = {"error": str(exc)}
        if isinstance(exc, GatewayError) and exc.code is not None:
            payload["http_status"] = exc.code
        print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1) from exc
