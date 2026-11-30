import {canStart, captureState, createLive, initNotebook} from "./notebook.js";

const byId = id => document.getElementById(id);
const settings = byId("settings"), device = byId("device"), history = byId("history");
const wsUrl = path => (location.protocol === "https:" ? "wss://" : "ws://") + location.host + path;
const labels = {
  loading: "准备中", idle: "就绪", starting: "连接中", recording: "收听中",
  draining: "正在整理最后一句", paused: "已暂停", ended: "已结束", error: "已中断"
};
let state = "loading", devices = [], microphones = [], session = null, previous = [], current = [];
let partialEn = "", partialZh = "", captured = 0, lastCaptured = 0, desiredEnd = "ended";
let lessonDate = new Date(), noticeIsError = false, notebook = null;

function notify(message = "", error = false) {
  byId("notice").textContent = message;
  byId("notice").classList.toggle("error", error);
  noticeIsError = error;
}
function setState(next) {
  state = next;
  document.body.dataset.state = next;
  byId("status").textContent = labels[next];
  const busy = ["starting", "recording", "draining"].includes(next);
  settings.disabled = busy;
  byId("start").hidden = busy;
  byId("start").disabled = state === "loading" || !device.value;
  byId("start").textContent = next === "paused" ? "继续收听" : next === "ended" || next === "error" ? "开始新课" : "开始收听";
  byId("pause").hidden = next !== "recording";
  byId("checkpoint").hidden = next !== "recording";
  byId("stop").hidden = !["recording", "paused"].includes(next);
  byId("exit").disabled = busy || next === "loading" || next === "paused";
  captureState(next);
}
const mode = () => document.querySelector("input[name=mode]:checked").value;
function pickDevices() {
  const items = mode() === "mic" ? microphones : devices.filter(d => d.mode === "playback");
  const old = device.value;
  device.replaceChildren(...items.map(d => new Option(d.name + (d.default ? "（默认）" : ""), String(d.id))));
  if (mode() === "playback" && navigator.mediaDevices?.getDisplayMedia)
    device.add(new Option("仅共享课程标签页", "tab"));
  const preferred = items.find(d => d.default) || items[0];
  if ([...device.options].some(o => o.value === old)) device.value = old;
  else if (preferred) device.value = String(preferred.id);
  if (!device.length) device.add(new Option("未找到可用的声音设备", ""));
  setState(state);
}
async function refreshDevices() {
  if (navigator.mediaDevices?.getUserMedia) {
    microphones = [{id: "mic:default", name: "系统默认麦克风", default: true}];
    try {
      const list = await navigator.mediaDevices.enumerateDevices();
      for (const d of list) {
        if (d.kind === "audioinput" && d.label && !["", "default", "communications"].includes(d.deviceId))
          microphones.push({id: "mic:" + d.deviceId, name: d.label});
      }
    } catch { /* The default input can still request permission when Start is clicked. */ }
  }
  try {
    const response = await fetch("/classroom-api/devices");
    if (!response.ok) throw new Error("无法读取声音设备。");
    const data = await response.json();
    devices = data.devices;
    notify(data.error || "", Boolean(data.error));
  } catch (err) { devices = []; notify(err.message, true); }
  pickDevices();
  if (state === "loading") setState("idle");
}
function timeSeconds(value) {
  if (typeof value === "number") return value;
  return String(value || "0").split(":").reduce((v, p) => v * 60 + (Number(p) || 0), 0);
}
function timeLabel(seconds) {
  const n = Math.max(0, Math.floor(seconds));
  const pair = v => String(v).padStart(2, "0");
  return (n >= 3600 ? pair(Math.floor(n / 3600)) + ":" : "") + pair(Math.floor(n / 60) % 60) + ":" + pair(n % 60);
}
function render() {
  const rows = previous.concat(current);
  const last = rows.at(-1);
  const draft = Boolean(partialZh || partialEn);
  byId("active-zh").textContent = partialZh || last?.zh || (state === "recording" ? "正在听…" : state === "ended" ? "本节课已结束" : "等待开始收听");
  byId("active-time").textContent = partialZh ? "正在翻译" : last ? timeLabel(last.start) : "";
  const english = partialZh || !last?.zh ? (partialEn || last?.en || "") : last.en;
  byId("active-en").textContent = english;
  byId("active-en").hidden = !byId("english").checked || !english;
  if (!last && draft && !partialZh) byId("active-zh").textContent = "正在翻译…";
  byId("empty").hidden = Boolean(rows.length);
  byId("export").disabled = !rows.length;
  while (history.children.length > rows.length) history.lastElementChild.remove();
  rows.forEach((row, i) => {
    let li = history.children[i];
    const key = [row.start, row.end, row.en, row.zh].join("|");
    if (li?.dataset.key === key) return;
    if (!li) { li = document.createElement("li"); history.append(li); }
    li.dataset.key = key;
    const stamp = document.createElement("time"), group = document.createElement("div");
    const zh = document.createElement("p"), en = document.createElement("p");
    stamp.className = "stamp"; stamp.textContent = timeLabel(row.start);
    zh.className = "zh"; zh.textContent = row.zh || "等待译文";
    en.className = "original"; en.lang = "en"; en.textContent = row.en;
    group.append(zh, en); li.replaceChildren(stamp, group);
  });
}
function sendAudio(s, buffer) {
  if (session !== s || s.eof || s.asr?.readyState !== WebSocket.OPEN || !buffer.byteLength) return;
  if (s.asr.bufferedAmount > 960000) { fail(s, "本地服务接收音频过慢，已停止收音。"); return; }
  s.asr.send(buffer);
  notebook?.audio(buffer);
  const pcm = new Int16Array(buffer);
  let sum = 0;
  for (const sample of pcm) sum += (sample / 32768) ** 2;
  byId("level").value = Math.min(1, 4 * Math.sqrt(sum / pcm.length));
  captured += pcm.length / 16000;
  byId("clock").textContent = timeLabel(captured);
}
function finishInput(s) {
  if (s.eof) return;
  s.eof = true;
  if (s.asr?.readyState === WebSocket.OPEN) s.asr.send(new ArrayBuffer(0));
}
function beginRecording(s) {
  if (!s.resume) {
    previous = []; current = []; captured = 0; lastCaptured = 0; lessonDate = new Date();
    byId("clock").textContent = "00:00";
  }
  s.began = true; setState("recording"); render();
}
function clean(s) {
  s.native?.close();
  s.asr?.close();
  s.stream?.getTracks().forEach(t => t.stop());
  if (s.context && s.context.state !== "closed") s.context.close().catch(() => {});
  byId("level").value = 0;
}
function finish(s, next) {
  if (session !== s) return;
  session = null;
  clean(s);
  previous.push(...current);
  current = []; partialEn = ""; partialZh = ""; lastCaptured = captured;
  if (notebook && next !== "paused") notebook.advance(previous, true);
  setState(next); render();
}
function fail(s, message) {
  if (session !== s) return;
  notify(message, true); finish(s, "error");
}
function stop(next) {
  if (state === "paused") { notebook?.advance(previous, true); setState("ended"); render(); return; }
  if (state !== "recording" || !session) return;
  const s = session;
  desiredEnd = next; setState("draining");
  if (s.native?.readyState === WebSocket.OPEN) s.native.send("stop");
  else if (s.flushTab) s.flushTab();
  else finishInput(s);
}
function startNative(s) {
  const query = new URLSearchParams({mode: mode(), device: device.value});
  const input = s.native = new WebSocket(wsUrl("/classroom-api/input?" + query));
  input.binaryType = "arraybuffer";
  input.onmessage = event => {
    if (session !== s) return;
    if (typeof event.data !== "string") { sendAudio(s, event.data); return; }
    const data = JSON.parse(event.data);
    if (data.type === "ready") beginRecording(s);
    if (data.type === "ended") finishInput(s);
    if (data.type === "error") {
      notify(data.message, true); desiredEnd = "error"; setState("draining"); finishInput(s);
    }
  };
  input.onclose = () => {
    if (session === s && !s.eof) {
      notify("录音设备连接中断，正在保存已识别内容。", true);
      desiredEnd = "error"; setState("draining"); finishInput(s);
    }
  };
}
async function startBrowserAudio(s) {
  const context = s.context = new AudioContext({sampleRate: 16000});
  await context.audioWorklet.addModule("/classroom-api/pcm.js");
  if (session !== s) return;
  const node = new AudioWorkletNode(context, "pcm-forwarder", {channelCount: 1, channelCountMode: "explicit"});
  const source = context.createMediaStreamSource(new MediaStream(s.stream.getAudioTracks()));
  const mute = context.createGain(); mute.gain.value = 0;
  let samples = [];
  function flush() {
    const pcm = Int16Array.from(samples, x => Math.max(-32768, Math.min(32767, Math.round(x * 32768))));
    samples = []; sendAudio(s, pcm.buffer);
  }
  node.port.onmessage = event => {
    if (s.eof || session !== s) return;
    for (const x of event.data) samples.push(x);
    if (samples.length >= 1600) flush();
  };
  source.connect(node).connect(mute).connect(context.destination);
  s.flushTab = () => { source.disconnect(); flush(); finishInput(s); cleanTab(); };
  const cleanTab = () => s.stream.getTracks().forEach(t => t.stop());
  const onEnd = () => { if (session === s) stop("paused"); };
  s.stream.getTracks().forEach(t => t.addEventListener("ended", onEnd, {once: true}));
  await context.resume();
  if (session === s) beginRecording(s);
}
async function start() {
  if (!canStart()) { notify("请等待当前课堂保存完成。"); return; }
  const resume = state === "paused";
  if (!resume) notebook = null;
  const s = session = {eof: false, resume, base: resume ? lastCaptured : 0};
  desiredEnd = "ended"; notify(); setState("starting");
  try {
    if (mode() === "mic") {
      const id = device.value.slice(4);
      const options = {echoCancellation: true, noiseSuppression: true};
      if (id !== "default") options.deviceId = {exact: id};
      s.stream = await navigator.mediaDevices.getUserMedia({video: false, audio: options});
    } else if (device.value === "tab") {
      s.stream = await navigator.mediaDevices.getDisplayMedia({video: true, audio: {suppressLocalAudioPlayback: false}, preferCurrentTab: false});
      if (!s.stream.getAudioTracks().length) throw new Error("请选择课程标签页，并勾选「共享标签页音频」。");
    }
    if (!resume) notebook = await createLive();
    const query = new URLSearchParams({language: "en", course: byId("course").value});
    const asr = s.asr = new WebSocket(wsUrl("/asr?" + query));
    asr.onmessage = async event => {
      if (session !== s) return;
      try {
        const msg = JSON.parse(event.data);
        if (msg.type === "config") {
          if (s.stream) await startBrowserAudio(s); else startNative(s);
        } else if (msg.type === "ready_to_stop") {
          finish(s, desiredEnd);
        } else if (msg.type === "error" || msg.status === "error") {
          fail(s, msg.error || "语音识别中断。");
        } else if (s.began && Array.isArray(msg.lines)) {
          current = msg.lines.filter(x => x.speaker !== -2 && (x.text || x.translation)).map(x => ({
            start: s.base + timeSeconds(x.start), end: s.base + timeSeconds(x.end),
            en: (x.text || "").trim(), zh: (x.translation || "").trim()
          }));
          notebook?.advance(previous.concat(current));
          partialEn = msg.buffer_transcription || "";
          partialZh = msg.buffer_translation || "";
          if (msg.translation_error) notify("翻译暂时中断：" + msg.translation_error, true);
          else if (noticeIsError && state === "recording") notify();
          render();
        }
      } catch (err) { fail(s, err.message); }
    };
    asr.onclose = () => { if (session === s) fail(s, "字幕服务已断开，可导出已经收到的记录。"); };
    asr.onerror = () => fail(s, "连接字幕服务失败，请检查本机启动窗口。");
  } catch (err) {
    if (err.name === "NotAllowedError") {
      session = null; clean(s); setState(resume ? "paused" : previous.length ? "ended" : "idle");
      notify(mode() === "mic" ? "浏览器未获得麦克风权限。请在地址栏允许麦克风后重试。" : "已取消共享。");
    } else fail(s, err.message);
  }
}
function srtTime(value) {
  const ms = Math.max(0, Math.round(value * 1000));
  const clock = timeLabel(ms / 1000);
  return (clock.length === 5 ? "00:" : "") + clock + "," + String(ms % 1000).padStart(3, "0");
}
byId("export").onclick = () => {
  const rows = previous.concat(current);
  const text = rows.map((r, i) => [i + 1, srtTime(r.start) + " --> " + srtTime(Math.max(r.end, r.start + .1)), r.zh, r.en].filter(Boolean).join("\r\n")).join("\r\n\r\n");
  const url = URL.createObjectURL(new Blob(["\ufeff" + text + "\r\n"], {type: "application/x-subrip;charset=utf-8"}));
  const link = document.createElement("a"); link.href = url;
  link.download = "课堂字幕-" + lessonDate.toLocaleDateString("sv-SE") + ".srt";
  link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000);
};
byId("english").onchange = () => { document.body.classList.toggle("bilingual", byId("english").checked); render(); };
document.querySelectorAll("input[name=mode]").forEach(el => el.addEventListener("change", pickDevices));
byId("refresh").onclick = refreshDevices;
byId("start").onclick = start;
byId("stop").onclick = () => stop("ended");
byId("pause").onclick = () => stop("paused");
byId("checkpoint").onclick = () => {
  if (!notebook) return;
  notebook.manual = true;
  notebook.advance(previous.concat(current));
  notify(notebook.manual ? "收到下一句完整原话后会生成小结。" : "正在后台整理刚才这段课。");
};
byId("exit").onclick = async () => {
  try {
    const result = await fetch("/classroom-api/exit", {method: "POST"});
    if (!result.ok) throw new Error(result.status === 409 ? "请先结束收听，并等待笔记整理完成。" : "本机服务未响应。");
    settings.disabled = true; byId("start").disabled = true; byId("exit").disabled = true;
    byId("status").textContent = "服务已退出";
    notify("可继续导出本页字幕。再次收听时双击启动脚本。");
  } catch (err) { notify(err.message, true); }
};
window.addEventListener("pagehide", () => { if (session) clean(session); });
initNotebook(notify);
refreshDevices();
