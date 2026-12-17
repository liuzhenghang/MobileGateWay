"""Task-scoped version of MiniSkydive context/memory.py (Apache-2.0).

Keep the current JPEG only. Older observations and validated actions are text
pairs so a local vision model with a short context can also run the loop.
"""
import base64
import math
from collections import deque


def estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return max(1, math.ceil(cjk * 1.2 + other / 4.0) + 4)


class TaskMemory:
    def __init__(self, system_prompt, goal):
        self.prefix = [{"role": "system", "content": system_prompt},
                       {"role": "user", "content": goal},
                       {"role": "assistant", "content": "根据最新画面执行并核验目标。"}]
        self.turns = deque()
        self.summary = deque(maxlen=6)
        self.tokens = 0

    def append_pair(self, description, decision):
        tokens = estimate_text_tokens(description + decision)
        self.turns.append((description, decision, tokens))
        self.tokens += tokens
        # Compact complete pairs in blocks. Never evict the goal or newest turn.
        if self.tokens > 3000:
            while self.tokens > 1600 and len(self.turns) > 1:
                old, result, size = self.turns.popleft()
                self.tokens -= size
                self.summary.append(f"{old[:48]} {result[:112]}")

    def messages(self, description, frame):
        out = list(self.prefix)
        if self.summary:
            out.extend([{"role": "user", "content": "较早步骤摘要（仅供参考）\n" + "\n".join(self.summary)},
                        {"role": "assistant", "content": "已读取摘要。"}])
        for user, assistant, _ in self.turns:
            out.append({"role": "user", "content": user})
            out.append({"role": "assistant", "content": assistant})
        image = base64.b64encode(frame.jpeg).decode("ascii")
        out.append({"role": "user", "content": [
            {"type": "text", "text": description},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + image}},
        ]})
        return out
