const $ = id => document.getElementById(id);
const api = "/api/v1";
let status = null;
let running = false;
let streamSource = null;
let gesture = null;
let pending = false;
let lastWheel = 0;
let shortcuts = null;

async function request(path, method = "GET", data) {
  const response = await fetch(api + path, {
    method, cache: "no-store",
    headers: data ? { "Content-Type": "application/json" } : {},
    body: data ? JSON.stringify(data) : undefined,
  });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    const detail = typeof error.detail === "string" ? error.detail : error.detail?.[0]?.msg;
    throw Object.assign(new Error(detail || "请求失败"), {
      status: response.status,
    });
  }
  return response.status === 204 ? null : response.json();
}

function message(text) {
  $("message").textContent = text;
}

function choices(select, entries, empty, fixed) {
  const selected = fixed || select.value;
  const signature = JSON.stringify(entries);
  if (select.dataset.entries !== signature) {
    select.replaceChildren(...(entries.length
      ? entries.map(({ id, name }) => new Option(name, id))
      : [new Option(empty, "")]));
    select.dataset.entries = signature;
  }
  if ([...select.options].some(option => option.value === selected)) select.value = selected;
  select.disabled = !!fixed || !entries.length;
}

function showStream() {
  const source = $("video-source").value || null;
  if (source !== streamSource) {
    streamSource = source;
    if (source) $("feed").src = api + "/video.mjpeg?source=" + encodeURIComponent(source);
    else $("feed").removeAttribute("src");
  }
  const visible = !!source && status.airplay.some(device => device.id === source);
  $("feed").hidden = !visible;
  $("placeholder").hidden = visible;
  $("snapshot").hidden = !visible;
  $("structure").hidden = !visible || !status.binding;
  $("snapshot").href = api + "/image.jpg?source=" + encodeURIComponent(source || "");
}

function render(data) {
  status = data;
  if (profile && (profile.model !== data.agent_model || profile.ready !== data.agent_ready)
      && !$("model-dialog").open) getModel();
  $("live-dot").classList.toggle("on", !!data.frame);
  $("bound").textContent = data.control_ready ? "已就绪" : data.binding ? "已掉线" : "未绑定";
  $("bound").classList.toggle("on", data.control_ready);
  $("pair-help").hidden = data.control_ready;
  $("receiver-name").textContent = data.receiver.name;
  $("airplay-state").textContent = data.airplay.length ? "已收到画面" : data.receiver.ready ? "等待投屏" : "接收端未就绪";
  $("ble-state").textContent = data.bluetooth.peers.length ? "已订阅" : data.bluetooth.advertising ? "等待配对" : "未广播";
  const sources = [...data.airplay];
  if (data.binding && !sources.some(s => s.id === data.binding.airplay_id))
    sources.push({ id: data.binding.airplay_id, name: "已绑定的 iPhone（离线）" });
  const peers = data.bluetooth.peers.map((id, i) => ({ id, name: "蓝牙设备 " + (i + 1) + " · " + id.slice(-6) }));
  if (data.binding && !peers.some(d => d.id === data.binding.bluetooth_id))
    peers.push({ id: data.binding.bluetooth_id, name: "已绑定设备（离线）" });
  choices($("video-source"), sources, "等待 AirPlay", data.binding?.airplay_id);
  choices($("bluetooth-peer"), peers, "等待蓝牙订阅", data.binding?.bluetooth_id);
  const fps = data.frame && Date.now() / 1000 - data.frame.timestamp < 1 && data.frame.fps;
  $("resolution").textContent = data.frame
    ? data.frame.width + " × " + data.frame.height + (fps ? " · " + Math.round(fps) + " fps" : "")
    : "等待投屏";
  $("bind").textContent = data.binding ? "解除绑定" : "绑定并启用控制";
  $("bind").classList.toggle("secondary", !!data.binding);
  $("bind").disabled = running || (!data.binding && (!data.airplay.length || !data.bluetooth.peers.length));
  $("screen").classList.toggle("active", data.control_ready && !running);
  for (const element of [
    $("home"), $("app-switcher"), $("text"), $("send"),
    ...$("keys").children, ...$("shortcut-buttons").children,
  ]) element.disabled = !data.control_ready || running;
  showStream();
  updateTaskControls();
}

async function refresh() {
  try {
    const data = await request("/device");
    if (data.receiver.error || data.bluetooth.error) message(data.receiver.error || data.bluetooth.error);
    render(data);
    if (shortcuts === null) await loadShortcuts();
  } catch (error) {
    message(error.message);
    status = null;
    updateTaskControls();
  }
}

async function control(action) {
  if (running || !status?.control_ready || pending) return;
  pending = true;
  try {
    await request("/control", "POST", {
      width: status.frame.width, height: status.frame.height, binding_id: status.binding.id,
      ...action,
    });
    message("");
  } catch (error) {
    message(error.message);
    await refresh();
  } finally {
    pending = false;
  }
}

$("video-source").addEventListener("change", showStream);
$("bind").addEventListener("click", async () => {
  try {
    if (!status || running) return;
    if (status.binding) await request("/binding", "DELETE");
    else await request("/binding", "POST", {
      airplay_id: $("video-source").value, bluetooth_id: $("bluetooth-peer").value,
    });
    message("");
    await refresh();
  } catch (error) {
    message(error.message);
  }
});

function position(event) {
  const bounds = $("feed").getBoundingClientRect();
  const clamp = value => Math.max(0, Math.min(1, value));
  return {
    x: clamp((event.clientX - bounds.left) / bounds.width),
    y: clamp((event.clientY - bounds.top) / bounds.height),
  };
}

$("feed").addEventListener("pointerdown", event => {
  if (event.button !== 0 || running || !status?.control_ready || pending) return;
  event.preventDefault();
  $("screen").focus({ preventScroll: true });
  $("feed").setPointerCapture(event.pointerId);
  gesture = {
    pointer: event.pointerId, cx: event.clientX, cy: event.clientY,
    point: position(event), started: performance.now(),
  };
});

$("feed").addEventListener("pointerup", event => {
  if (!gesture || event.pointerId !== gesture.pointer) return;
  const start = gesture;
  gesture = null;
  const end = position(event);
  const elapsed = performance.now() - start.started;
  if (Math.hypot(event.clientX - start.cx, event.clientY - start.cy) >= 8) {
    control({
      action: "swipe", ...start.point, to_x: end.x, to_y: end.y,
      duration_ms: Math.round(Math.max(180, Math.min(900, elapsed))),
    });
  } else control({ action: elapsed > 500 ? "long_press" : "tap", ...start.point });
});

$("feed").addEventListener("pointercancel", () => { gesture = null; });
$("feed").addEventListener("wheel", event => {
  if (running || !status?.control_ready) return;
  event.preventDefault();
  const now = performance.now();
  if (now - lastWheel < 100 || !event.deltaY) return;
  lastWheel = now;
  control({ action: "scroll", ...position(event), notches: event.deltaY > 0 ? -2 : 2 });
}, { passive: false });

$("screen").addEventListener("keydown", event => {
  if (running || !status?.control_ready || event.isComposing || event.repeat) return;
  const assigned = shortcuts?.find(item => item.trigger === event.key);
  if (assigned && !event.ctrlKey && !event.shiftKey && !event.altKey && !event.metaKey) {
    event.preventDefault();
    control({ action: "shortcut", shortcut_id: assigned.id });
    return;
  }
  const supported = ["Home", "Enter", "Escape", "Backspace", "Tab", "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Delete", "Insert", "End", "PageUp", "PageDown"];
  if (!supported.includes(event.key) && !/^[\x20-\x7e]$|^F(?:[1-9]|1[0-2])$/.test(event.key)) return;
  event.preventDefault();
  const modifiers = [
    ["Control", event.ctrlKey], ["Shift", event.shiftKey],
    ["Alt", event.altKey], ["Meta", event.metaKey],
  ].filter(([, active]) => active).map(([name]) => name);
  control({ action: "key", key: event.key, modifiers });
});

$("type-form").addEventListener("submit", async event => {
  event.preventDefault();
  const input = $("text");
  if (input.value) await control({ action: "text", text: input.value });
});

$("keys").addEventListener("click", event => {
  if (event.target.dataset.key) control({ action: "key", key: event.target.dataset.key });
});

$("home").addEventListener("click", () => control({ action: "key", key: "Home" }));
$("app-switcher").addEventListener("click", () => control({ action: "key", key: "AppSwitcher" }));

for (let number = 1; number <= 12; number++) {
  const key = "F" + number;
  $("shortcut-trigger").add(new Option(key, key));
}

async function loadShortcuts(selected = $("shortcut-select").value) {
  shortcuts = await request("/shortcuts");
  $("shortcut-select").replaceChildren(
    new Option("新建快捷键", ""),
    ...shortcuts.map(item => new Option(item.name, item.id)),
  );
  $("shortcut-select").value = shortcuts.some(item => item.id === selected) ? selected : "";
  $("shortcut-buttons").replaceChildren(...shortcuts.map(item => {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = item.name + (item.trigger ? " · " + item.trigger : "");
    button.disabled = running || !status?.control_ready;
    button.addEventListener("click", () => control({ action: "shortcut", shortcut_id: item.id }));
    return button;
  }));
  fillShortcut();
}

function fillShortcut() {
  const item = shortcuts?.find(item => item.id === $("shortcut-select").value);
  $("shortcut-name").value = item?.name || "";
  $("shortcut-key").value = item?.key || "";
  $("shortcut-trigger").value = item?.trigger || "";
  $("shortcut-delete").hidden = !item;
  for (const checkbox of $("shortcut-form").querySelectorAll('[name="modifier"]')) {
    checkbox.checked = item?.modifiers.includes(checkbox.value) || false;
  }
}

$("shortcut-select").addEventListener("change", fillShortcut);
$("shortcut-form").addEventListener("submit", async event => {
  event.preventDefault();
  const id = $("shortcut-select").value;
  const data = {
    name: $("shortcut-name").value, key: $("shortcut-key").value,
    modifiers: new FormData(event.currentTarget).getAll("modifier"),
    trigger: $("shortcut-trigger").value || null,
  };
  try {
    const item = await request(id ? "/shortcuts/" + id : "/shortcuts", id ? "PUT" : "POST", data);
    await loadShortcuts(item.id);
    message("");
  } catch (error) {
    message(error.message);
  }
});

$("shortcut-delete").addEventListener("click", async () => {
  const id = $("shortcut-select").value;
  if (!id) return;
  try {
    await request("/shortcuts/" + id, "DELETE");
    await loadShortcuts("");
    message("");
  } catch (error) {
    message(error.message);
  }
});

async function poll() {
  await refresh();
  setTimeout(poll, 1200);
}
$("feed").addEventListener("error", () => { streamSource = null; });
