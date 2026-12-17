import asyncio
import hashlib
import math
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "Windows_iPhone_touch"))
from ios_screen import hid
from ios_screen.calibration import Calibration

if sys.platform == "win32":
    from ios_screen.hogp import HogpService, _buf
    from winrt.windows.devices.bluetooth.genericattributeprofile import (
        GattCommunicationStatus,
    )
else:
    # Permit protocol tests with an injected receiver and HID transport.
    class HogpService:
        def __init__(self):
            self._reports = {}

        async def start(self):
            raise RuntimeError("Bluetooth HID requires Windows")

        async def stop(self):
            pass



KEYS = {
    "Enter": 0x28, "Escape": 0x29, "Backspace": 0x2A, "Tab": 0x2B,
    "Space": 0x2C, "ArrowRight": 0x4F, "ArrowLeft": 0x50,
    "ArrowDown": 0x51, "ArrowUp": 0x52, "Delete": 0x4C,
    "Insert": 0x49, "End": 0x4D, "PageUp": 0x4B, "PageDown": 0x4E,
    **{f"F{i}": 0x39 + i for i in range(1, 13)},
}
MODIFIERS = {"Control": 1, "Shift": 2, "Alt": 4, "Meta": 8}
# iOS uses Consumer Menu for Home on this Bluetooth HID channel.
CONSUMER_MENU = 0x0040
PUNCTUATION = dict(zip("-=[]\\;'`,./", (0x2D, 0x2E, 0x2F, 0x30, 0x31, 0x33, 0x34, 0x35, 0x36, 0x37, 0x38)))
SHIFTED = dict(zip("_+{}|:\"~<>?!@#$%^&*()", "-=[]\\;'`,./1234567890"))


def text_key(char):
    modifier = 0
    if char in SHIFTED:
        char, modifier = SHIFTED[char], 2
    if "A" <= char <= "Z":
        return 2, ord(char) - ord("A") + 4
    if "a" <= char <= "z":
        return modifier, ord(char) - ord("a") + 4
    if "0" <= char <= "9":
        return modifier, 0x27 if char == "0" else ord(char) - ord("1") + 0x1E
    if char in PUNCTUATION:
        return modifier, PUNCTUATION[char]
    if char in " \n\t":
        return modifier, {" ": 0x2C, "\n": 0x28, "\t": 0x2B}[char]
    raise ValueError("Text input supports US keyboard characters only")


class ControlError(RuntimeError):
    pass


def key_report(key, modifiers):
    if key in KEYS:
        mask, usage = 0, KEYS[key]
    elif key and len(key) == 1:
        mask, usage = text_key(key)
    else:
        raise ValueError("Unsupported key")
    for modifier in modifiers:
        mask |= MODIFIERS[modifier]
    return mask, usage


class PhoneHid(HogpService):
    def __init__(self):
        super().__init__()
        self.calibration = Calibration.from_file(
            PROJECT / "Windows_iPhone_touch" / "ios_screen" / "data" / "calibration-iphone15pro.json"
        )

    @staticmethod
    def _peer(client):
        return hashlib.sha256(client.session.device_id.id.encode()).hexdigest()[:24]

    def peers(self):
        channels = {}
        for report_id, char in self._reports.items():
            for client in char.subscribed_clients:
                channels.setdefault(self._peer(client), set()).add(report_id)
        required = {hid.RID_ABSOLUTE, hid.RID_RELATIVE, hid.RID_KEYBOARD}
        return sorted(peer for peer, reports in channels.items() if required <= reports)

    async def send_to(self, peer, report_id, payload):
        char = self._reports[report_id]
        for client in char.subscribed_clients:
            if self._peer(client) == peer:
                result = await char.notify_value_for_subscribed_client_async(_buf(payload), client)
                if result.status == GattCommunicationStatus.SUCCESS:
                    return
                break
        raise ControlError("The bound Bluetooth input channel is unavailable")

    async def move(self, peer, x, y):
        report = hid.encode_absolute_pointer(0, round(x * hid.ABSOLUTE_MAX), round(y * hid.ABSOLUTE_MAX))
        await self.send_to(peer, hid.RID_ABSOLUTE, report)

    async def mouse(self, peer, buttons=0, dx=0, dy=0, wheel=0):
        await self.send_to(peer, hid.RID_RELATIVE, hid.encode_relative_mouse(buttons, dx, dy, wheel))

    async def press(self, peer, modifier, usage):
        try:
            await self.send_to(peer, hid.RID_KEYBOARD, hid.encode_keyboard(modifier, usage))
            await asyncio.sleep(0.025)
        finally:
            await self.send_to(peer, hid.RID_KEYBOARD, bytes(8))

    async def home(self, peer):
        try:
            await self.send_to(peer, hid.RID_CONSUMER, hid.encode_consumer(CONSUMER_MENU))
            await asyncio.sleep(0.06)
        finally:
            await self.send_to(peer, hid.RID_CONSUMER, hid.encode_consumer(0))

    async def app_switcher(self, peer):
        await self.home(peer)
        await asyncio.sleep(0.09)
        await self.home(peer)

    async def gesture(self, peer, action, check):
        await self.move(peer, action.x, action.y)
        await asyncio.sleep(0.045)
        check()
        if action.action == "move":
            return
        if action.action == "scroll":
            await self.mouse(peer, wheel=action.notches)
            return
        try:
            await self.mouse(peer, buttons=1)
            if action.action == "swipe":
                await self._drag(peer, action, check)
            else:
                remaining = action.duration_ms / 1000
                while remaining > 0:
                    delay = min(remaining, 0.09)
                    await asyncio.sleep(delay)
                    remaining -= delay
                    check()
                    if remaining > 0:
                        await self.mouse(peer, buttons=1)
        finally:
            await self.mouse(peer)

    async def _drag(self, peer, action, check):
        cal = self.calibration
        # Reuse the relative-motion calibration from the desktop controller.
        if action.width > action.height:
            cal = Calibration(cal.distances, cal.screen_height, cal.screen_width, cal.report_interval)
        start_x, start_y = action.x * (cal.screen_width - 1), action.y * (cal.screen_height - 1)
        target_x = action.to_x * (cal.screen_width - 1)
        target_y = action.to_y * (cal.screen_height - 1)
        x, y, last_dx, last_dy = start_x, start_y, 0, 0
        ticks = max(1, math.ceil(action.duration_ms / 30))
        for tick in range(1, ticks + 41):
            await asyncio.sleep(0.03)
            check()
            progress = min(1, tick / ticks)
            step = cal.next_step(
                x, y, start_x + (target_x - start_x) * progress,
                start_y + (target_y - start_y) * progress, last_dx, last_dy,
            )
            if step.dx or step.dy:
                await self.mouse(peer, 1, step.dx, step.dy)
                x, y, last_dx, last_dy = step.x, step.y, step.dx, step.dy
            elif progress == 1:
                break
