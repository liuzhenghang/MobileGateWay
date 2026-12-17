import logging
import os
import struct
import subprocess
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

import numpy as np
from PIL import Image

if os.name == "nt":
    import pywintypes
    import win32event
    import win32file
    import win32pipe


LOG = logging.getLogger(__name__)
HEADER_SIZE = 392
HEADER = struct.Struct("<IHH9I")
MAGIC = 0x50414D49
MAX_PAYLOAD = 64 * 1024 * 1024
PROFILES = {"720p30": (1280, 720, 30), "1080p60": (1920, 1080, 60)}


@dataclass(frozen=True)
class Frame:
    sequence: int
    width: int
    height: int
    timestamp: float
    jpeg: bytes
    fps: float = 0
    received_ns: int = 0
    ready_ns: int = 0


def decode_frame(data, width, height, strides, sizes):
    if not (0 < width <= 8192 and 0 < height <= 8192) or sum(sizes) > len(data):
        raise ValueError("Invalid AirPlay frame geometry")
    channels = []
    offset = 0
    shapes = [(height, width), ((height + 1) // 2, (width + 1) // 2),
              ((height + 1) // 2, (width + 1) // 2)]
    for (rows, cols), pitch, size in zip(shapes, strides, sizes):
        if pitch < cols or (rows - 1) * pitch + cols > size:
            raise ValueError("Invalid AirPlay plane")
        channels.append(np.ndarray(
            (rows, cols), dtype=np.uint8, buffer=data, offset=offset, strides=(pitch, 1)
        ))
        offset += size
    y, cb, cr = channels
    # Full-range BT.709 with coefficients scaled by 64 for 16-bit arithmetic.
    y = y.astype(np.int16) << 6
    cb = cb.repeat(2, axis=0).repeat(2, axis=1)[:height, :width].astype(np.int16) - 128
    cr = cr.repeat(2, axis=0).repeat(2, axis=1)[:height, :width].astype(np.int16) - 128
    rgb = np.empty((height, width, 3), dtype=np.uint8)
    rgb[..., 0] = np.clip((y + 101 * cr + 32) >> 6, 0, 255)
    rgb[..., 1] = np.clip((y - 12 * cb - 30 * cr + 32) >> 6, 0, 255)
    rgb[..., 2] = np.clip((y + 119 * cb + 32) >> 6, 0, 255)
    image = Image.fromarray(rgb)
    output = BytesIO()
    image.save(output, format="JPEG", quality=82)
    return output.getvalue()


class AirPlay:
    def __init__(self, executable: Path, name: str, profile: str = "720p30", max_fps: int = 30):
        self.executable = executable.resolve(strict=True)
        self.name = name
        self.profile = profile
        self.max_fps = min(max_fps, PROFILES[profile][2])
        self.on_frame = None
        self.lock = threading.Lock()
        self.devices = {}
        self.frames = {}
        self.ready = False
        self.error = None
        self.process = None
        self.thread = None
        self.stop_event = None
        self.sequence = 0

    def start(self):
        suffix = uuid.uuid4().hex
        pipe_name = rf"\\.\pipe\MobileGateway-{suffix}"
        event_name = rf"Local\MobileGatewayStop-{suffix}"
        self.stop_event = win32event.CreateEvent(None, True, False, event_name)
        pipe = win32pipe.CreateNamedPipe(
            pipe_name, win32pipe.PIPE_ACCESS_DUPLEX | 0x00080000,
            win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_REJECT_REMOTE_CLIENTS,
            1, 65536, 65536, 0, None,
        )
        width, height, fps = map(str, PROFILES[self.profile])
        try:
            self.process = subprocess.Popen(
                [str(self.executable), "--pipe", pipe_name, "--stop-event", event_name,
                 "--parent-pid", str(os.getpid()), "--name", self.name, "--mode", "mirror",
                 "--width", width, "--height", height, "--fps", fps],
                cwd=self.executable.parent, creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except BaseException:
            pipe.Close()
            self.stop_event.Close()
            raise
        self.thread = threading.Thread(target=self._read, args=(pipe,), daemon=True)
        self.thread.start()

    def stop(self):
        if self.process:
            win32event.SetEvent(self.stop_event)
            try:
                self.process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            self.thread.join(timeout=2)
            self.stop_event.Close()

    @staticmethod
    def _read_exact(pipe, size):
        data = bytearray()
        while len(data) < size:
            _, chunk = win32file.ReadFile(pipe, min(size - len(data), 1024 * 1024))
            if not chunk:
                raise EOFError("AirPlay receiver disconnected")
            data.extend(chunk)
        return data

    def _read(self, pipe):
        next_encode = {}
        recent_frames = {}
        period = 1 / self.max_fps
        diagnostics = ""
        try:
            try:
                win32pipe.ConnectNamedPipe(pipe, None)
            except pywintypes.error as exc:
                if exc.winerror != 535:  # ERROR_PIPE_CONNECTED
                    raise
            if win32pipe.GetNamedPipeClientProcessId(pipe) != self.process.pid:
                raise RuntimeError("Unexpected AirPlay pipe client")
            while True:
                header = self._read_exact(pipe, HEADER_SIZE)
                magic, version, kind, length, width, height, *planes = HEADER.unpack_from(header)
                if magic != MAGIC or version != 7 or length > MAX_PAYLOAD:
                    raise RuntimeError("Unsupported AirPlay IPC message")
                payload = self._read_exact(pipe, length)
                received_ns = time.perf_counter_ns() if kind == 4 else 0
                source = header[104:168].split(b"\0", 1)[0].decode("utf-8", "replace")
                name = header[168:296].split(b"\0", 1)[0].decode("utf-8", "replace")
                if kind == 1:
                    self.ready = True
                    LOG.info("AirPlay receiver ready as %s", self.name)
                elif kind == 6:
                    diagnostics = payload.decode("utf-8", "replace")
                    LOG.debug("AirPlay: %s", diagnostics)
                elif kind == 2 and source:
                    with self.lock:
                        self.devices[source] = name or "iPhone"
                elif kind == 3:
                    with self.lock:
                        self.devices.pop(source, None)
                        self.frames.pop(source, None)
                    next_encode.pop(source, None)
                    recent_frames.pop(source, None)
                elif kind == 4 and source in self.devices:
                    now = time.monotonic()
                    deadline = next_encode.get(source, now)
                    if now + 0.002 < deadline:
                        continue
                    next_encode[source] = max(now - period / 2, deadline) + period
                    try:
                        jpeg = decode_frame(payload, width, height, planes[:3], planes[3:])
                    except ValueError:
                        LOG.warning("AirPlay sent an invalid video frame")
                        continue
                    self.sequence += 1
                    times = recent_frames.setdefault(source, deque())
                    times.append(now)
                    while times[0] < now - 1:
                        times.popleft()
                    fps = (len(times) - 1) / (times[-1] - times[0]) if len(times) > 1 else 0
                    with self.lock:
                        self.frames[source] = Frame(
                            self.sequence, width, height, time.time(), jpeg, fps,
                            received_ns, time.perf_counter_ns(),
                        )
                    if self.on_frame is not None:
                        self.on_frame()
        except (EOFError, pywintypes.error, RuntimeError) as exc:
            if win32event.WaitForSingleObject(self.stop_event, 0) != win32event.WAIT_OBJECT_0:
                self.error = f"{exc}. {diagnostics}".strip()
                LOG.error("AirPlay receiver stopped: %s", self.error)
        finally:
            self.ready = False
            with self.lock:
                self.devices.clear()
                self.frames.clear()
            pipe.Close()

    def sources(self):
        with self.lock:
            return [(source, self.devices[source], frame) for source, frame in self.frames.items()]

    def frame(self, source):
        with self.lock:
            return self.frames.get(source)
