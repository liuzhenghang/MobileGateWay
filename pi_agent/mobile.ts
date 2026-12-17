import { readFile } from "node:fs/promises";
import { setTimeout as delay } from "node:timers/promises";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { StringEnum } from "@earendil-works/pi-ai";
import { Type } from "typebox";

const gateway = "http://127.0.0.1:8765/api/v1";
const coordinate = Type.Optional(Type.Number({ minimum: 0, maximum: 1 }));
const actions = [
  "tap", "move", "swipe", "long_press", "scroll", "text", "key", "shortcut",
] as const;
const modifiers = ["Control", "Shift", "Alt", "Meta"] as const;

type Frame = { id: number; width: number; height: number; fps?: number };
type Node = {
  id: string;
  role: string;
  text: string;
  kind?: string;
  state?: string;
  value?: string;
  center: [number, number];
  interactable: boolean | null;
  tap_target?: { kind: string; center: [number, number] };
  nearby_text?: string[];
};
type Tree = {
  binding_id: string;
  backend: string;
  frame: Frame;
  latest_frame_id: number;
  age_ms: number;
  parse_ms: number;
  page_id: string;
  screen?: string;
  screen_state?: string;
  total_nodes?: number;
  matched_nodes?: number;
  tree: { children: Node[] };
};
type Device = {
  receiver: { name: string; ready: boolean; error: string | null };
  airplay: unknown[];
  bluetooth: { peers: string[]; advertising: boolean; error: string | null };
  binding: { id: string } | null;
  frame: Frame | null;
  control_ready: boolean;
};

function result(data: unknown) {
  return {
    content: [{ type: "text" as const, text: JSON.stringify(data) }],
    details: {},
  };
}

async function request(path: string, signal?: AbortSignal, body?: object) {
  const tokenFile = process.env.MOBILE_PI_GATEWAY_TOKEN_FILE;
  if (!tokenFile) throw new Error("请通过 Start-MobileAgent.ps1 启动，以加载网关凭证。");
  const token = (await readFile(tokenFile, "utf8")).trim();
  if (!token) throw new Error("手机网关令牌为空。");
  const headers = { Authorization: `Bearer ${token}`, "Content-Type": "application/json" };
  const timeout = AbortSignal.timeout(path.startsWith("/tree?") ? 60_000 : 9_000);
  const response = await fetch(gateway + path, {
    method: body ? "POST" : "GET",
    headers,
    body: body ? JSON.stringify(body) : undefined,
    signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    redirect: "error",
  });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    const detail = typeof error.detail === "string" ? error.detail.slice(0, 300) : response.statusText;
    throw new Error(`手机网关 HTTP ${response.status} ${detail}`);
  }
  return response;
}

async function getTree(
  signal?: AbortSignal, options: { match?: string; limit?: number; after?: number; wait?: number } = {},
): Promise<Tree | undefined> {
  const query = new URLSearchParams({ compact: "true", limit: String(options.limit ?? 10) });
  if (options.match) query.set("match", options.match);
  if (options.after !== undefined) {
    query.set("after", String(options.after));
    query.set("wait_ms", String(options.wait ?? 800));
  }
  const path = "/tree?" + query;
  for (let attempt = 0; attempt < 5; attempt++) {
    const response = await request(path, signal);
    if (response.status !== 202) return response.json();
    await response.body?.cancel();
    if (options.after !== undefined) return undefined;
    if (attempt < 4) await delay(400, undefined, { signal });
  }
  throw new Error("结构树正在解析，请稍后再读取。");
}

async function currentTree(signal?: AbortSignal, match?: string, limit?: number) {
  const tree = await getTree(signal, { match, limit });
  if (!tree) throw new Error("当前结构树尚未就绪。");
  return tree;
}

function normalized(text: string) {
  return text.normalize("NFKC").toLowerCase().replace(/\s+/g, "");
}

function resolveNode(oldNode: Node, current: Tree) {
  const exact = current.tree.children.find(node => node.id === oldNode.id);
  if (exact) return exact;
  const label = normalized(oldNode.text);
  if (!label) throw new Error("无文字的旧节点已失效，请重新读取结构树。");
  const alternatives = current.tree.children.filter(node =>
    node.role === oldNode.role
    && normalized(node.text) === label
    && Math.hypot(node.center[0] - oldNode.center[0], node.center[1] - oldNode.center[1]) <= 0.045
  );
  if (alternatives.length !== 1) throw new Error("页面或目标已变化，请重新读取结构树。");
  return alternatives[0];
}

function registerExpert(pi: ExtensionAPI) {
  const { MOBILE_PI_EXPERT_URL: url, MOBILE_PI_EXPERT_MODEL: model,
    MOBILE_PI_EXPERT_TOKEN: token } = process.env;
  if (!url || !model || !token) return;
  const endpoint = new URL(url.replace(/\/$/, "") + "/chat/completions");
  if (endpoint.protocol !== "https:" && !["127.0.0.1", "localhost"].includes(endpoint.hostname)) {
    throw new Error("专家服务使用 HTTPS 或本机回环地址。");
  }
  pi.registerTool({
    name: "consult_expert",
    label: "咨询专家",
    description: "针对受阻的手机任务获取建议。专家接收文字上下文和问题，不接收设备工具。",
    parameters: Type.Object({
      objective: Type.String({ maxLength: 800 }),
      situation: Type.String({ maxLength: 1800 }),
      attempted: Type.String({ maxLength: 1200 }),
      question: Type.String({ maxLength: 800 }),
    }),
    async execute(_id, params, signal) {
      const timeout = AbortSignal.timeout(45_000);
      const response = await fetch(endpoint, {
        method: "POST",
        headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
        signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
        redirect: "error",
        body: JSON.stringify({
          model,
          max_tokens: 1200,
          messages: [
            { role: "system", content: "你只提供手机任务的诊断、下一步建议和验收方法。实际操作由 Worker 执行。不要索取令牌或其他凭证。" },
            { role: "user", content: JSON.stringify(params) },
          ],
        }),
      });
      if (!response.ok) throw new Error(`专家服务 HTTP ${response.status}`);
      const reply = (await response.json()).choices?.[0]?.message?.content;
      if (typeof reply !== "string" || !reply.trim()) throw new Error("专家服务未返回可读建议。");
      return { content: [{ type: "text", text: reply }], details: {} };
    },
  });
}

export default function mobile(pi: ExtensionAPI) {
  let observed: { bindingId: string; page: string; frame: Frame; nodes: Map<string, Node> } | undefined;
  const priorViews = new Map<string, string>();

  function remember(tree: Tree) {
    if (observed?.bindingId !== tree.binding_id || observed?.page !== tree.page_id) {
      observed = { bindingId: tree.binding_id, page: tree.page_id, frame: tree.frame, nodes: new Map() };
      priorViews.clear();
    }
    observed.frame = tree.frame;
    if (observed.nodes.size > 150) observed.nodes.clear();
    for (const node of tree.tree.children) observed.nodes.set(node.id, node);
  }

  function concise(node: Node) {
    return {
      id: node.id, text: node.text,
      kind: node.kind ?? node.tap_target?.kind ?? node.role,
      ...(node.state ? { state: node.state } : {}),
      ...(node.value ? { value: node.value } : {}),
      ...(node.nearby_text?.length ? { nearby: node.nearby_text } : {}),
    };
  }

  pi.registerTool({
    name: "mobile_status",
    label: "手机连接状态",
    description: "查看本机 Mobile Device Gateway 的 AirPlay、蓝牙、绑定和当前帧尺寸。",
    parameters: Type.Object({}),
    async execute(_id, _params, signal) {
      const data: Device = await (await request("/device", signal)).json();
      return result({
        control_ready: data.control_ready,
        receiver: data.receiver,
        airplay_connected: data.airplay.length > 0,
        bluetooth_connected: data.bluetooth.peers.length > 0,
        bluetooth_advertising: data.bluetooth.advertising,
        bluetooth_error: data.bluetooth.error,
        bound: data.binding !== null,
        frame: data.frame,
      });
    },
  });

  pi.registerTool({
    name: "mobile_tree",
    label: "读取手机结构树",
    description: "读精简结构树。match 支持用 | 分隔备选词；默认最多 10 节点，支持查询附近同一行的文字。重复读到同一结果只返回 unchanged，继续依据上一轮已读结果行动。",
    parameters: Type.Object({
      match: Type.Optional(Type.String({ maxLength: 90, description: "包含此文字，或以 | 分隔多个备选目标" })),
      limit: Type.Optional(Type.Integer({ minimum: 1, maximum: 20 })),
    }),
    executionMode: "sequential",
    async execute(_id, params, signal) {
      const tree = await currentTree(signal, params.match, params.limit);
      remember(tree);
      const nodes = tree.tree.children.map(concise);
      const view = JSON.stringify([normalized(params.match ?? ""), params.limit ?? 10]);
      const signature = JSON.stringify([tree.screen, tree.screen_state, nodes.map(({ id: _id, ...node }) => node)]);
      if (priorViews.get(view) === signature) {
        return result({ page: tree.page_id, unchanged: true, matched: tree.matched_nodes });
      }
      priorViews.set(view, signature);
      return result({
        backend: tree.backend, page: tree.page_id, frame: tree.frame,
        screen: tree.screen, screen_state: tree.screen_state,
        matched: tree.matched_nodes, total: tree.total_nodes, nodes,
      });
    },
  });

  pi.registerTool({
    name: "mobile_control",
    label: "操作手机",
    description: "操作 iPhone。tap 优先使用 node_id，已配对的图标将自动用图标中心。导航时传 expect（预期新页面的文字，可用 | 分隔），工具会等待并返回实际验证结果。Home 和 AppSwitcher 用 key。",
    parameters: Type.Object({
      action: StringEnum(actions),
      node_id: Type.Optional(Type.String({ maxLength: 40, description: "仅用于 tap，来自最近一次 mobile_tree" })),
      x: coordinate, y: coordinate,
      to_x: coordinate, to_y: coordinate,
      duration_ms: Type.Optional(Type.Integer({ minimum: 30, maximum: 1500 })),
      notches: Type.Optional(Type.Integer({ minimum: -16, maximum: 16 })),
      text: Type.Optional(Type.String({ minLength: 1, maxLength: 128 })),
      key: Type.Optional(Type.String({ minLength: 1, maxLength: 20 })),
      modifiers: Type.Optional(Type.Array(StringEnum(modifiers), { maxItems: 4 })),
      shortcut_id: Type.Optional(Type.String({ maxLength: 32 })),
      expect: Type.Optional(Type.String({ maxLength: 90, description: "动作后预计新出现的页面文字" })),
    }),
    executionMode: "sequential",
    async execute(_id, params, signal) {
      const data: Device = await (await request("/device", signal)).json();
      if (!data.control_ready || !data.binding || !data.frame) {
        throw new Error("iPhone 尚未处于可控制状态，请查看 mobile_status。");
      }
      const { node_id: nodeId, expect, ...action } = params;
      const verify = action.action !== "move" && (expect || action.action !== "text");
      const before = verify ? await currentTree(signal, expect, expect ? 3 : 1) : undefined;
      let width = data.frame.width;
      let height = data.frame.height;
      let targetKind: string | undefined;
      if (nodeId) {
        if (action.action !== "tap") throw new Error("node_id 只用于 tap。");
        const old = observed?.nodes.get(nodeId);
        if (!observed || !old || observed.bindingId !== data.binding.id) {
          throw new Error("请先用 mobile_tree 读取当前绑定中的目标节点。");
        }
        const current = await currentTree(signal, old.text || undefined, 20);
        if (current.binding_id !== data.binding.id || current.frame.width !== observed.frame.width
          || current.frame.height !== observed.frame.height) {
          throw new Error("绑定或画面方向已变化，请重新读取目标。");
        }
        const target = resolveNode(old, current);
        if (old.tap_target && !target.tap_target && old.id !== target.id) {
          throw new Error("当前画面已失去图标定位，请重新查找目标。");
        }
        targetKind = target.tap_target?.kind ?? target.role;
        [action.x, action.y] = (target.tap_target ?? target).center;
        ({ width, height } = current.frame);
      } else if (["tap", "move", "swipe", "long_press", "scroll"].includes(action.action)) {
        if (!observed || observed.bindingId !== data.binding.id || observed.frame.width !== width
          || observed.frame.height !== height) {
          throw new Error("请先读取当前结构树，再发坐标操作。");
        }
      }
      const response = await request("/control", signal, {
        ...action, binding_id: data.binding.id, width, height,
      });
      const sent = await response.json();
      const frame = Math.max(sent.sent_after_frame ?? data.frame.id, before?.frame.id ?? 0);
      if (!before) return result({ sent: true, after: frame, target: targetKind });

      let after = frame;
      let page = before.page_id;
      let changed = false;
      let receivedTree = false;
      const deadline = Date.now() + (expect ? 3600 : 2100);
      while (Date.now() < deadline) {
        const next = await getTree(signal, { match: expect, limit: expect ? 4 : 5, after });
        if (!next) continue;
        if (next.binding_id !== data.binding.id) break;
        receivedTree = true;
        after = next.frame.id;
        page = next.page_id;
        changed ||= next.page_id !== before.page_id;
        if (expect ? next.tree.children.length > 0 && (changed || !before.tree.children.length) : changed) {
          remember(next);
          return result({
            sent: true, target: targetKind, page, frame: after, page_changed: changed,
            verification: expect ? "expected_visible" : "page_changed",
            screen: next.screen, screen_state: next.screen_state,
            nodes: next.tree.children.map(concise),
          });
        }
      }
      return result({
        sent: true, target: targetKind, page, frame: after, page_changed: changed,
        verification: !receivedTree ? "no_new_tree" : expect ? "expected_not_seen" : "unchanged",
      });
    },
  });

  registerExpert(pi);
}
