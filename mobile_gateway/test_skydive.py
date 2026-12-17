import asyncio
import io
import json
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import ValidationError

from .airplay import Frame
from .server import create_app
from .skydive.decision import Decision
from .skydive.memory import TaskMemory
from .skydive.model import ModelConfig, UnifiedDualModeLLM
from .test_gateway import Bluetooth, Receiver


def picture(seq=1, color="white", width=406, height=720):
    out = io.BytesIO()
    Image.new("RGB", (width, height), color).save(out, "JPEG")
    return Frame(seq, width, height, time.time(), out.getvalue())


def line(action, **kwargs):
    return json.dumps(dict(action=action, intent="test", observation="screen", **kwargs)) + "\n"


def wait(client):
    for _ in range(250):
        state = client.get("/api/v1/agent/state").json()
        if state["status"] != "running":
            return state
        time.sleep(0.012)
    raise AssertionError("agent did not finish")


class Script:
    def __init__(self, *turns):
        self.turns = iter(turns)
        self.calls = []
        self.closed = False

    async def stream_fast_action(self, messages):
        self.calls.append(("fast", messages))
        for chunk in next(self.turns):
            yield chunk

    async def reflect_low_thinking(self, messages):
        self.calls.append(("reflect", messages))
        return next(self.turns)

    async def aclose(self):
        self.closed = True


class Workflow(unittest.TestCase):
    def setUp(self):
        self.receiver, self.hid = Receiver(), Bluetooth()
        self.receiver.frames["phone-a"] = picture()
        self.cfg = ModelConfig(token="private-credential")
        self.model = Script()
        self.path = Path(self.enterContext(TemporaryDirectory())) / "model.json"
        self.app = create_app(self.receiver, self.hid, config=self.cfg, model_path=self.path,
                              model_factory=lambda *_: self.model)
        self.client = self.enterContext(TestClient(self.app, base_url="http://127.0.0.1",
                                                    client=("127.0.0.1", 4000)))
        self.bound = self.client.post("/api/v1/binding", json={
            "airplay_id": "phone-a", "bluetooth_id": "hid-b",
        }).json()["id"]
        self.task = {"binding_id": self.bound, "goal": "search"}
        self.hid.gesture.side_effect = self.advance
        self.hid.press.side_effect = self.advance

    def advance(self, *_):
        old = self.receiver.frames["phone-a"]
        self.receiver.frames["phone-a"] = picture(old.sequence + 1)

    def start(self, **update):
        return self.client.post("/api/v1/agent/tasks", json={**self.task, **update})

    def test_streaming_dispatch_precedes_second_line_and_finish_requires_fresh_verification(self):
        marks = []
        model = self.model

        async def chunks(messages):
            marks.append("stream")
            tap = line("tap", x=250, y=900)
            yield tap[:13]
            yield tap[13:]
            await asyncio.sleep(0.06)
            marks.append("second line")
            yield line("text", text="ab") + line("key", key="Enter")
            yield line("tap", x=500, y=100)  # must be dropped after Enter

        async def gesture(*args):
            marks.append("tap")
            self.advance()

        self.hid.gesture.side_effect = gesture
        model.stream_fast_action = chunks
        model.turns = iter([line("done")])
        self.assertEqual(self.start(max_steps=3).status_code, 202)
        state = wait(self.client)
        self.assertEqual(state["status"], "done", state)
        self.assertEqual(marks, ["stream", "tap", "second line"])
        self.assertEqual(self.hid.press.await_count, 3)
        self.hid.gesture.assert_awaited_once()
        peer, touch, _ = self.hid.gesture.await_args.args
        self.assertEqual((peer, touch.x, touch.y, touch.width, touch.height), ("hid-b", .25, .9, 406, 720))
        self.assertEqual(state["step"], 3)
        self.assertEqual(model.calls[0][0], "reflect")
        self.assertIn("#5", model.calls[0][1][-1]["content"][0]["text"])
        self.assertTrue(model.closed)
        self.assertNotIn('"ab"', json.dumps(state))
        self.assertNotIn("private-credential", json.dumps(state))

    def test_navigation_discards_old_coordinates(self):
        def navigate(*args):
            self.receiver.frames["phone-a"] = picture(2, "black")
        self.hid.gesture.side_effect = navigate
        self.model = Script([line("tap", x=5, y=8) + line("tap", x=25, y=50)], [line("done")], line("done"))
        self.start()
        state = wait(self.client)
        self.assertEqual(state["status"], "done", state)
        self.hid.gesture.assert_awaited_once()
        self.assertEqual([mode for mode, _ in self.model.calls], ["fast", "fast", "reflect"])
        self.assertTrue(any(e["kind"] == "retry" for e in state["events"]))

    def test_stale_on_rotation(self):
        async def rotate(messages):
            if self.receiver.frames["phone-a"].sequence == 1:
                self.receiver.frames["phone-a"] = picture(2, width=720, height=406)
                yield line("tap", x=30, y=30)
            else:
                self.assertIn("#2", messages[-1]["content"][0]["text"])
                yield line("ask_user")

        self.model.stream_fast_action = rotate
        self.start()
        self.assertEqual(wait(self.client)["status"], "blocked")
        self.hid.gesture.assert_not_called()

    def test_model_cannot_select_peer_or_run_shell(self):
        bad = line("tap", x=15, y=20, binding_id="other")
        self.model = Script([bad], line("bash", command="id"), line("ask_user"))
        self.start()
        self.assertEqual(wait(self.client)["status"], "blocked")
        self.hid.gesture.assert_not_called()
        self.hid.press.assert_not_called()

    def test_stop_and_exclusive_control(self):
        async def slow(_):
            await asyncio.sleep(10)
            yield line("tap", x=30, y=30)

        self.model.stream_fast_action = slow
        self.assertEqual(self.start(binding_id="old").status_code, 409)
        self.assertEqual(self.start().status_code, 202)
        self.assertEqual(self.start().status_code, 409)
        self.assertEqual(self.client.post("/api/v1/control", json={
            "binding_id": self.bound, "action": "key", "key": "Home",
        }).status_code, 409)
        self.assertEqual(self.client.post("/api/v1/agent/stop").json()["status"], "stopped")
        self.assertTrue(self.model.closed)
        self.hid.gesture.assert_not_called()
        self.hid.home.assert_not_called()

    def test_stop_drops_pending_actions_and_releases_gesture(self):
        released = []
        async def hold(*_):
            try:
                await asyncio.sleep(30)
            finally:
                released.append(True)

        self.hid.gesture.side_effect = hold
        self.model = Script([line("long_press", x=800, y=500) + line("key", key="Home")])
        self.start()
        for _ in range(100):
            if self.hid.gesture.await_count:
                break
            time.sleep(.01)
        self.assertEqual(self.client.post("/api/v1/agent/stop").json()["status"], "stopped")
        self.assertEqual(released, [True])
        self.hid.home.assert_not_called()

    def test_repeated_action_on_unchanged_screen_stops(self):
        tap = line("tap", x=30, y=40)
        self.model = Script([tap], [tap], tap)
        self.start()
        self.assertEqual(wait(self.client)["status"], "blocked")
        self.hid.gesture.assert_awaited_once()

    def test_no_work_without_model(self):
        self.cfg.token = ModelConfig().token
        self.assertEqual(self.start().status_code, 409)
        self.assertEqual(self.client.get("/api/v1/agent/state").json()["status"], "idle")

    def test_disconnect_during_stream(self):
        async def drop(_):
            self.hid.online = False
            yield line("key", key="Home")

        self.model.stream_fast_action = drop
        self.start()
        self.assertEqual(wait(self.client)["status"], "error")
        self.hid.home.assert_not_called()

    def test_open_access_and_local_profile_only(self):
        endpoint = "/api/v1/agent/model"
        self.assertEqual(self.client.get("/api/v1/image.jpg").status_code, 200)
        self.assertNotIn("private-credential", self.client.get(endpoint).text)
        self.assertFalse(self.client.put(endpoint, json={"token": ""}).json()["ready"])
        self.assertTrue(self.client.put(endpoint, json={"token": "private-credential"}).json()["ready"])
        self.assertEqual(self.client.put(endpoint, json={}, headers={"Origin": "https://wrong"}).status_code, 403)
        self.assertEqual(self.client.put(endpoint, json={}, headers={"Host": "external"}).status_code, 403)
        new = {"base_url": "http://127.0.0.1:8000/v1", "model": "my-model", "dialect": "openai"}
        self.assertFalse(self.client.put(endpoint, json=new).json()["has_token"])
        self.assertNotIn("private-credential", self.path.read_text())
        with_key = self.client.put(endpoint, json={**new, "token": "secret-token"})
        self.assertNotIn("secret-token", with_key.text)
        self.assertTrue(self.client.put(endpoint, json=new).json()["has_token"])
        self.assertEqual(ModelConfig.model_validate_json(self.path.read_bytes()).token.get_secret_value(), "secret-token")
        self.assertFalse(self.client.put(endpoint, json={**new, "token": ""}).json()["has_token"])


class Protocol(unittest.IsolatedAsyncioTestCase):
    async def test_deepseek_wire_format(self):
        requests = []

        def handle(request):
            self.assertEqual(request.url.path, "/v1/chat/completions")
            self.assertEqual(request.headers["authorization"], "Bearer secret")
            data = json.loads(request.content)
            requests.append(data)
            if data["stream"]:
                delta = json.dumps({"choices": [{"delta": {"content": line("tap", x=0, y=1000),
                                                             "reasoning_content": "private"}}]})
                return httpx.Response(200, text=f"data: {delta}\n\ndata: [DONE]\n\n")
            return httpx.Response(200, json={"choices": [{"message": {"content": line("done")}}]})

        llm = UnifiedDualModeLLM(ModelConfig(token="secret"), "test", httpx.MockTransport(handle))
        messages = TaskMemory("system", "goal").messages("step", picture())
        chunks = [c async for c in llm.stream_fast_action(messages)]
        self.assertEqual(chunks, [line("tap", x=0, y=1000)])
        self.assertEqual(await llm.reflect_low_thinking(messages), line("done").strip())
        self.assertEqual([r["thinking"]["type"] for r in requests], ["disabled", "enabled"])
        self.assertTrue(requests[0]["messages"][-1]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        await llm.aclose()

    def test_memory_keeps_goal_and_only_latest_image(self):
        memory = TaskMemory("system", "actual goal")
        for i in range(30):
            memory.append_pair("读屏" * 50, "动作" * 50 + str(i))
        messages = memory.messages("next", picture())
        self.assertTrue(memory.summary)
        self.assertEqual(messages[1]["content"], "actual goal")
        self.assertTrue(messages[-2]["content"].endswith("29"))
        self.assertEqual(json.dumps(messages).count("data:image/jpeg"), 1)

    def test_reject_invalid(self):
        for item in (line("tap", x=1001, y=400), line("swipe", x=4, y=9), line("key", key="unknown"),
                     line("text", text="中文"), line("scroll", x=20, y=20, notches=0), line("exec")):
            with self.assertRaises(ValidationError):
                Decision.model_validate_json(item)
