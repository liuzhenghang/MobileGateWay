import argparse
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import secrets
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
import uvicorn

from .airplay import AirPlay, PROFILES
from .control import ControlError, PROJECT, PhoneHid, key_report, text_key
from .perception import Perception, QwenVision
from .shortcuts import ShortcutInput, ShortcutStore
from .tree import compact_tree


HERE = Path(__file__).resolve().parent
COOKIE = "mobile_gateway_session"
DEFAULT_VISION_URL = "https://ai.v.qxhua21.cn/v1"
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
    receiver: AirPlay, hid: PhoneHid, token: str, shortcut_path: Path | None = None,
    *, parser: QwenVision | None = None,
):
    binding = None
    control_lock = asyncio.Lock()
    bluetooth_error = None
    shortcuts = ShortcutStore(shortcut_path or HERE / ".runtime" / "shortcuts.json")
    frame_event = asyncio.Event()
    perception = Perception(
        lambda: (binding.id, live_frame()) if binding else (None, None), parser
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
            await hid.stop()
            await asyncio.to_thread(receiver.stop)
            receiver.on_frame = None

    app = FastAPI(
        title="Mobile Device Gateway", version="0.1.0", lifespan=lifespan,
        docs_url="/docs", redoc_url=None,
    )
    app.mount("/assets", StaticFiles(directory=HERE / "web"), name="assets")

    def valid(candidate):
        return secrets.compare_digest(candidate.encode("utf-8"), token.encode("utf-8"))

    def same_origin(request):
        origin = urlsplit(request.headers.get("origin", ""))
        return origin.scheme in {"http", "https"} and origin.netloc == request.headers.get("host")

    async def authenticate(request: Request):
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
        return FileResponse(HERE / "web" / "index.html", headers={"Cache-Control": "no-cache"})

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
            "control_ready": bool(binding and frame and binding.bluetooth_id in peers),
        }, headers={"Cache-Control": "no-store"})

    @app.post("/api/v1/binding", dependencies=auth)
    async def bind(data: BindRequest):
        nonlocal binding
        async with control_lock:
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
            while not await request.is_disconnected():
                next_frame = frame_event
                frame = live_frame(source)
                if frame and frame.sequence != sequence:
                    sequence = frame.sequence
                    headers = (
                        f"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: {len(frame.jpeg)}\r\n"
                        f"X-Frame-Id: {sequence}\r\n"
                        f"X-Frame-Received-Monotonic-Ns: {frame.received_ns}\r\n"
                        f"X-Frame-Ready-Monotonic-Ns: {frame.ready_ns}\r\n\r\n"
                    )
                    yield headers.encode("ascii") + frame.jpeg + b"\r\n"
                    continue
                try:
                    await asyncio.wait_for(next_frame.wait(), timeout=1)
                except TimeoutError:
                    pass
        return StreamingResponse(
            frames(), media_type="multipart/x-mixed-replace; boundary=frame",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/v1/control", dependencies=auth)
    async def control(data: Action):
        async with control_lock:
            selected = binding
            if selected is None or data.binding_id != selected.id:
                raise HTTPException(409, "Bind the AirPlay and Bluetooth devices first")
            peer = selected.bluetooth_id
            position = data.action not in {"text", "key", "shortcut"}

            def check():
                frame = receiver.frame(selected.airplay_id)
                if frame is None:
                    raise HTTPException(409, "The bound AirPlay stream disconnected")
                if position and (data.width, data.height) != (frame.width, frame.height):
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

    return app


def load_token():
    if token := os.environ.get("MOBILE_GATEWAY_TOKEN"):
        if len(token) < 24:
            raise SystemExit("MOBILE_GATEWAY_TOKEN must have at least 24 characters")
        return token
    runtime = HERE / ".runtime"
    runtime.mkdir(exist_ok=True)
    token_path = runtime / "token.txt"
    try:
        with token_path.open("x", encoding="ascii") as file:
            file.write(secrets.token_urlsafe(32) + "\n")
    except FileExistsError:
        pass
    token = token_path.read_text(encoding="ascii").strip()
    if len(token) < 24:
        raise SystemExit("The gateway token file is invalid")
    return token


def main():
    parser = argparse.ArgumentParser(description="Serve one iPhone over AirPlay and Bluetooth HID.")
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", default=8765, type=int)
    parser.add_argument("--receiver-name", default="Mobile Agent AirPlay")
    parser.add_argument("--airplay-profile", choices=PROFILES, default="720p30")
    parser.add_argument("--video-fps", type=int, choices=range(10, 61), metavar="10–60", default=30)
    parser.add_argument("--vision-url", default=os.environ.get("MOBILE_GATEWAY_VISION_URL", DEFAULT_VISION_URL),
                        help="Trusted OpenAI-compatible vision API root, including /v1")
    parser.add_argument("--vision-model", default=os.environ.get("MOBILE_GATEWAY_VISION_MODEL", "qwen35-9b"))
    parser.add_argument("--vision-token-file", type=Path, default=os.environ.get("MOBILE_GATEWAY_VISION_TOKEN_FILE"))
    parser.add_argument("--airplay-host", type=Path, default=next(
        PROJECT.glob("iPhoneMirror-v1.8.3-win-x64/**/Wireless/iPhoneMirror.WirelessHost.exe"), None
    ))
    args = parser.parse_args()
    if args.airplay_host is None:
        parser.error("Provide the iPhoneMirror v1.8.3 WirelessHost path with --airplay-host")
    receiver = AirPlay(args.airplay_host, args.receiver_name, args.airplay_profile, args.video_fps)
    token_file = args.vision_token_file
    if token_file is None and args.vision_url.rstrip("/") == DEFAULT_VISION_URL:
        token_file = PROJECT / "pi_agent" / ".runtime" / "model-key.txt"
    screen_parser = QwenVision(
        args.vision_url, args.vision_model, os.environ.get("MOBILE_GATEWAY_VISION_TOKEN"), token_file,
    )
    uvicorn.run(create_app(receiver, PhoneHid(), load_token(), parser=screen_parser),
                host=args.bind, port=args.port, timeout_graceful_shutdown=3)


if __name__ == "__main__":
    main()
