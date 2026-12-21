"use strict";
// Polls /api/v1/status every 2 s (works through Cloudflare quick tunnels,
// which do not support server-sent events). Data is rendered with
// textContent only.

const POLL_MS = 2000;
const COMMAND_POLL_MS = 1000;
const COMMAND_WATCH_MS = 90000;
const FINAL_STATES = new Set(["acked", "rejected", "expired", "failed"]);
const COMMAND_NAMES = { stop: "Stop in place", home: "Return to dock", start: "Start mowing" };
const STATE_WORDS = {
  pending: "waiting for the radio",
  sent: "sent over LoRa",
  acked: "confirmed by the robot",
  rejected: "refused by the robot",
  expired: "expired before it was confirmed",
  failed: "could not be sent",
};

const $ = (id) => document.getElementById(id);
let lastStatus = null;
let armed = null;
let armedTimer = 0;

function fmt(value, unit = "", digits = null) {
  if (value === null || value === undefined || value === "") return "unknown";
  if (typeof value === "number" && digits !== null) value = value.toFixed(digits);
  return unit ? `${value} ${unit}` : String(value);
}

function age(seconds) {
  if (seconds === null || seconds === undefined) return "never";
  if (seconds < 1.5) return "just now";
  if (seconds < 90) return `${Math.round(seconds)} s ago`;
  if (seconds < 5400) return `${Math.round(seconds / 60)} min ago`;
  return `${Math.round(seconds / 3600)} h ago`;
}

function facts(id, rows) {
  const list = $(id);
  const fragment = document.createDocumentFragment();
  for (const [label, value, tone] of rows) {
    const dt = document.createElement("dt");
    dt.textContent = label;
    const dd = document.createElement("dd");
    dd.textContent = value;
    if (tone) dd.className = `is-${tone}`;
    fragment.append(dt, dd);
  }
  list.replaceChildren(fragment);
}

// Why the LoRa service is not putting corrections on the air (health.lora_state).
const LORA_STATES = {
  not_polled_yet: "Waiting for the first answer from the LoRa radio service.",
  poll_stalled: "The LoRa radio service stopped answering its local API.",
  unreachable: "The LoRa radio service does not answer; is mowgli-lora-base running?",
  not_implemented: "The LoRa radio service is too old to report what it transmits.",
  nothing_sent_yet: "The LoRa radio service has not transmitted a correction yet; check the modem.",
  not_transmitting: "The LoRa radio service has transmitted nothing recently; check the modem and its log.",
};

function renderBand(status) {
  const band = $("band");
  const health = status.health;
  const rtcm = status.rtcm;
  let state = "fault";
  let headline = "The receiver is not connected";
  let sub = `Check the cable to the receiver. Source: ${status.gnss.source.source}.`;
  if (health.gnss_connected && !health.rtcm_fresh) {
    state = "warn";
    headline = "The receiver is connected but sends no corrections";
    sub = "It may still be starting or surveying its position, or RTCM output is not configured.";
  } else if (health.ok) {
    state = "ok";
    headline = "The base is sending corrections";
    sub = `${fmt(rtcm.bytes_per_s, "bytes/s", 0)} from the receiver; last frame on air ${age(health.lora_last_sent_age_s)}.`;
  } else if (health.gnss_ok) {
    state = "warn";
    headline = "Corrections are ready, but the radio is not transmitting them";
    sub = LORA_STATES[health.lora_state] || `Radio service: ${health.lora_state}.`;
  }
  band.dataset.state = state;
  $("headline").textContent = headline;
  $("subline").textContent = sub;
}

function renderGnss(gnss) {
  $("gnss-source").textContent = gnss.source.connected
    ? `Reading ${gnss.source.source}.`
    : `Not connected to ${gnss.source.source}. ${gnss.source.last_error || ""}`;
  const fix = gnss.fix;
  const svin = gnss.survey_in;
  const base = gnss.base_position;
  const rows = [];
  if (fix) {
    const tone = fix.quality >= 1 ? "ok" : "fault";
    rows.push(["Receiver fix", `${fmt(fix.quality_name)} (${age(gnss.fix_age_s)})`, tone]);
    rows.push(["Satellites used", fmt(fix.satellites_used)]);
  } else {
    rows.push(["Receiver fix", "no position messages", "warn"]);
  }
  rows.push(["Satellites in view", fmt(gnss.satellites_in_view)]);
  if (gnss.dop) rows.push(["Precision (PDOP / HDOP)", `${fmt(gnss.dop.pdop)} / ${fmt(gnss.dop.hdop)}`]);
  if (svin) {
    const text = svin.active
      ? `in progress, ${svin.duration_s} s, accuracy ${fmt(svin.mean_accuracy_m, "m", 2)}`
      : svin.valid ? `finished, accuracy ${fmt(svin.mean_accuracy_m, "m", 3)}` : "not running";
    rows.push(["Survey-in", text, svin.active ? "warn" : svin.valid ? "ok" : null]);
  }
  if (base) {
    rows.push(["Broadcast position", `${base.latitude.toFixed(7)}, ${base.longitude.toFixed(7)}`, "ok"]);
    rows.push(["Ellipsoidal height", fmt(base.ellipsoidal_height_m, "m", 3)]);
    rows.push(["Station id", `${base.station_id} (RTCM ${base.message_type}, ${age(base.age_s)})`]);
  } else {
    rows.push(["Broadcast position", "not received yet (RTCM 1005)", "warn"]);
  }
  if (fix && fix.latitude !== null) {
    rows.push(["Receiver's own position", `${fix.latitude.toFixed(7)}, ${fix.longitude.toFixed(7)}`]);
  }
  facts("gnss-facts", rows);
}

function renderRtcm(rtcm) {
  const out = rtcm.outputs;
  const rows = [
    ["Stream", `${fmt(rtcm.bytes_per_s, "bytes/s", 0)}, ${fmt(rtcm.frames_per_s, "messages/s", 1)}`],
    ["Last message", age(rtcm.last_frame_age_s), rtcm.last_frame_age_s !== null && rtcm.last_frame_age_s < 5 ? "ok" : "warn"],
  ];
  if (out.tcp) rows.push(["Radio service feed", `${out.tcp.clients} reader(s) on port ${out.tcp.port}`]);
  rows.push(["NTRIP caster", out.ntrip ? `${out.ntrip.clients} client(s) on port ${out.ntrip.port}` : "off"]);
  facts("rtcm-facts", rows);
  const body = document.querySelector("#rtcm-table tbody");
  const fragment = document.createDocumentFragment();
  for (const type of rtcm.types) {
    const tr = document.createElement("tr");
    if (type.not_recommended) tr.className = "is-odd";
    for (const value of [String(type.type), type.interval_s === null ? "–" : `${type.interval_s} s`, age(type.last_age_s), String(type.count)]) {
      const td = document.createElement("td");
      td.textContent = value;
      tr.append(td);
    }
    fragment.append(tr);
  }
  body.replaceChildren(fragment);
}

function yesNo(value) {
  return value === null || value === undefined ? ["unknown", null] : value ? ["yes", "ok"] : ["no", "fault"];
}

// Only a band O modem (with an airtime governor) reports a budget.
function airtimeRows(modem) {
  const budget = modem.airtime_budget_ms;
  if (budget === null || budget === undefined) return [];
  const used = modem.airtime_used_ms;
  const remaining = modem.airtime_remaining_ms;
  const warmup = modem.airtime_warmup_remaining_ms;
  const share = budget > 0 && typeof used === "number" ? ` (${Math.round((100 * used) / budget)} %)` : "";
  let tone = "ok";
  if (remaining === 0) tone = "fault";
  else if (typeof remaining === "number" && remaining < budget / 10) tone = "warn";
  const usedS = typeof used === "number" ? used / 1000 : null;
  const rows = [["Airtime, last hour", `${fmt(usedS, "s", 0)} of ${fmt(budget / 1000, "s", 0)}${share}`, tone]];
  if (typeof warmup === "number" && warmup > 0) {
    rows.push(["Waiting after a restart", `may transmit again in ${Math.ceil(warmup / 60000)} min`, "warn"]);
  }
  return rows;
}

function renderLora(lora) {
  const health = lora.health;
  const status = lora.status;
  if (!health.reachable) {
    $("lora-state").textContent = "The LoRa radio service is not running or not reachable on this computer.";
    facts("lora-facts", []);
    return;
  }
  $("lora-state").textContent = health.healthy ? "The LoRa radio service is running." : "The LoRa radio service reports a problem.";
  if (!status.available) {
    const rows = [["Details", status.reason === "not_implemented" ? "this radio service version does not report details" : "not available"]];
    const checks = (health.detail && health.detail.checks) || {};
    const labels = {
      modem_connected: "Modem connected",
      modem_radio_ready: "Radio ready",
      rtcm_source_connected: "Reading corrections from here",
    };
    for (const [key, label] of Object.entries(labels)) {
      if (key in checks) rows.push([label, ...yesNo(checks[key])]);
    }
    facts("lora-facts", rows);
    return;
  }
  facts("lora-facts", [
    ["Modem connected", ...yesNo(status.modem.connected)],
    ["Radio ready", ...yesNo(status.modem.radio_ready)],
    ["Radio profile", fmt(status.modem.profile_name || status.modem.profile_id)],
    ...airtimeRows(status.modem),
    ["Corrections sent", `${fmt(status.rtcm.frames_sent)} messages, ${fmt(status.rtcm.bytes_per_s, "bytes/s", 0)}`],
    ["Heard from robot", age(status.robot_link.last_rx_age_s)],
    ["Signal (RSSI / SNR)", `${fmt(status.robot_link.rssi_dbm, "dBm")} / ${fmt(status.robot_link.snr_db, "dB")}`],
  ]);
}

function renderRobot(status) {
  const robot = status.robot;
  if (!robot.available || !robot.telemetry) {
    $("robot-age").textContent = robot.reason === "not_implemented"
      ? "The radio service does not relay robot telemetry yet."
      : "No telemetry from the robot.";
    facts("robot-facts", []);
  } else {
    const t = robot.telemetry;
    $("robot-age").textContent = `Telemetry received ${age(robot.age_s)} over LoRa.`;
    const rows = [
      ["State", fmt(t.state)],
      ["Battery", t.battery_percent !== null ? `${t.battery_percent} %` : fmt(t.battery_mv, "mV")],
      ["GNSS", `${fmt(t.fix_type)}, ${fmt(t.satellites)} satellites`],
      ["Correction age", fmt(t.rtcm_age_ms, "ms")],
      ["Speed", fmt(t.speed_m_s, "m/s", 2)],
    ];
    if (t.latitude !== null && t.longitude !== null) rows.push(["Position", `${t.latitude.toFixed(7)}, ${t.longitude.toFixed(7)}`]);
    if (t.emergency) rows.push(["Emergency", String(t.emergency), "fault"]);
    facts("robot-facts", rows);
  }
  const enabled = status.server.commands_enabled;
  $("commands-state").textContent = enabled
    ? "Commands are enabled here. The radio service and the robot can still refuse them."
    : "Commands are turned off in this base station's configuration.";
  for (const button of document.querySelectorAll(".cmd")) button.disabled = !enabled;
}

function render(status) {
  lastStatus = status;
  renderBand(status);
  renderRobot(status);
  renderGnss(status.gnss);
  renderRtcm(status.rtcm);
  renderLora(status.lora);
  $("foot").textContent = `mowgli-base-station ${status.server.version}, up ${Math.round(status.server.uptime_s / 60)} min, via the ${status.server.listener} listener`;
}

async function poll() {
  try {
    const response = await fetch("/api/v1/status", { cache: "no-store", credentials: "same-origin" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    render(await response.json());
  } catch (error) {
    const band = $("band");
    band.dataset.state = "fault";
    $("headline").textContent = "The base station is not answering";
    $("subline").textContent = `Last attempt failed (${error.message}). Retrying every ${POLL_MS / 1000} s.`;
  } finally {
    setTimeout(poll, POLL_MS);
  }
}

// --- commands ------------------------------------------------------------
function historyItem(name) {
  const li = document.createElement("li");
  const what = document.createElement("p");
  what.className = "what";
  what.textContent = `${COMMAND_NAMES[name]}, ${new Date().toLocaleTimeString()}`;
  const steps = document.createElement("p");
  steps.className = "steps";
  li.append(what, steps);
  $("history").prepend(li);
  while ($("history").children.length > 6) $("history").lastChild.remove();
  return { li, steps, seen: [] };
}

function step(item, text, strong = false) {
  item.seen.push([text, strong]);
  const fragment = document.createDocumentFragment();
  item.seen.forEach(([part, bold], index) => {
    if (index) fragment.append(" then ");
    const node = bold ? document.createElement("b") : document.createElement("span");
    node.textContent = part;
    fragment.append(node);
  });
  item.steps.replaceChildren(fragment);
}

const ERRORS = {
  commands_disabled: "refused: commands are turned off",
  command_not_allowed: "refused: not an allowed command",
  too_many_commands: "not sent: wait a second between commands",
  lora_service_unreachable: "not sent: the radio service is not reachable",
  commands_not_available: "not sent: this radio service version cannot send commands",
  lora_command_token_rejected: "not sent: the radio service refused the command token (check lora.token_file)",
};

async function watch(item, id) {
  const deadline = Date.now() + COMMAND_WATCH_MS;
  let last = "pending";
  while (Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, COMMAND_POLL_MS));
    try {
      const response = await fetch(`/api/v1/robot/commands/${encodeURIComponent(id)}`, { cache: "no-store" });
      const body = await response.json();
      if (!response.ok) continue;
      if (body.state !== last) {
        last = body.state;
        const final = FINAL_STATES.has(body.state);
        step(item, STATE_WORDS[body.state] + (body.result ? ` (${body.result})` : ""), final);
        if (final) {
          item.li.dataset.final = body.state === "acked" ? "ok" : "bad";
          return;
        }
      }
    } catch (error) {
      // Keep watching: the page may have lost its connection briefly.
    }
  }
  step(item, "no final answer within 90 s; check the robot", true);
  item.li.dataset.final = "bad";
}

async function send(name) {
  const item = historyItem(name);
  step(item, "asking the radio service");
  try {
    const response = await fetch("/api/v1/robot/commands", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify({ command: name }),
    });
    const body = await response.json().catch(() => ({}));
    if (response.status === 202 && body.id) {
      step(item, STATE_WORDS[body.state] || body.state);
      watch(item, body.id);
      return;
    }
    step(item, ERRORS[body.error] || `not sent (${body.error || `HTTP ${response.status}`})`, true);
  } catch (error) {
    step(item, `not sent: ${error.message}`, true);
  }
  item.li.dataset.final = "bad";
}

function disarm() {
  if (armed) armed.setAttribute("aria-pressed", "false");
  armed = null;
  clearTimeout(armedTimer);
  $("confirm-hint").hidden = true;
}

document.addEventListener("click", (event) => {
  const button = event.target.closest(".cmd");
  if (!button || button.disabled) return;
  const name = button.dataset.command;
  // Stop goes out on the first tap; start and home need a second tap.
  if (name === "stop" || armed === button) {
    disarm();
    send(name);
    return;
  }
  disarm();
  armed = button;
  button.setAttribute("aria-pressed", "true");
  const hint = $("confirm-hint");
  hint.textContent = `Tap "${COMMAND_NAMES[name]}" again within 5 seconds to send it.`;
  hint.hidden = false;
  armedTimer = setTimeout(disarm, 5000);
});

poll();
