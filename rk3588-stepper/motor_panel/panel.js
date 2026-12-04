"use strict";

const byId = (id) => document.getElementById(id);
const form = byId("motion");
const run = byId("run");
const stop = byId("stop");
const clear = byId("clear");
const notice = byId("notice");
const speed = byId("speed");
const speedNote = byId("speed-note");
const segmentPulses = 1600;
const maxPulses = Number(byId("pulses").max);
const pageHeader = { "X-V22-Page": crypto.randomUUID().replaceAll("-", "") };
const directions = { cw: "顺时针", ccw: "逆时针" };
let lastState = null;
let sending = "";
let latestRequest = 0;
let displayedEvents = "";

function settings() {
  return {
    target: form.elements.target.value,
    pulses: byId("pulses").valueAsNumber,
    speed_hz: Number(speed.value),
    right: form.elements.right.value,
    left: form.elements.left.value,
  };
}

function renderControls() {
  const state = lastState;
  const idle = state && state.connected && state.stage === "idle" && state.state !== "MOVING";
  if (state && state.connected && !state.speed_control) speed.value = "200";
  speed.disabled = !idle || !state.speed_control || Boolean(sending);
  const speedHelp = state && state.connected
    ? (state.speed_control ? "按 1600 脉冲/圈估算" : "当前固件固定 200 Hz")
    : "等待 STM32 状态";
  if (speedNote.textContent !== speedHelp) speedNote.textContent = speedHelp;
  const move = settings();
  const selected = [];
  if (move.target !== "right") selected.push("左侧" + directions[move.left]);
  if (move.target !== "left") selected.push("右侧" + directions[move.right]);
  byId("left-axis").disabled = move.target === "right";
  byId("right-axis").disabled = move.target === "left";
  const valid = Number.isInteger(move.pulses) && move.pulses >= 1 && move.pulses <= maxPulses;
  const openLimit = state?.max_open_pulses || segmentPulses;
  const segmented = valid && move.pulses > openLimit;
  const detail = segmented
    ? " · " + Math.ceil(move.pulses / openLimit) + " 段"
    : "";
  byId("preview").textContent = valid
    ? selected.join(" / ") + " · " + move.pulses + " 脉冲/轴" + " · " + move.speed_hz + " Hz" + detail
    : "请输入 1–" + maxPulses + " 的整数";
  run.textContent = segmented ? "开始分段试转" : "开始试转";
  const locked = state && (state.estop || state.stop_requested);
  run.disabled = !valid || !idle || Boolean(sending) || locked
    || state.state !== "READY" || state.fault !== "OK";
  clear.disabled = !idle || Boolean(sending) || (!locked && state.fault === "OK");
  stop.disabled = sending === "stop" || (state && state.stage === "stopping");
}

function renderEvents(events) {
  const current = JSON.stringify(events);
  if (current === displayedEvents) return;
  displayedEvents = current;
  const list = byId("events");
  list.replaceChildren();
  if (!events.length) {
    const empty = document.createElement("li");
    empty.className = "empty";
    empty.textContent = "暂无记录";
    list.append(empty);
    return;
  }
  for (const event of events) {
    const item = document.createElement("li");
    const time = document.createElement("time");
    const message = document.createElement("span");
    time.textContent = new Date(event.time).toLocaleTimeString("zh-CN", { hour12: false });
    message.textContent = event.message;
    item.dataset.level = event.level;
    item.append(time, message);
    list.append(item);
  }
}

function render(state) {
  lastState = state;
  const status = byId("state");
  const labels = {
    starting: ["发送运动命令", "busy"],
    moving: ["正在输出脉冲", "busy"],
    stopping: ["正在发送急停", "bad"],
    clearing: ["正在清故障", "wait"],
  };
  let text = "网页服务未连接", tone = "bad", fault = "请检查本机网页服务或 SSH 隧道";
  if (state) {
    byId("port").textContent = state.port;
    if (!state.connected) {
      text = state.error ? "UART 无应答" : "等待下位机";
      tone = state.error ? "bad" : "wait";
      fault = state.error || "等待 STM32 状态";
    } else if (state.estop) {
      text = "急停已锁存";
      fault = "STM32 已锁存急停";
    } else if (state.stop_requested) {
      text = "急停待确认";
      fault = "急停未确认，试转已锁定";
    } else if (state.fault !== "OK" || state.state === "INHIBITED") {
      text = "STM32 故障";
      fault = state.fault;
    } else if (state.state === "READY") {
      text = "STM32 就绪";
      tone = "good";
      fault = "无故障锁存";
    } else if (state.state === "MOVING") {
      text = "STM32 正在运动";
      tone = "busy";
      fault = "等待运动结束";
    } else {
      text = state.state;
      tone = "wait";
      fault = state.fault;
    }
    if (state.stop_requested && !state.connected) {
      fault = "急停待确认 · " + fault;
    }
    if (labels[state.stage]) [text, tone] = labels[state.stage];
    renderEvents(state.events);
  }
  if (status.textContent !== text) status.textContent = text;
  status.dataset.tone = tone;
  const faultLabel = byId("fault");
  if (faultLabel.textContent !== fault) faultLabel.textContent = fault;
  renderControls();
}

async function poll() {
  const seq = ++latestRequest;
  try {
    const reply = await fetch("/api/state", { headers: pageHeader, signal: AbortSignal.timeout(1800) });
    if (!reply.ok) throw new Error("无法读取状态");
    const state = await reply.json();
    if (seq === latestRequest) render(state);
  } catch {
    if (seq === latestRequest) render(null);
  }
}

async function send(action, body = {}) {
  sending = action;
  renderControls();
  notice.hidden = true;
  ++latestRequest;
  try {
    const reply = await fetch("/api/" + action, {
      method: "POST",
      headers: { ...pageHeader, "Content-Type": "application/json" },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(2000),
    });
    const result = await reply.json();
    if (!reply.ok) throw new Error(result.error);
    if (sending === action) {
      ++latestRequest;
      render(result);
    }
  } catch (error) {
    if (sending === action) {
      notice.textContent = error.name === "TimeoutError" || error instanceof TypeError
        ? (action === "stop" ? "网页未收到急停请求应答，请现场确认。" : "请求结果未知，请查看状态和运行记录。")
        : error.message;
      notice.hidden = false;
    }
  } finally {
    if (sending === action) {
      sending = "";
      renderControls();
    }
  }
}

function preset(right, left) {
  form.elements.right.value = right;
  form.elements.left.value = left;
  renderControls();
}

form.addEventListener("input", renderControls);
form.addEventListener("submit", (event) => {
  event.preventDefault();
  if (!run.disabled && form.reportValidity()) void send("move", settings());
});
byId("expand").addEventListener("click", () => preset("cw", "ccw"));
byId("retract").addEventListener("click", () => preset("ccw", "cw"));
stop.addEventListener("click", () => void send("stop"));
clear.addEventListener("click", () => void send("clear"));

renderControls();
async function refresh() {
  await poll();
  window.setTimeout(refresh, 300);
}
void refresh();
