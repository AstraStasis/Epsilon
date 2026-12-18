"use strict";
// Epsilon phone client: WebSocket to the PC bridge, push-to-talk / hands-free mic, reply playback.
const $ = (id) => document.getElementById(id);
const app = $("app");
const TOKEN_KEY = "epsilon-token";
const MODES = { awake: "Awake", loading: "Waking up…", standby: "Standby", stopping: "Going to standby…" };

let socket = null;
let retry = 0;
let micContext = null, micStream = null, micNode = null;
let playContext = null, playTime = 0, playTurn = -1;
const playing = new Set();
const flushed = [];
let pttDown = false, handsfree = false;

// ------------------------------------------------------------------ connection
function readToken() {
  const match = location.hash.match(/token=([A-Za-z0-9_-]{20,})/);
  if (match) {
    localStorage.setItem(TOKEN_KEY, match[1]);
    history.replaceState(null, "", location.pathname);  // never leave the token in the address bar
  }
  return localStorage.getItem(TOKEN_KEY);
}

// Heartbeat: a socket can look OPEN while the path to the PC is dead (radio dozed, network switched). Ping every
// 20 s; if a ping goes unanswered for 15 s, drop the socket and reconnect. Only an unanswered ping counts, so a
// throttled background timer never causes a false reconnect.
const PING_MS = 20000, PONG_GRACE_MS = 15000;
let pingSentAt = 0, lastClose = null;

function dropDeadSocket() {
  const dead = socket;
  socket = null;
  pingSentAt = 0;
  lastClose = 4408;  // reported to the PC on the next auth: "no pong"
  if (dead) {
    dead.onclose = null;
    try { dead.close(); } catch (e) { /* already closing */ }
  }
  setStatus("Reconnecting…");
  reconnectNow();
}

function ping() {
  pingSentAt = Date.now();
  socket.send(JSON.stringify({ type: "ping" }));
  return pingSentAt;
}

function heartbeat() {
  if (!socket || socket.readyState !== WebSocket.OPEN) return;
  if (!pingSentAt) ping();
  else if (Date.now() - pingSentAt > PONG_GRACE_MS) dropDeadSocket();
}
setInterval(heartbeat, PING_MS / 2);

// Back in the app after the screen was off: a fresh ping must be answered within 4 s, so a request typed right
// away isn't sent into a dead socket.
function probe() {
  if (!socket || socket.readyState !== WebSocket.OPEN) return;
  const ws = socket, sent = ping();
  setTimeout(() => { if (socket === ws && pingSentAt === sent) dropDeadSocket(); }, 4000);
}

function connect() {
  const token = readToken();
  if (!token) return showPair("");
  const ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws");
  socket = ws;
  pingSentAt = 0;
  ws.binaryType = "arraybuffer";
  ws.onopen = () => ws.send(JSON.stringify(lastClose ? { type: "auth", token, last_close: lastClose } : { type: "auth", token }));
  ws.onmessage = (event) => {
    pingSentAt = 0;  // anything from the PC proves the connection is alive
    return typeof event.data === "string" ? onMessage(JSON.parse(event.data)) : onAudio(event.data);
  };
  ws.onclose = (event) => {
    if (socket !== ws) return;  // an older socket we already replaced
    socket = null;
    lastClose = event.code;
    app.dataset.mode = "offline";
    if (event.code === 4401) {
      localStorage.removeItem(TOKEN_KEY);
      return showPair("That pairing isn't valid any more. Pair again.");
    }
    if (event.code === 4000) return setStatus("Opened somewhere else");
    setStatus("Reconnecting…");
    reconnectTimer = setTimeout(connect, Math.min(10000, 500 * 2 ** retry++));
  };
}

// Typed requests and buttons pressed while the connection drops (screen off, network switch) are held briefly
// and sent once the PC answers again, instead of being lost.
const outbox = [];
const OUTBOX_MS = 20000;

function send(message, hold = false) {
  if (socket && socket.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify(message));
    return true;
  }
  if (hold) {
    outbox.push({ message, at: Date.now() });
    setStatus("Sending when reconnected…");
    reconnectNow();
    return true;
  }
  setStatus("Not connected");
  return false;
}

function flushOutbox() {
  while (outbox.length) {
    const { message, at } = outbox.shift();
    if (Date.now() - at < OUTBOX_MS) send(message);
  }
}

let reconnectTimer = null;
function reconnectNow() {
  if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) return;
  clearTimeout(reconnectTimer);
  retry = 0;
  connect();
}

function setStatus(text) { $("status").textContent = text; }
function setMode(mode) { app.dataset.mode = mode; setStatus(MODES[mode] || mode); }

function onMessage(m) {
  switch (m.type) {
    case "hello": retry = 0; lastClose = null; app.dataset.state = m.state; setMode(m.mode); $("sink").value = m.sink; flushOutbox(); break;
    case "pong": break;
    case "state": app.dataset.state = m.state; break;
    case "mode": setMode(m.mode); break;
    case "volume": app.style.setProperty("--level", Math.min(1, m.value / 2000).toFixed(3)); break;  // PC orb scale: ~1000 = speech
    case "transcript": $("transcript").textContent = "“" + m.text + "”"; break;
    case "sink": $("sink").value = m.mode; break;
    case "screenshot": $("shotimg").src = "data:image/jpeg;base64," + m.jpeg; $("shot").showModal(); break;
    case "drop": if (m.text) $("transcript").textContent = "Dropped from PC: " + m.text; break;
    case "alert": if (m.message) { setStatus("Alert"); $("transcript").textContent = m.message; } break;
    case "pause": if (playContext) playContext.suspend(); break;
    case "resume": if (playContext) playContext.resume(); break;
    case "flush": stopPlayback(m.turn); break;
  }
}

// ------------------------------------------------------------------ playback (24 kHz int16 from the PC)
function unlockAudio() {
  if (!playContext) playContext = new (window.AudioContext || window.webkitAudioContext)();
  if (playContext.state === "suspended") playContext.resume();
}

function onAudio(buffer) {
  const header = new DataView(buffer, 0, 8);
  const turn = header.getUint32(0, true), rate = header.getUint32(4, true);
  if (flushed.includes(turn)) return;
  unlockAudio();
  const pcm = new Int16Array(buffer, 8);
  const audio = playContext.createBuffer(1, pcm.length, rate);
  const channel = audio.getChannelData(0);
  let energy = 0;
  for (let i = 0; i < pcm.length; i++) { channel[i] = pcm[i] / 32768; energy += channel[i] * channel[i]; }
  const source = playContext.createBufferSource();
  source.buffer = audio;
  source.connect(playContext.destination);
  const now = playContext.currentTime;
  if (turn !== playTurn || playTime < now) { playTime = Math.max(playTime, now + 0.05); playTurn = turn; }
  source.start(playTime);
  playTime += audio.duration;
  playing.add(source);
  source.onended = () => playing.delete(source);
  app.style.setProperty("--level", Math.min(1, Math.sqrt(energy / Math.max(1, pcm.length)) * 6).toFixed(3));
}

function stopPlayback(turn) {
  flushed.push(turn);
  if (flushed.length > 20) flushed.shift();
  for (const source of playing) { try { source.stop(); } catch (e) { /* already ended */ } }
  playing.clear();
  playTime = 0;
  if (playContext && playContext.state === "suspended") playContext.resume();
}

// ------------------------------------------------------------------ microphone (16 kHz int16 to the PC)
async function startMic() {
  if (micContext) return true;
  if (!window.isSecureContext || !navigator.mediaDevices) {
    setStatus("Mic needs HTTPS: run main.py --pair on the PC");
    return false;
  }
  try {
    micStream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 } });
    micContext = new AudioContext();
    await micContext.audioWorklet.addModule("worklet.js");
    micNode = new AudioWorkletNode(micContext, "downsampler");
    micNode.port.onmessage = (event) => {
      if ((pttDown || handsfree) && socket && socket.readyState === WebSocket.OPEN) socket.send(event.data);
    };
    const mute = micContext.createGain();
    mute.gain.value = 0;  // keeps the worklet running without playing the mic back
    micContext.createMediaStreamSource(micStream).connect(micNode);
    micNode.connect(mute).connect(micContext.destination);
    return true;
  } catch (error) {
    stopMic();
    setStatus("Microphone unavailable: " + error.name);
    return false;
  }
}

function stopMic() {
  if (micStream) micStream.getTracks().forEach((track) => track.stop());
  if (micContext) micContext.close();
  micStream = micContext = micNode = null;
}

async function pttStart(event) {
  event.preventDefault();
  if (pttDown) return;
  unlockAudio();
  pttDown = true;
  $("ptt").classList.add("down");
  if (!(await startMic())) return pttEnd();
  send({ type: "ptt", down: true });
}

function pttEnd() {
  if (!pttDown) return;
  pttDown = false;
  $("ptt").classList.remove("down");
  send({ type: "ptt", down: false });
}

// ------------------------------------------------------------------ pairing
function showPair(message) {
  $("pairerror").textContent = message || "";
  if (!$("pair").open) $("pair").showModal();
}

$("pairform").addEventListener("submit", async (event) => {
  event.preventDefault();
  const code = $("code").value.replace(/\D/g, "");
  $("pairbutton").disabled = true;
  try {
    const response = await fetch("pair", { method: "POST", headers: { "Content-Type": "application/json" },
                                           body: JSON.stringify({ code }) });
    const data = await response.json();
    if (!response.ok || !data.token) throw new Error(data.error || "That code didn't work.");
    localStorage.setItem(TOKEN_KEY, data.token);
    $("pair").close();
    connect();
  } catch (error) {
    $("pairerror").textContent = error.message;
  } finally {
    $("pairbutton").disabled = false;
  }
});

// ------------------------------------------------------------------ controls
$("ask").addEventListener("submit", (event) => {
  event.preventDefault();
  const text = $("text").value.trim();
  unlockAudio();
  if (text && send({ type: "text", text }, true)) $("text").value = "";
});

document.querySelectorAll("[data-action]").forEach((button) => button.addEventListener("click", () => {
  unlockAudio();
  send({ type: "control", action: button.dataset.action }, true);
}));

$("sink").addEventListener("change", () => send({ type: "sink", mode: $("sink").value }));

$("handsfree").addEventListener("change", async () => {
  unlockAudio();
  handsfree = $("handsfree").checked && (await startMic());
  $("handsfree").checked = handsfree;
  send({ type: "handsfree", on: handsfree });
});

const ptt = $("ptt");
ptt.addEventListener("pointerdown", pttStart);
["pointerup", "pointercancel", "pointerleave"].forEach((name) => ptt.addEventListener(name, pttEnd));
ptt.addEventListener("contextmenu", (event) => event.preventDefault());

document.addEventListener("visibilitychange", () => {
  if (document.hidden && !handsfree) { pttEnd(); stopMic(); }  // release the microphone in the background
  if (!document.hidden) {
    reconnectNow();  // back in the app: don't wait out the reconnect back-off
    probe();         // and check quickly that an "open" socket still reaches the PC
  }
});
window.addEventListener("online", reconnectNow);

// ------------------------------------------------------------------ rear camera (Phase 13) & instant drop (Phase 15)
let camStream = null;
function stopCamera() {
  if (camStream) { camStream.getTracks().forEach((t) => t.stop()); camStream = null; }
  $("camVideo").srcObject = null;
}

$("camBtn").addEventListener("click", async () => {
  if (!window.isSecureContext || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    setStatus("Camera needs HTTPS");
    return;
  }
  try {
    camStream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: { ideal: "environment" }, width: { ideal: 1280 } } });
    $("camVideo").srcObject = camStream;
    $("camDialog").showModal();
  } catch (err) {
    setStatus("Camera unavailable: " + err.name);
  }
});

$("camSnap").addEventListener("click", () => {
  const video = $("camVideo");
  if (!video.videoWidth || !video.videoHeight) return;
  const canvas = document.createElement("canvas");
  const scale = Math.min(1, 960 / video.videoWidth);
  canvas.width = Math.round(video.videoWidth * scale);
  canvas.height = Math.round(video.videoHeight * scale);
  canvas.getContext("2d").drawImage(video, 0, 0, canvas.width, canvas.height);
  const jpeg = canvas.toDataURL("image/jpeg", 0.8).split(",")[1] || "";
  const question = ($("text").value || "").trim() || "What am I showing you on my phone camera?";
  if (jpeg && send({ type: "camera_frame", jpeg, question }, true)) {
    setStatus("Sent camera frame");
    $("camDialog").close();
  }
});

$("camClose").addEventListener("click", stopCamera);
$("camDialog").addEventListener("close", stopCamera);

$("dropBtn").addEventListener("click", () => $("dropFile").click());
$("dropFile").addEventListener("change", () => {
  const file = $("dropFile").files && $("dropFile").files[0];
  if (!file) return;
  if (file.size > 10 * 1024 * 1024) { setStatus("File over 10 MB limit"); return; }
  const reader = new FileReader();
  reader.onload = () => {
    const b64 = String(reader.result || "").split(",")[1] || "";
    if (b64 && send({ type: "drop", kind: "file", name: file.name, data_b64: b64 }, true)) {
      setStatus("Sent " + file.name + " to PC");
    }
    $("dropFile").value = "";
  };
  reader.readAsDataURL(file);
});

if ("serviceWorker" in navigator && window.isSecureContext) navigator.serviceWorker.register("sw.js").catch(() => {});
connect();
