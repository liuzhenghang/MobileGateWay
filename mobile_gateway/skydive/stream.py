"""Adaptation of MiniSkydive's line parser and concurrent executor queue."""
import asyncio
from contextlib import aclosing

from .model import ModelError


async def action_lines(model, messages):
    """Keep consuming SSE while the HID worker is busy. Discard pending lines on cancellation."""
    queue = asyncio.Queue(maxsize=6)

    async def read():
        try:
            buf = ""
            async with aclosing(model.stream_fast_action(messages)) as chunks:
                async for chunk in chunks:
                    buf += chunk
                    if len(buf) > 16384:
                        raise ModelError("动作输出过长")
                    while "\n" in buf:
                        line, buf = buf.split("\n", 1)
                        if line.strip():
                            await queue.put(line.strip())
                if buf.strip():
                    await queue.put(buf.strip())
            await queue.put(None)
        except Exception as exc:
            await queue.put(exc)

    reader = asyncio.create_task(read())
    try:
        while (item := await queue.get()) is not None:
            if isinstance(item, Exception):
                raise item
            yield item
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)


async def decisions(model, messages, reflect):
    if reflect:
        yield await model.reflect_low_thinking(messages)
    else:
        async with aclosing(action_lines(model, messages)) as lines:
            async for line in lines:
                yield line
