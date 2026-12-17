import argparse
import asyncio
import json
import os
import secrets
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .airplay import PROFILES, AirPlay
from .control import PROJECT, ControlError, PhoneHid, key_report, text_key
from .perception import Perception, QwenVision
from .shortcuts import ShortcutInput, ShortcutStore
from .skydive.decision import TaskRequest
from .skydive.model import ModelConfig, UnifiedDualModeLLM, load_model
from .skydive.runtime import PhoneAgent
from .tree import compact_tree

HERE = Path(__file__).resolve().parent
COOKIE = "mobile_gateway_session"
MODEL_PATH = HERE / ".runtime" / "vision.json"
Unit = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]


class BindRequest(BaseModel):
    airplay_id: str = Field(max_length=64)
    bluetooth_id: str = Field(max_length=24)


class Action(BaseModel):
    binding_id: str = Field(max_length=32)
    action: Literal["move", "tap", "long_press", "swipe", "scroll", "text", "key", "shortcut"]
    x: Unit | None = None
    y: Unit | None = None
    to_x: Unit | None = None
    to_y: Unit | None = None
    width: int | None = Field(default=None, gt=0, le=8192)
    height: int | None = Field(default=None, gt=0, le=8192)
    duration_ms: int | None = Field(default=None, ge=30, le=1500)
    notches: int | None = Field(default=None, ge=-16, le=16)
    text: str | None = Field(default=None, min_length=1, max_length=128)
    key: str | None = Field(default=None, max_length=20)
    shortcut_id: str | None = Field(default=None, max_length=32)
    modifiers: set[Literal["Control", "Shift", "Alt", "Meta"]] = Field(default_factory=set)


class Login(BaseModel):
    token: str = Field(max_length=256)


@dataclass(frozen=True)
class Binding:
    id: str
    airplay_id: str
    bluetooth_id: str


def create_app(
    receiver: AirPlay, hid: PhoneHid, token: str | None = None, shortcut_path: Path | None = None,
    *, parser: QwenVision | None = None, config: ModelConfig | None = None,
    model_path: Path | None = None, model_factory=UnifiedDualModeLLM,
):
    config = config or ModelConfig()

    def vision_parser():
        if not config.ready:
            return None
        return QwenVision(config.base_url, config.model, config.token.get_secret_value(), dialect=config.dialect)

    binding = None
    control_lock = asyncio.Lock()
    bluetooth_error = None
    shortcuts = ShortcutStore(shortcut_path or HERE / ".runtime" / "shortcuts.json")
    frame_event = asyncio.Event()
    perception = Perception(
        lambda: (binding.id, live_frame()) if binding else (None, None), parser or vision_parser()
    )

    def signal_frame():
        nonlocal frame_event
        frame_event.set()
        frame_event = asyncio.Event()

    @asynccontextmanager
    async def lifespan(_app):
        nonlocal bluetooth_error
        loop = asyncio.get_running_loop()
        receiver.on_frame = lambda: loop.call_soon_threadsafe(signal_frame)
        receiver.start()
        try:
            try:
                await hid.start()
            except Exception as exc:
                bluetooth_error = str(exc)
            yield
        finally:
            await agent.stop()
            await hid.stop()
            await asyncio.to_thread(receiver.stop)
            receiver.on_frame = None

    app = FastAPI(
        title="Mobile Device Gateway", version="0.1.0", lifespan=lifespan,
        docs_url="/docs", redoc_url=None,
    )
    app.mount("/assets", StaticFiles(directory=HERE / "web"), name="assets")

    def valid(candidate):
        return bool(token) and secrets.compare_digest(candidate.encode("utf-8"), token.encode("utf-8"))

    def same_origin(request):
        try:
            origin = urlsplit(request.headers.get("origin", ""))
        except ValueError:
            return False
        return origin.scheme in {"http", "https"} and origin.netloc == request.headers.get("host")

    async def authenticate(request: Request):
        if not token:
            if request.headers.get("sec-fetch-site") == "cross-site" or (
                "origin" in request.headers and not same_origin(request)
            ):
                raise HTTPException(403, "请从网关同源页面访问")
            return
        authorization = request.headers.get("authorization", "")
        scheme, _, supplied = authorization.partition(" ")
        if scheme.lower() == "bearer" and valid(supplied):
            return
        if valid(request.cookies.get(COOKIE, "")):
            if request.method == "GET" or same_origin(request):
                return
            raise HTTPException(403, "Browser requests must come from this gateway")
        raise HTTPException(401, "A gateway token is required", headers={"WWW-Authenticate": "Bearer"})

    auth = [Depends(authenticate)]

    def live_frame(source=None):
        if binding:
            if source and source != binding.airplay_id:
                return None
            return receiver.frame(binding.airplay_id)
        if source:
            return receiver.frame(source)
        sources = receiver.sources()
        return sources[0][2] if len(sources) == 1 else None

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(HERE / "web" / "index.html", headers={
            "Cache-Control": "no-cache", "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; object-src 'none'",
        })

    @app.post("/api/v1/session", include_in_schema=False, status_code=204)
    async def login(data: Login, request: Request):
        if not same_origin(request):
            raise HTTPException(403, "Browser requests must come from this gateway")
        if not valid(data.token):
            raise HTTPException(401, "Invalid gateway token")
        response = Response(status_code=204)
        response.set_cookie(
            COOKIE, token, httponly=True, samesite="strict", secure=request.url.scheme == "https"
        )
        return response

    @app.get("/api/v1/device", dependencies=auth)
    async def status():
        sources = receiver.sources()
        frame = live_frame()
        peers = hid.peers()
        return JSONResponse({
            "receiver": {"name": receiver.name, "ready": receiver.ready, "error": receiver.error},
            "airplay": [{"id": source, "name": name} for source, name, _ in sources],
            "bluetooth": {
                "advertising": hid.advertising, "peers": peers, "error": bluetooth_error,
            },
            "binding": vars(binding) if binding else None,
            "frame": {
                "id": frame.sequence, "width": frame.width, "height": frame.height,
                "timestamp": frame.timestamp, "fps": round(frame.fps, 1),
            } if frame else None,
            "agent_model": config.model, "agent_ready": config.ready,
            "control_ready": bool(binding and frame and binding.bluetooth_id in peers),
        }, headers={"Cache-Control": "no-store"})

    @app.post("/api/v1/binding", dependencies=auth)
    async def bind(data: BindRequest):
        nonlocal binding
        async with control_lock:
            if agent.active:
                raise HTTPException(409, "请先停止 AI 任务再更换绑定")
            if receiver.frame(data.airplay_id) is None or data.bluetooth_id not in hid.peers():
                raise HTTPException(409, "Select a connected AirPlay source and Bluetooth HID peer")
            binding = Binding(secrets.token_hex(16), data.airplay_id, data.bluetooth_id)
            signal_frame()
            return vars(binding)

    @app.delete("/api/v1/binding", dependencies=auth, status_code=204)
    async def unbind():
        nonlocal binding
        async with control_lock:
            binding = None
            await agent.stop()
            signal_frame()
        return Response(status_code=204)

    @app.get("/api/v1/shortcuts", dependencies=auth)
    async def list_shortcuts():
        return list(shortcuts.entries.values())

    def save_shortcut(data, shortcut_id=None):
        try:
            return shortcuts.put(data, shortcut_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/v1/shortcuts", dependencies=auth, status_code=201)
    async def add_shortcut(data: ShortcutInput):
        return save_shortcut(data)

    @app.put("/api/v1/shortcuts/{shortcut_id}", dependencies=auth)
    async def update_shortcut(shortcut_id: str, data: ShortcutInput):
        if shortcut_id not in shortcuts.entries:
            raise HTTPException(404, "Shortcut not found")
        return save_shortcut(data, shortcut_id)

    @app.delete("/api/v1/shortcuts/{shortcut_id}", dependencies=auth, status_code=204)
    async def delete_shortcut(shortcut_id: str):
        if shortcut_id not in shortcuts.entries:
            raise HTTPException(404, "Shortcut not found")
        shortcuts.remove(shortcut_id)
        return Response(status_code=204)

    @app.get("/api/v1/image.jpg", dependencies=auth, responses={200: {"content": {"image/jpeg": {}}}})
    async def image(source: str | None = None):
        frame = live_frame(source)
        if frame is None:
            raise HTTPException(503, "No live frame for this source")
        return Response(frame.jpeg, media_type="image/jpeg", headers={
            "Cache-Control": "no-store",
            "X-Frame-Id": str(frame.sequence), "X-Frame-Width": str(frame.width),
            "X-Frame-Height": str(frame.height), "X-Frame-Timestamp": str(frame.timestamp),
        })

    @app.get("/api/v1/tree", dependencies=auth)
    async def structure_tree(
        compact: bool = False,
        match: Annotated[str | None, Query(max_length=100)] = None,
        limit: Annotated[int, Query(ge=1, le=40)] = 12,
        since: Annotated[str | None, Query(max_length=24)] = None,
        after: Annotated[int | None, Query(ge=0)] = None,
        wait_ms: Annotated[int, Query(ge=0, le=3000)] = 0,
    ):
        snapshot, code = await perception.read(after, wait_ms)
        if code == 200 and compact:
            snapshot = compact_tree(snapshot, match, limit, since)
        return JSONResponse(snapshot, status_code=code, headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/video.mjpeg", dependencies=auth)
    async def video(request: Request, source: str | None = None):
        async def frames():
            sequence = 0
            yield b"--frame\r\n"
            while not await request.is_disconnected():
                next_frame = frame_event
                frame = live_frame(source)
                if frame and frame.sequence != sequence:
                    sequence = frame.sequence
                    headers = (
                        f"Content-Type: image/jpeg\r\nContent-Length: {len(frame.jpeg)}\r\n"
                        f"X-Frame-Id: {sequence}\r\n"
                        f"X-Frame-Received-Monotonic-Ns: {frame.received_ns}\r\n"
                        f"X-Frame-Ready-Monotonic-Ns: {frame.ready_ns}\r\n\r\n"
                    )
                    yield headers.encode("ascii") + frame.jpeg + b"\r\n--frame\r\n"
                    continue
                try:
                    await asyncio.wait_for(next_frame.wait(), timeout=1)
                except TimeoutError:
                    sequence = 0  # Refresh static MJPEG for decoders waiting for the next part.
        return StreamingResponse(
            frames(), media_type="multipart/x-mixed-replace; boundary=frame",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/v1/control", dependencies=auth)
    async def control(data: Action):
        return await dispatch(data)

    async def dispatch(data: Action, *, from_agent=False):
        async with control_lock:
            if not from_agent and agent.active:
                raise HTTPException(409, "请先停止 AI 任务再手动操作")
            selected = binding
            if selected is None or data.binding_id != selected.id:
                raise HTTPException(409, "Bind the AirPlay and Bluetooth devices first")
            peer = selected.bluetooth_id
            position = data.action not in {"text", "key", "shortcut"}

            def check():
                frame = receiver.frame(selected.airplay_id)
                if frame is None:
                    raise HTTPException(409, "The bound AirPlay stream disconnected")
                if (position or from_agent) and (data.width, data.height) != (frame.width, frame.height):
                    raise HTTPException(409, "The screen orientation or frame size changed")
                return frame

            if peer not in hid.peers():
                raise HTTPException(409, "The bound Bluetooth device disconnected")
            before_frame = check().sequence
            try:
                if data.action == "text":
                    if data.text is None:
                        raise HTTPException(422, "Provide text")
                    keys = [text_key(char) for char in data.text]
                    for modifiers, usage in keys:
                        check()
                        await hid.press(peer, modifiers, usage)
                elif data.action in {"key", "shortcut"}:
                    key, modifiers = data.key, data.modifiers
                    if data.action == "shortcut":
                        entry = shortcuts.entries.get(data.shortcut_id)
                        if entry is None:
                            raise HTTPException(404, "Shortcut not found")
                        key, modifiers = entry.key, entry.modifiers
                    if key == "Home":
                        await hid.home(peer)
                    elif key == "AppSwitcher":
                        await hid.app_switcher(peer)
                    else:
                        await hid.press(peer, *key_report(key, modifiers))
                else:
                    if data.x is None or data.y is None:
                        raise HTTPException(422, "Provide normalized x and y coordinates")
                    if data.action == "swipe" and (data.to_x is None or data.to_y is None):
                        raise HTTPException(422, "Provide the swipe endpoint")
                    if data.action == "scroll" and not data.notches:
                        raise HTTPException(422, "Provide nonzero scroll notches")
                    if data.duration_ms is None:
                        data.duration_ms = {"swipe": 360, "long_press": 650}.get(data.action, 45)
                    await hid.gesture(peer, data, check)
            except (ValueError, ControlError, OSError) as exc:
                code = 422 if isinstance(exc, ValueError) else 409
                raise HTTPException(code, str(exc)) from exc
            return {"ok": True, "sent_after_frame": before_frame}

    def get_bound_frame(binding_id):
        if not binding or binding.id != binding_id:
            raise HTTPException(409, "请先绑定手机，或刷新已变更的绑定")
        frame = receiver.frame(binding.airplay_id)
        if frame is None or binding.bluetooth_id not in hid.peers():
            raise HTTPException(409, "投屏或蓝牙已断开")
        return frame

    async def send_hid(data):
        return await dispatch(Action.model_validate(data), from_agent=True)

    agent = PhoneAgent(get_bound_frame, send_hid, model_factory)

    def can_configure(request):
        # Only a direct loopback connection may select the destination for screenshots.
        return bool(model_path and request.client and request.client.host in ("127.0.0.1", "::1")
                    and request.url.hostname in ("127.0.0.1", "localhost", "::1")
                    and not any(k in request.headers for k in ("forwarded", "x-forwarded-for", "x-real-ip")))

    @app.get("/api/v1/agent/model", dependencies=auth)
    async def model_info(request: Request):
        return JSONResponse({**config.public(), "editable": can_configure(request)},
                            headers={"Cache-Control": "no-store"})

    @app.put("/api/v1/agent/model", dependencies=auth)
    async def configure(request: Request):
        nonlocal config, perception
        if not can_configure(request):
            raise HTTPException(403, "请在网关本机修改模型配置")
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError
            # Omitting the token keeps it only for the exact same API root.
            new = ModelConfig.model_validate(body)
            if "token" not in body and new.base_url == config.base_url:
                new.token = config.token
            if not new.ready and body.get("token") != "":
                raise ValueError
        except ValueError:
            raise HTTPException(422, "检查 API 地址、模型名称和密钥") from None
        if agent.active:
            raise HTTPException(409, "请先停止任务再修改模型配置")
        try:
            new.save(model_path)
        except OSError:
            raise HTTPException(500, "无法保存本机配置，请检查目录权限") from None
        config = new
        perception = Perception(lambda: (binding.id, live_frame()) if binding else (None, None),
                                vision_parser())
        return await model_info(request)

    @app.post("/api/v1/agent/tasks", dependencies=auth, status_code=202)
    async def start_task(data: TaskRequest):
        async with control_lock:
            return agent.start(data, config)

    @app.post("/api/v1/agent/stop", dependencies=auth)
    async def stop_task():
        await agent.stop()
        return agent.state

    @app.get("/api/v1/agent/state", dependencies=auth)
    async def task_state():
        return JSONResponse(agent.state, headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/agent/events", dependencies=auth)
    async def task_events(request: Request):
        async def stream():
            while not await request.is_disconnected():
                changed = agent.changed
                yield "data: " + json.dumps(agent.state, ensure_ascii=False) + "\n\n"
                while not changed.is_set():
                    try:
                        await asyncio.wait_for(changed.wait(), 12)
                    except TimeoutError:
                        yield ": keepalive\n\n"
        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    return app


def main():
    parser = argparse.ArgumentParser(description="Serve one iPhone over AirPlay and Bluetooth HID.")
    parser.add_argument("--bind", default="0.0.0.0")
    parser.add_argument("--port", default=8765, type=int)
    parser.add_argument("--receiver-name", default="Mobile Agent AirPlay")
    parser.add_argument("--airplay-profile", choices=PROFILES, default="720p30")
    parser.add_argument("--video-fps", type=int, choices=range(10, 61), metavar="10–60", default=30)
    parser.add_argument("--vision-url", default=os.environ.get("MOBILE_GATEWAY_VISION_URL"),
                        help="Trusted OpenAI-compatible vision API root, including /v1")
    parser.add_argument("--vision-model", default=os.environ.get("MOBILE_GATEWAY_VISION_MODEL"))
    parser.add_argument("--vision-token-file", type=Path, default=os.environ.get("MOBILE_GATEWAY_VISION_TOKEN_FILE"))
    parser.add_argument("--airplay-host", type=Path, default=next(
        PROJECT.glob("iPhoneMirror-v1.8.3-win-x64/**/Wireless/iPhoneMirror.WirelessHost.exe"), None
    ))
    parser.add_argument("--dialect", choices=("deepseek", "openai", "qwen"),
                        default=os.getenv("MOBILE_GATEWAY_DIALECT"))
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("AirPlay and BLE HID require Windows")
    if args.airplay_host is None:
        parser.error("Provide the iPhoneMirror v1.8.3 WirelessHost path with --airplay-host")
    receiver = AirPlay(args.airplay_host, args.receiver_name, args.airplay_profile, args.video_fps)
    try:
        cfg, locked = load_model(args, MODEL_PATH)
    except (ValueError, OSError):
        parser.error("Invalid model settings or unreadable token file")
    print(f"WARNING: No login. Anyone reaching {args.bind}:{args.port} can view and control the phone.")
    uvicorn.run(create_app(receiver, PhoneHid(), config=cfg, model_path=None if locked else MODEL_PATH),
                host=args.bind, port=args.port, proxy_headers=False, timeout_graceful_shutdown=3)


if __name__ == "__main__":
    main()
