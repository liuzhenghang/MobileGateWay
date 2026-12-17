import json
import math
import sys
import time
import unicodedata
from pathlib import Path
from typing import Annotated, Literal

ROOT = Path(__file__).resolve().parent
# Keep the MCP SDK separate from the running gateway's Python dependencies.
sys.path.insert(0, str(ROOT / ".deps"))

import httpx
from mcp.server.fastmcp import FastMCP
from pydantic import Field


TOKEN_FILE = ROOT.parent / "mobile_gateway" / ".runtime" / "token.txt"
POINTER_ACTIONS = {"move", "tap", "long_press", "swipe", "scroll"}
Action = Literal["tap", "move", "swipe", "long_press", "scroll", "text", "key", "shortcut"]
Modifier = Literal["Control", "Shift", "Alt", "Meta"]
Coordinate = Annotated[float, Field(ge=0, le=1)]
Match = Annotated[str, Field(max_length=90)]

mcp = FastMCP(
    "Mobile Device Gateway",
    instructions=(
        "只通过结构树观察手机。优先用精简树，点击用节点 ID。"
        "页面跳转可传 expect 并根据返回的验证状态确认结果。"
        "禁止使用截图、视频和任何图像接口。"
    ),
)
http = httpx.Client(
    base_url="http://127.0.0.1:8765/api/v1/",
    timeout=9,
    trust_env=False,
    follow_redirects=False,
)
observed = None
observed_nodes = {}


def gateway(route: Literal["device", "tree", "control"], *, query=None, body=None):
    if route not in ("device", "tree", "control"):
        raise ValueError("不支持此网关接口。")
    token = TOKEN_FILE.read_text(encoding="utf-8-sig").strip()
    if not token:
        raise RuntimeError("手机网关令牌为空。")
    try:
        response = http.request(
            "POST" if body is not None else "GET", route, params=query, json=body,
            headers={"Authorization": f"Bearer {token}"},
        )
    except httpx.RequestError as exc:
        message = "控制请求结果未知，请先读取结构树确认。" if body is not None else "无法连接手机网关。"
        raise RuntimeError(message) from exc
    if response.status_code >= 300:
        try:
            error = response.json()
            detail = error.get("detail") if isinstance(error, dict) else None
        except ValueError:
            detail = None
        raise RuntimeError(f"手机网关 HTTP {response.status_code}：{str(detail or response.reason_phrase)[:240]}")
    return None if response.status_code == 202 else response.json()


def tree(*, compact=False, match=None, limit=10, since=None, after=None):
    params = {}
    if compact:
        params.update(compact="true", limit=limit)
        if match:
            params["match"] = match
        if since:
            params["since"] = since
    if after is not None:
        params.update(after=after, wait_ms=700)
        return gateway("tree", query=params)
    for attempt in range(5):
        snapshot = gateway("tree", query=params)
        if snapshot is not None:
            return snapshot
        if attempt < 4:
            time.sleep(0.35)
    raise RuntimeError("结构树正在解析，请稍后再读取。")


def identity(snapshot):
    frame = snapshot["frame"]
    return snapshot["binding_id"], snapshot["page_id"], frame["width"], frame["height"]


def remember(snapshot):
    global observed
    current = identity(snapshot)
    if current != observed or len(observed_nodes) > 300:
        observed_nodes.clear()
    observed = current
    observed_nodes.update((node["id"], node) for node in snapshot["tree"]["children"])


def normalized(label):
    return "".join(unicodedata.normalize("NFKC", label).casefold().split())


def target_node(node_id, snapshot):
    old = observed_nodes.get(node_id)
    if old is None or observed != identity(snapshot):
        raise ValueError("目标节点已失效，请重新读取当前页面的结构树。")
    nodes = snapshot["tree"]["children"]
    exact = next((node for node in nodes if node["id"] == node_id), None)
    if exact is not None:
        return exact
    label = normalized(old["text"])
    matches = [
        node for node in nodes
        if label and normalized(node["text"]) == label and node["role"] == old["role"]
        and math.dist(node["center"], old["center"]) <= 0.045
        and (not old.get("tap_target") or node.get("tap_target"))
    ]
    if len(matches) != 1:
        raise ValueError("无法在当前页面唯一定位该节点，请重新读取结构树。")
    return matches[0]


def as_text(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


@mcp.tool(structured_output=False)
def status() -> str:
    """读取手机网关连接状态、AirPlay、蓝牙、绑定和控制就绪状态。"""
    device = gateway("device")
    return as_text({
        "control_ready": device["control_ready"],
        "receiver": device["receiver"],
        "airplay_connected": bool(device["airplay"]),
        "bluetooth_connected": bool(device["bluetooth"]["peers"]),
        "bluetooth_error": device["bluetooth"]["error"],
        "bound": device["binding"] is not None,
        "frame": device["frame"],
    })


@mcp.tool(structured_output=False)
def tree_compact(
    match: Match | None = None,
    limit: Annotated[int, Field(ge=1, le=20)] = 10,
    since: Annotated[str, Field(max_length=24)] | None = None,
) -> str:
    """读取精简结构树。match 支持用 | 分隔关键词，since 接收上次 page_id。"""
    snapshot = tree(compact=True, match=match, limit=limit, since=since)
    remember(snapshot)
    return as_text({key: value for key, value in snapshot.items() if key != "binding_id"})


@mcp.tool(structured_output=False)
def tree_full() -> str:
    """读取完整、未精简的结构树，包含节点边界框和检测信息。"""
    snapshot = tree()
    remember(snapshot)
    return as_text({key: value for key, value in snapshot.items() if key != "binding_id"})


@mcp.tool(structured_output=False)
def control(
    action: Action,
    node_id: Annotated[str, Field(max_length=40)] | None = None,
    x: Coordinate | None = None,
    y: Coordinate | None = None,
    to_x: Coordinate | None = None,
    to_y: Coordinate | None = None,
    text: Annotated[str, Field(min_length=1, max_length=128)] | None = None,
    key: Annotated[str, Field(min_length=1, max_length=20)] | None = None,
    modifiers: Annotated[list[Modifier], Field(max_length=4)] | None = None,
    shortcut_id: Annotated[str, Field(max_length=32)] | None = None,
    duration_ms: Annotated[int, Field(ge=30, le=1500)] | None = None,
    notches: Annotated[int, Field(ge=-16, le=16)] | None = None,
    expect: Match | None = None,
) -> str:
    """操作手机。tap 优先用最新树的 node_id。坐标为 0 至 1。Home 和 AppSwitcher 用 key。expect 是预期的新页面文字，可用 | 分隔。"""
    if node_id is not None and action != "tap":
        raise ValueError("只有 tap 支持 node_id。")
    device = gateway("device")
    if not device["control_ready"] or not device["binding"] or not device["frame"]:
        raise RuntimeError("手机尚未就绪，请读取 status。")
    binding = device["binding"]["id"]
    frame = device["frame"]
    before = None
    if action in POINTER_ACTIONS:
        before = tree()
        current_binding, _, width, height = identity(before)
        if current_binding != binding or (width, height) != (frame["width"], frame["height"]):
            raise RuntimeError("手机绑定或屏幕尺寸已变化，请重新读取结构树。")
        if node_id is not None:
            node = target_node(node_id, before)
            x, y = (node.get("tap_target") or node)["center"]
        elif observed != identity(before) or x is None or y is None:
            raise ValueError("请先读取当前页面的结构树并提供坐标。")
    if expect:
        before = tree(compact=True, match=expect, limit=4)
        if before["binding_id"] != binding or (action in POINTER_ACTIONS and identity(before) != observed):
            raise RuntimeError("手机页面或绑定已变化，请重新读取结构树。")
    body = {
        "action": action, "binding_id": binding, "width": frame["width"], "height": frame["height"],
        "x": x, "y": y, "to_x": to_x, "to_y": to_y, "text": text, "key": key,
        "modifiers": modifiers, "shortcut_id": shortcut_id, "duration_ms": duration_ms, "notches": notches,
    }
    sent = gateway("control", body={field: value for field, value in body.items() if value is not None})
    after = max(sent.get("sent_after_frame", frame["id"]), before["frame"]["id"] if before else 0)
    result = {"sent": True, "sent_after_frame": after}
    if not expect:
        return as_text(result)

    deadline = time.monotonic() + 3.6
    while time.monotonic() < deadline:
        current = tree(compact=True, match=expect, limit=4, after=after)
        if current is None:
            continue
        if current["binding_id"] != binding:
            return as_text({**result, "verification": "binding_changed"})
        after = current["frame"]["id"]
        nodes = current["tree"]["children"]
        if nodes and (current["page_id"] != before["page_id"] or not before["tree"]["children"]):
            remember(current)
            return as_text({**result, "verification": "expected_visible", "page_id": current["page_id"], "nodes": nodes})
    return as_text({**result, "verification": "expected_not_seen"})


if __name__ == "__main__":
    mcp.run(transport="stdio")
