import asyncio
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, call

from fastapi.testclient import TestClient
from PIL import Image

from .airplay import Frame, decode_frame
from .control import PhoneHid, hid
from .perception import Perception, QwenVision
from .server import create_app
from .tree import add_tap_targets, compact_tree, page_labels, same_page


class Receiver:
    name = "Test receiver"
    ready = True
    error = None

    def __init__(self):
        self.frames = {"phone-a": Frame(7, 406, 720, 0, b"fixture-jpeg")}

    def start(self):
        pass

    def stop(self):
        pass

    def sources(self):
        return [(key, key, frame) for key, frame in self.frames.items()]

    def frame(self, key):
        return self.frames.get(key)


class Bluetooth:
    advertising = True

    def __init__(self):
        self.gesture = AsyncMock()
        self.home = AsyncMock()
        self.app_switcher = AsyncMock()
        self.press = AsyncMock()
        self.online = True

    async def start(self):
        pass

    async def stop(self):
        pass

    def peers(self):
        return ["hid-a", "hid-b"] if self.online else []


class GatewayTests(unittest.TestCase):
    def test_tree_requests_a_fresh_parse_after_control_even_for_identical_image(self):
        from .perception import node

        receiver, bluetooth = Receiver(), Bluetooth()
        data = io.BytesIO()
        Image.new("RGB", (406, 720), "white").save(data, format="JPEG")
        jpeg = data.getvalue()
        receiver.frames["phone-a"] = Frame(7, 406, 720, 0, jpeg)

        async def change_frame(*_args):
            receiver.frames["phone-a"] = Frame(8, 406, 720, 0, jpeg)

        async def parse(frame):
            text = "电池" if frame.sequence == 8 else "设置"
            return text, "", [node("text", text, [.08, .2, .25, .24], False, "test")]

        remote = AsyncMock()
        remote.name, remote.language = "fixture", None
        remote.parse.side_effect = parse
        bluetooth.gesture.side_effect = change_frame
        auth = {"Authorization": "Bearer fixture-secret"}
        with TestClient(create_app(receiver, bluetooth, "fixture-secret", parser=remote)) as client:
            bound = client.post("/api/v1/binding", headers=auth,
                                json={"airplay_id": "phone-a", "bluetooth_id": "hid-a"}).json()
            remote.parse.assert_not_awaited()
            old = client.get("/api/v1/tree?compact=true", headers=auth)
            self.assertEqual(old.status_code, 200)
            self.assertEqual(client.get("/api/v1/tree?after=7", headers=auth).status_code, 202)
            remote.parse.assert_awaited_once()
            click = client.post("/api/v1/control", headers=auth, json={
                "binding_id": bound["id"], "action": "tap", "x": .5, "y": .5,
                "width": 406, "height": 720,
            })
            self.assertEqual(click.json()["sent_after_frame"], 7)
            remote.parse.assert_awaited_once()
            tree = client.get("/api/v1/tree?compact=true&after=7&wait_ms=1500", headers=auth)
            self.assertEqual(tree.status_code, 200)
            self.assertEqual(tree.json()["tree"]["children"][0]["text"], "电池")
            self.assertNotEqual(old.json()["page_id"], tree.json()["page_id"])

    def test_app_switcher_and_saved_shortcuts_dispatch_to_the_bound_peer(self):
        bluetooth = Bluetooth()
        auth = {"Authorization": "Bearer fixture-secret"}
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "shortcuts.json"
            with TestClient(create_app(Receiver(), bluetooth, "fixture-secret", path)) as client:
                bind = client.post("/api/v1/binding", headers=auth,
                                   json={"airplay_id": "phone-a", "bluetooth_id": "hid-b"}).json()
                control = {"binding_id": bind["id"], "action": "key", "key": "AppSwitcher"}
                self.assertEqual(client.post("/api/v1/control", headers=auth, json=control).status_code, 200)
                bluetooth.app_switcher.assert_awaited_once_with("hid-b")
                mapping = {"name": "Copy", "key": "c", "modifiers": ["Meta"], "trigger": "F2"}
                created = client.post("/api/v1/shortcuts", headers=auth, json=mapping)
                self.assertEqual(created.status_code, 201)
                shortcut_id = created.json()["id"]
                self.assertEqual(client.post("/api/v1/shortcuts", headers=auth, json=mapping).status_code, 409)
                action = {"binding_id": bind["id"], "action": "shortcut", "shortcut_id": shortcut_id}
                self.assertEqual(client.post("/api/v1/control", headers=auth, json=action).status_code, 200)
                bluetooth.press.assert_awaited_once_with("hid-b", 8, 6)
            with TestClient(create_app(Receiver(), bluetooth, "fixture-secret", path)) as client:
                self.assertIn(shortcut_id, {item["id"] for item in client.get("/api/v1/shortcuts", headers=auth).json()})
                route = f"/api/v1/shortcuts/{shortcut_id}"
                self.assertEqual(client.put(route, headers=auth, json={**mapping, "name": "Copy selection"}).status_code, 200)
                self.assertEqual(client.delete(route, headers=auth).status_code, 204)
                self.assertNotIn(shortcut_id, {item["id"] for item in client.get("/api/v1/shortcuts", headers=auth).json()})

    def test_home_routes_to_bound_peer_without_pointer_coordinates(self):
        bluetooth = Bluetooth()
        auth = {"Authorization": "Bearer fixture-secret"}
        with TestClient(create_app(Receiver(), bluetooth, "fixture-secret")) as client:
            bound = client.post("/api/v1/binding", headers=auth,
                                json={"airplay_id": "phone-a", "bluetooth_id": "hid-b"}).json()
            result = client.post("/api/v1/control", headers=auth,
                                 json={"binding_id": bound["id"], "action": "key", "key": "Home"})
            self.assertEqual(result.status_code, 200)
            bluetooth.home.assert_awaited_once_with("hid-b")
            bluetooth.gesture.assert_not_awaited()

    def test_click_only_reaches_bound_peer_while_both_channels_are_live(self):
        receiver, bluetooth = Receiver(), Bluetooth()
        auth = {"Authorization": "Bearer fixture-secret"}
        with TestClient(create_app(receiver, bluetooth, "fixture-secret")) as client:
            self.assertEqual(client.get("/api/v1/image.jpg").status_code, 401)
            image = client.get("/api/v1/image.jpg", headers=auth)
            self.assertEqual((image.content, image.headers["x-frame-id"]), (b"fixture-jpeg", "7"))
            bind = client.post("/api/v1/binding", headers=auth,
                               json={"airplay_id": "phone-a", "bluetooth_id": "hid-b"})
            self.assertEqual(bind.status_code, 200)
            action = {"binding_id": bind.json()["id"], "action": "tap",
                      "x": 0.5, "y": 0.5, "width": 406, "height": 720}
            self.assertEqual(client.post("/api/v1/control", headers=auth, json=action).status_code, 200)
            self.assertEqual(bluetooth.gesture.await_args.args[0], "hid-b")
            outdated = {**action, "height": 406}
            self.assertEqual(client.post("/api/v1/control", headers=auth, json=outdated).status_code, 409)
            bluetooth.online = False
            self.assertEqual(client.post("/api/v1/control", headers=auth, json=action).status_code, 409)
            bluetooth.online = True
            receiver.frames.clear()
            self.assertEqual(client.post("/api/v1/control", headers=auth, json=action).status_code, 409)
            bluetooth.gesture.assert_awaited_once()

    def test_browser_requires_same_origin_for_session_and_control(self):
        with TestClient(create_app(Receiver(), Bluetooth(), "fixture-secret")) as client:
            payload = {"token": "fixture-secret"}
            cross_site = {"Origin": "http://another-host"}
            same_site = {"Origin": "http://testserver"}
            self.assertEqual(client.post("/api/v1/session", headers=cross_site, json=payload).status_code, 403)
            self.assertEqual(client.post("/api/v1/session", headers=same_site, json=payload).status_code, 204)
            self.assertEqual(client.get("/api/v1/device").status_code, 200)
            self.assertEqual(client.delete("/api/v1/binding", headers=cross_site).status_code, 403)

    def test_airplay_planes_with_padding(self):
        payload = bytes([120, 120, 250, 250, 120, 120, 250, 250, 128, 0, 128, 0])
        jpeg = decode_frame(payload, 2, 2, [4, 2, 2], [8, 2, 2])
        with Image.open(io.BytesIO(jpeg)) as image:
            self.assertEqual(image.size, (2, 2))
            self.assertEqual(image.getpixel((1, 1)), (120, 120, 120))


class HomeHidTests(unittest.IsolatedAsyncioTestCase):
    async def test_home_sends_consumer_menu_then_releases_it(self):
        phone = PhoneHid()
        phone.send_to = AsyncMock()
        await phone.home("hid-b")
        self.assertEqual(phone.send_to.await_args_list, [
            call("hid-b", hid.RID_CONSUMER, b"\x40\x00"),
            call("hid-b", hid.RID_CONSUMER, b"\x00\x00"),
        ])

    async def test_app_switcher_sends_two_press_release_pairs(self):
        phone = PhoneHid()
        phone.send_to = AsyncMock()
        await phone.app_switcher("hid-b")
        self.assertEqual(phone.send_to.await_args_list, [
            call("hid-b", hid.RID_CONSUMER, payload)
            for payload in (b"\x40\x00", b"\x00\x00", b"\x40\x00", b"\x00\x00")
        ])


class PerceptionTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_frame_requests_share_one_parse_and_newer_request_gets_new_frame(self):
        current = Frame(7, 406, 720, 0, b"fixture-jpeg")
        started = asyncio.Event()
        release = asyncio.Event()
        parser = AsyncMock()
        parser.name, parser.language = "fixture", None

        async def parse(frame):
            if frame.sequence == 7:
                started.set()
                await release.wait()
            return "", "", []

        parser.parse.side_effect = parse
        perception = Perception(lambda: ("test-binding", current), parser)
        first = asyncio.create_task(perception.read())
        await started.wait()
        same_frame = asyncio.create_task(perception.read())
        await asyncio.sleep(0)
        current = Frame(8, 406, 720, 0, b"fixture-jpeg")
        newer = asyncio.create_task(perception.read())
        await asyncio.sleep(0)
        current = Frame(9, 406, 720, 0, b"fixture-jpeg")
        release.set()
        results = await asyncio.gather(first, same_frame, newer)
        self.assertEqual([result["frame"]["id"] for result, _ in results], [7, 7, 9])
        self.assertEqual(results[0][0]["latest_frame_id"], 9)
        self.assertEqual([args.args[0].sequence for args in parser.parse.await_args_list], [7, 9])

    async def test_vision_parser_requests_configured_model_with_image(self):
        parser = QwenVision("http://127.0.0.1/v1", "qwen35-9b")
        parser.opener = Mock()
        content = json.dumps({"screen": "相机", "screen_state": "后置", "nodes": []})
        parser.opener.open.return_value = io.BytesIO(json.dumps({
            "choices": [{"message": {"content": content}}],
        }).encode())
        frame = Frame(7, 406, 720, 0, b"fixture-jpeg")
        self.assertEqual(await parser.parse(frame), ("相机", "后置", []))
        request = parser.opener.open.call_args.args[0]
        payload = json.loads(request.data)
        self.assertEqual(payload["model"], "qwen35-9b")
        self.assertTrue(payload["messages"][0]["content"][0]["image_url"]["url"].startswith("data:image/jpeg;base64,"))

    async def test_vision_failure_returns_service_unavailable(self):
        frame = Frame(7, 406, 720, 0, b"fixture-jpeg")
        parser = AsyncMock()
        parser.name = "qwen35-9b"
        parser.parse.side_effect = OSError("Vision API unavailable")
        perception = Perception(lambda: ("test-binding", frame), parser)
        result, status = await perception.read()
        self.assertEqual(status, 503)
        self.assertEqual(result["backend"], "qwen35-9b")
        self.assertEqual(result["detail"], "Vision API unavailable")


class TreeTests(unittest.TestCase):
    def test_app_grid_maps_label_to_detected_or_grid_icon(self):
        from .perception import node
        nodes = []
        for row, y in enumerate((.42, .55)):
            for column, x in enumerate((.38, .61, .85)):
                label = node("text", f"App {row}{column}", [x - .03, y - .01, x + .03, y + .01], False, "test")
                label["id"] = f"label-{row}-{column}"
                nodes.append(label)
                if (row, column) == (0, 2):
                    continue
                icon = node("control", "App icon", [x - .08, y - .108, x + .08, y - .018], True, "test")
                icon["id"] = f"icon-{row}-{column}"
                nodes.append(icon)
        add_tap_targets(nodes, 608, 1080)
        labels = {item["id"]: item for item in nodes if item["role"] == "text"}
        self.assertEqual(labels["label-0-1"]["tap_target"]["id"], "icon-0-1")
        self.assertEqual(labels["label-0-2"]["tap_target"]["kind"], "grid_icon")
        self.assertAlmostEqual(labels["label-0-2"]["tap_target"]["center"][1], .357, places=4)

    def test_compact_lookup_keeps_neighbor_and_omits_repeat_page(self):
        from .perception import node
        label = node("text", "最 大 容 量", [.10, .39, .40, .41], False, "test")
        value = node("text", "87%", [.74, .39, .85, .41], False, "test")
        clock = node("text", "12:30", [.06, .01, .15, .05], False, "test")
        for index, item in enumerate((label, value, clock)):
            item["id"] = str(index)
        nodes = [label, value, clock]
        page = {"page_id": "test-page", "tree": {"children": nodes}}
        result = compact_tree(page, "最大容量", 4, None)
        self.assertEqual(result["tree"]["children"][0]["nearby_text"], ["87%"])
        self.assertNotIn("bbox", result["tree"]["children"][0])
        self.assertTrue(compact_tree(page, None, 4, "test-page")["unchanged"])
        earlier = page_labels(nodes)
        clock["text"] = "12:31"
        self.assertTrue(same_page(earlier, page_labels(nodes)))
