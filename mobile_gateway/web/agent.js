let profile = null;
let run = null;
let connected = false;
let submitting = false;
const stages = { idle: "待命", running: "执行中", done: "已完成", blocked: "需接管", error: "失败", stopped: "已停止" };
const verbs = { tap: "点击", move: "移动", swipe: "滑动", long_press: "长按", scroll: "滚动",
  key: "按键", text: "输入", wait: "等待" };
const pad = number => String(number).padStart(2, "0");
const clock = t => {
  const d = new Date(t * 1000);
  return [d.getHours(), d.getMinutes(), d.getSeconds()].map(pad).join(":");
};

function updateTaskControls() {
  const reason = !connected ? "正在连接实时事件…" : !profile?.ready ? "请先配置视觉模型" :
    !status?.control_ready ? "绑定投屏与蓝牙后即可执行" : "";
  $("start").disabled = !!reason || submitting || running || !$("goal").value.trim();
  $("start").hidden = running;
  $("stop").hidden = !running;
  $("task-hint").textContent = running ? "停止任务后可手动接管" : reason || "Ctrl + Enter 执行 · 任务截图将发送到模型";
  $("goal").disabled = $("limit").disabled = running || submitting;
  $("save-model").disabled = running;
}

function displayProfile(cfg) {
  profile = cfg;
  $("model-name").textContent = cfg.ready ? cfg.model : "配置模型 ↗";
  $("model-name").classList.toggle("on", cfg.ready);
  $("dialect").value = cfg.dialect;
  $("base-url").value = cfg.base_url;
  $("model").value = cfg.model;
  $("api-key").value = "";
  $("api-key").placeholder = cfg.has_token ? "已配置 · 原地址留空保留" : "本地模型可留空";
  $("clear-key").checked = false;
  $("clear-label").hidden = !cfg.has_token;
  $("model-inputs").disabled = !cfg.editable;
  $("save-model").hidden = !cfg.editable;
  $("model-hint").textContent = cfg.editable ?
    "使用支持图片输入的模型。修改 API 地址时需重新填写密钥。" :
    "请在网关电脑通过 127.0.0.1 打开此页面配置。若启动时已指定模型，请修改启动参数。";
  updateTaskControls();
}

async function getModel() {
  try {
    displayProfile(await request("/agent/model"));
    return true;
  } catch (e) { message(e.message); return false; }
}

$("settings").onclick = $("model-name").onclick = async () => {
  if (await getModel()) {
    $("model-error").textContent = "";
    $("model-dialog").showModal();
  }
};
$("close").onclick = () => $("model-dialog").close();
$("model-dialog").onclose = () => { $("api-key").value = ""; };
$("model-form").onsubmit = async e => {
  e.preventDefault();
  const data = { model: $("model").value.trim(), dialect: $("dialect").value, base_url: $("base-url").value.trim() };
  if ($("clear-key").checked) data.token = "";
  else if ($("api-key").value.trim()) data.token = $("api-key").value.trim();
  try {
    displayProfile(await request("/agent/model", "PUT", data));
    $("model-dialog").close();
    message("");
  } catch (err) { $("model-error").textContent = err.message; }
};

$("goal").oninput = updateTaskControls;
$("goal").onkeydown = e => {
  if ((e.ctrlKey || e.metaKey) && e.key === "Enter" && !$("start").disabled) $("task").requestSubmit();
};
$("task").onsubmit = async e => {
  e.preventDefault();
  if ($("start").disabled || !status?.binding) return;
  submitting = true;
  updateTaskControls();
  try {
    await request("/agent/tasks", "POST", {
      goal: $("goal").value.trim(), binding_id: status.binding.id, max_steps: Number($("limit").value),
    });
    message("");
    renderAgent(await request("/agent/state"));
  } catch (err) { message(err.message); }
  finally { submitting = false; updateTaskControls(); }
};
$("stop").onclick = async () => {
  try {
    $("stop").disabled = true;
    renderAgent(await request("/agent/stop", "POST"));
  } catch (err) { message(err.message); }
  finally { $("stop").disabled = false; }
};

function element(tag, text, cls) {
  const item = document.createElement(tag);
  item.textContent = text;
  item.className = cls || "";
  return item;
}

function formatAction(a) {
  const point = (x, y) => [x, y].map(n => (n / 10) + "%").join(", ");
  let text = verbs[a.action];
  if (a.x != null) text += " (" + point(a.x, a.y) + ")";
  if (a.to_x != null) text += " → (" + point(a.to_x, a.to_y) + ")";
  if (a.key) text += " " + [...(a.modifiers || []), a.key].join(" + ");
  if (a.text) text += a.text;
  if (a.notches) text += " " + a.notches;
  if (a.duration_ms) text += " · " + a.duration_ms + " ms";
  return text;
}

let markerTimer;
function markAction(a) {
  const feed = $("feed").getBoundingClientRect();
  const box = $("screen").getBoundingClientRect();
  if (!feed.width || a.x == null) return;
  const mark = $("marker");
  mark.style.left = (feed.left - box.left + feed.width * a.x / 1000) + "px";
  mark.style.top = (feed.top - box.top + feed.height * a.y / 1000) + "px";
  mark.hidden = false;
  clearTimeout(markerTimer);
  markerTimer = setTimeout(() => { mark.hidden = true; }, 900);
}

function renderAgent(data) {
  const same = run && run.id === data.id;
  if (!same && data.status === "running") {
    $("goal").value = data.goal;
    $("limit").value = data.max_steps;
  }
  if (same && data.events.length < run.events.length) return;
  const list = $("timeline");
  const follow = !same || list.scrollHeight - list.clientHeight - list.scrollTop < 55;
  if (!same) list.replaceChildren();
  if (!data.id && !list.children.length) {
    const empty = element("div", "", "empty");
    empty.append(element("div", "✧", "star"), element("strong", "等待第一条指令"),
      element("p", "执行后，这里会显示画面判断、HID 动作和核验结果。"));
    list.append(empty);
  }
  for (const ev of data.events.slice(same ? run.events.length : 0)) {
    const row = element("div", "", "event " + ev.kind);
    const meta = [clock(ev.time)];
    if (ev.action) meta.push("第 " + ev.step + " 步", ev.mode);
    if (ev.frame != null) meta.push("#" + ev.frame);
    if (ev.elapsed != null) meta.push((ev.first ? "首动作 " : "") + ev.elapsed + " ms");
    row.append(element("time", meta.join("  ·  ")));
    if (ev.observation) row.append(element("p", ev.observation, "note"));
    row.append(element("p", ev.message));
    if (ev.action) {
      row.append(element("code", formatAction(ev.action)));
      if (data.status === "running" && Date.now() / 1000 - ev.time < 1.5) markAction(ev.action);
    }
    list.append(row);
  }
  run = data;
  running = data.status === "running";
  $("task-status").textContent = (data.id ? data.step + "/" + data.max_steps + " · " : "") + stages[data.status];
  $("task-status").className = "tag " + data.status;
  $("progress").hidden = !data.id;
  $("progress").firstElementChild.style.width = (data.status === "done" ? 100 : 100 * data.step / data.max_steps) + "%";
  if (follow) list.scrollTop = list.scrollHeight;
  if (status) render(status);
  else updateTaskControls();
}

const stream = new EventSource(api + "/agent/events");
stream.onopen = () => {
  connected = true;
  $("network").textContent = "网关在线";
  $("network").classList.add("on");
  if (!$("model-dialog").open) getModel();
};
stream.onmessage = event => renderAgent(JSON.parse(event.data));
stream.onerror = () => {
  connected = false;
  $("network").textContent = "重连中";
  $("network").classList.remove("on");
  updateTaskControls();
};
poll();
