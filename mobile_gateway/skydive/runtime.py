"""MiniSkydive's fast action / reflection loop adapted to one bound AirPlay + HID pair."""
import asyncio
import logging
import time
from contextlib import aclosing
from io import BytesIO
from uuid import uuid4

import numpy as np
from fastapi import HTTPException
from PIL import Image
from pydantic import ValidationError

from .decision import SYSTEM_PROMPT, Decision
from .memory import TaskMemory
from .model import ModelError, UnifiedDualModeLLM
from .stream import decisions


def visual_diff_ratio(previous, current, typing=False):
    """Changed tiles, excluding the iOS status bar clock but keeping the bottom keyboard."""
    if previous.jpeg == current.jpeg:
        return 0.0

    def sample(frame):
        with Image.open(BytesIO(frame.jpeg)) as im:
            size = (36, 64) if frame.height > frame.width else (64, 36)
            return np.asarray(im.convert("L").resize(size, Image.Resampling.BILINEAR), dtype=np.int16)

    diff = np.abs(sample(previous) - sample(current))
    region = diff[1:len(diff) // 2] if typing else diff[1:]
    return float(np.mean(region >= 15))


def detect_cycle(sigs):
    for k in (1, 2, 3):
        if len(sigs) >= 2 * k and sigs[-k:] == sigs[-2 * k:-k]:
            return k
    return 0


class PhoneAgent:
    def __init__(self, get_frame, dispatch, factory=UnifiedDualModeLLM):
        self.get_frame = get_frame
        self.dispatch = dispatch
        self.factory = factory
        self.worker = None
        self.changed = asyncio.Event()
        self.state = {"id": None, "status": "idle", "events": [], "step": 0}

    @property
    def active(self):
        return self.worker is not None and not self.worker.done()

    def emit(self, kind, message, **fields):
        self.state["events"].append(dict(kind=kind, message=message, step=self.state["step"],
                                         time=time.time(), **fields))
        self.changed.set()
        self.changed = asyncio.Event()

    def finish(self, status, message):
        self.state["status"] = status
        self.emit(status, message)

    def start(self, request, cfg):
        if self.active:
            raise HTTPException(409, "已有任务正在执行，请先停止")
        if not cfg.ready:
            raise HTTPException(409, "请先在网关本机配置视觉模型")
        self.get_frame(request.binding_id)
        self.state = {"id": uuid4().hex, "status": "running", "goal": request.goal.strip(),
                      "step": 0, "round": 0, "max_steps": request.max_steps, "model": cfg.model, "events": []}
        self.emit("start", self.state["goal"])
        self.worker = asyncio.create_task(self._run(request, cfg))
        return self.state

    async def stop(self):
        worker = self.worker
        if not self.active:
            return
        if not worker.cancelling():
            worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        if self.worker is worker and self.state["status"] == "running":
            self.finish("stopped", "任务已停止")

    async def _run(self, request, cfg):
        try:
            model = self.factory(cfg, self.state["id"])
            try:
                await self._loop(request, model)
            finally:
                await model.aclose()
        except HTTPException as exc:
            self.finish("error", str(exc.detail))
        except ModelError as exc:
            self.finish("error", str(exc))
        except Exception as exc:
            logging.getLogger(__name__).error("AI task failed (%s)", type(exc).__name__)
            self.finish("error", "任务异常中止，请检查模型、投屏与蓝牙连接")

    async def _after_action(self, binding_id, sequence):
        # The receiver keeps collecting frames during generation and HID dispatch.
        # Wait only at a burst boundary, then prefer a settled frame to a transition.
        start = time.monotonic()
        while (last := self.get_frame(binding_id)).sequence <= sequence:
            if time.monotonic() - start > 3:
                raise ModelError("操作后未收到新画面，已停止以免重复操作")
            await asyncio.sleep(0.02)
        while time.monotonic() - start < 0.55:
            await asyncio.sleep(0.08)
            now = self.get_frame(binding_id)
            if (last.width, last.height) == (now.width, now.height):
                if await asyncio.to_thread(visual_diff_ratio, last, now) < 0.015:
                    return
            last = now

    async def _loop(self, request, model):
        memory = TaskMemory(SYSTEM_PROMPT, request.goal.strip())
        signatures = []
        reflect = False
        feedback = "任务开始"
        retries = 0
        burst_steps = 0
        while self.state["status"] == "running":
            left = request.max_steps - self.state["step"]
            reflect = reflect or not left or burst_steps >= 12
            if reflect:
                burst_steps = 0
            mode = "复核" if reflect else "快速"
            frame = self.get_frame(request.binding_id)
            note = f"{mode}模式。{feedback}。最新画面 #{frame.sequence}，坐标为 0 到 1000 的整数。"
            if not left:
                note += "已达步数上限，只能 done 或 ask_user。"
            self.state["round"] += 1
            self.emit("observe", f"第 {self.state['round']} 轮 · {mode}模式", frame=frame.sequence)
            started = time.monotonic()
            executed = []
            after = None
            focus_until = 0.0
            next_reflect = False
            feedback = None
            messages = memory.messages(note, frame)
            async with aclosing(decisions(model, messages, reflect)) as lines:
                async for raw in lines:
                    elapsed = round((time.monotonic() - started) * 1000)
                    try:
                        decision = Decision.model_validate_json(raw)
                    except ValidationError:
                        feedback = "输出格式错误，已丢弃无效动作。请严格按示例返回 JSON"
                        self.emit("retry", feedback)
                        next_reflect = True
                        break
                    action = decision.action
                    verb = action.action
                    if executed and verb in ("done", "ask_user"):
                        # No success claim is accepted from the same image as a gesture.
                        next_reflect = True
                        break
                    # Let a tapped field gain focus. Generation and HID remain concurrent.
                    if focus_until > time.monotonic():
                        await asyncio.sleep(focus_until - time.monotonic())
                    latest = self.get_frame(request.binding_id)
                    typing = bool(executed) and verb in ("text", "key")
                    if ((frame.width, frame.height) != (latest.width, latest.height)
                            or await asyncio.to_thread(visual_diff_ratio, frame, latest, typing) > 0.12):
                        feedback = "画面变化，未执行剩余动作，正在重新定位"
                        self.emit("retry", feedback)
                        break
                    if verb == "done" and not reflect:
                        feedback = "快速模式报告任务完成，请独立核验画面并给出最终答复"
                        self.emit("verify", feedback, elapsed=elapsed)
                        next_reflect = True
                        break
                    if verb in ("done", "ask_user"):
                        if decision.observation:
                            self.emit("evidence", decision.observation, frame=frame.sequence, elapsed=elapsed)
                        self.finish("done" if verb == "done" else "blocked", decision.intent)
                        return
                    if not left:
                        self.finish("blocked", "已达步数上限，尚未确认完成")
                        return
                    signature = action.model_dump_json()
                    if verb != "wait" and detect_cycle(signatures + [signature]):
                        if reflect:
                            self.finish("blocked", "复核后仍在重复操作，已停止，请手动接管")
                            return
                        feedback = "发现动作循环，未再次执行。请根据当前界面换一种操作或请求接管"
                        self.emit("retry", feedback)
                        next_reflect = True
                        break

                    self.state["step"] += 1
                    burst_steps += 1
                    public_action = action.model_dump(exclude_none=True)
                    if verb == "text":
                        public_action["text"] = f"（{len(action.text)} 个字符）"
                    self.emit("decision", decision.intent, observation=decision.observation,
                              action=public_action, frame=frame.sequence, elapsed=elapsed, mode=mode,
                              first=not executed, request=self.state["round"])
                    if verb == "wait":
                        await asyncio.sleep(action.duration_ms / 1000)
                        feedback = "等待结束"
                    else:
                        result = await self.dispatch(decision.hid(request.binding_id, frame))
                        after = result["sent_after_frame"]
                        if verb == "tap":
                            focus_until = time.monotonic() + 0.09
                        self.emit("sent", "已发送 HID", frame=after)
                        feedback = "上一组操作已发出，请核验实际界面"
                    executed.append(decision.model_dump_json(exclude_none=True))
                    signatures.append(signature)
                    if (len(executed) >= min(6, left) or verb in ("swipe", "scroll", "long_press", "wait")
                            or (verb == "key" and action.key in ("Home", "AppSwitcher", "Enter", "Escape"))):
                        break
            if executed:
                memory.append_pair(note, "\n".join(executed))
                retries = 0
                if after is not None:
                    await self._after_action(request.binding_id, after)
                    latest = self.get_frame(request.binding_id)
                    if ((frame.width, frame.height) != (latest.width, latest.height)
                            or await asyncio.to_thread(visual_diff_ratio, frame, latest) > 0.03):
                        signatures.clear()
            else:
                retries += 1
                if retries >= 4:
                    raise ModelError("连续未能执行动作，请检查画面稳定性和模型输出")
                if feedback is None:
                    feedback = "模型未输出有效动作，请按格式给出下一步"
                    next_reflect = True
                    self.emit("retry", feedback)
            reflect = next_reflect
