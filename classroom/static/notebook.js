const el = id => document.getElementById(id);
const api = "/classroom-api/lessons";
const allowed = {audio: ".mp3,.m4a,.wav,.mp4", text: ".srt,.vtt,.txt"};
const stateText = {listening: "收听中", processing: "正在整理双语稿和笔记", done: "已完成", error: "整理中断"};
const sourceText = {audio: "导入录音", text: "导入逐字稿", live: "实时课堂"};
let view = "live", selected = "", snapshot = null, focused = "", drawKey = "", fetching = false, uploading = false;
let busy = false, gptAvailable = false, showNotice = () => {};
let pendingSave = null;

function node(tag, text, cls) {
  const n = document.createElement(tag);
  n.textContent = text;
  if (cls) n.className = cls;
  return n;
}
async function call(path, options) {
  const res = await fetch(path, options);
  if (!res.ok) {
    const error = await res.json().catch(() => ({}));
    throw new Error(typeof error.detail === "string" ? error.detail : "课堂服务未能处理请求。");
  }
  return res.json();
}
function stamp(s) {
  if (s == null) return "";
  const t = Math.max(0, Math.floor(s));
  return (t >= 3600 ? Math.floor(t / 3600) + ":" : "") +
    [Math.floor(t / 60) % 60, t % 60].map(i => String(i).padStart(2, "0")).join(":");
}
const label = r => r.start == null ? "第 " + r.paragraph + " 段" : stamp(r.start);
const pageHash = (id, src) => id ? "#lesson=" + id + (src ? "&source=" + src : "") : "";

function switchView(v) {
  view = v;
  el("capture-settings").hidden = v !== "live";
  el("capture").hidden = v !== "live";
  el("capture-history").hidden = v !== "live";
  el("importer").hidden = !allowed[v];
  document.querySelectorAll("[data-view]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.view === v)));
  if (allowed[v]) {
    const a = v === "audio";
    el("import-title").textContent = a ? "导入录音" : "导入已有逐字稿";
    el("file-formats").textContent = a ? "拖入 MP3、M4A、WAV 或 MP4" : "拖入 SRT、VTT 或 TXT";
    el("import-description").textContent = a ? "整段处理后，可以从中文要点回听老师的原话。" : "字幕沿用原时间；纯文本按原文段落定位。";
    el("lesson-file").accept = allowed[v];
  }
}
function selectLesson(id, source = "") {
  selected = id; focused = source; snapshot = null; drawKey = "";
  el("library").value = id;
  el("notebook").hidden = !id;
  el("source-detail").hidden = true;
  const player = el("player");
  player.pause(); player.removeAttribute("src"); player.load(); player.hidden = true;
  window.history.replaceState(null, "", location.pathname + pageHash(id, source));
  if (id) poll();
}
async function refreshList() {
  const data = await call(api);
  gptAvailable = data.gpt_available;
  el("library").replaceChildren(new Option("选择已保存的课堂", ""),
    ...data.lessons.map(d => new Option(d.title + " · " + stateText[d.state], d.id)));
  el("library").value = selected;
  engineInfo();
}
function engineInfo() {
  el("engine-info").hidden = el("engine").value !== "gpt";
  el("engine-info").textContent = "仅将生成笔记所需的文字发送至 OpenAI。API 单独计费。" +
    (gptAvailable ? "" : "使用前请在本机设置 OPENAI_API_KEY 并重启服务。");
}
function sources(doc) {
  return new Map(doc.sections.flatMap(s => s.evidence.map(e => [e.id, e])));
}
function seek(seconds, play) {
  if (!snapshot?.has_audio || seconds == null) return;
  const p = el("player");
  p.currentTime = seconds;
  if (play) p.play().catch(() => {});
}
function focusSource(id, play = true) {
  const e = snapshot && sources(snapshot).get(id);
  if (!e) return;
  focused = id;
  const box = el("source-detail");
  box.replaceChildren(node("strong", (e.start == null ? label(e) : label(e) + " – " + stamp(e.end)) + " · 原句"),
    node("p", e.text));
  if (e.flags.length) {
    box.append(node("p", "待核对 · " + e.flags.join("、"), "flag"));
    if (e.alternative?.length) box.append(node("p", "两次用词不同，字幕中为 “" + e.alternative.join("”、 “") + "”。"));
    const rows = snapshot.rows.filter(r => e.start != null && r.end > e.start && r.start < e.end);
    if (rows.length) box.append(node("p", "字幕识别　" + rows.map(r => r.en).join(" ")));
  }
  box.hidden = false;
  el("transcript").open = true;
  el("review-rows").querySelector(".selected")?.classList.remove("selected");
  const row = el("row-" + e.row);
  row?.classList.add("selected");
  seek(e.start, play);
  box.focus({preventScroll: true});
  (e.start == null && row ? row : box).scrollIntoView({block: "center"});
  window.history.replaceState(null, "", location.pathname + pageHash(selected, id));
}
function pointList(title, points, evidence) {
  const block = document.createElement("section");
  block.append(node("h3", title));
  const list = document.createElement("ul");
  for (const p of points) {
    const li = document.createElement("li");
    const claim = node("button", p.text, "claim");
    claim.onclick = () => focusSource(p.refs[0]); li.append(claim);
    for (const id of p.refs) {
      const e = evidence.get(id);
      if (!e) continue;
      const b = node("button", label(e), "cite");
      b.dataset.source = id; b.title = e.text;
      b.onclick = () => focusSource(id); li.append(b);
    }
    if (p.refs.some(id => evidence.get(id)?.flags.length)) li.append(node("span", "待核对", "flag"));
    list.append(li);
  }
  block.append(list);
  return block;
}
function draw(doc) {
  const wasDone = snapshot?.state === "done";
  snapshot = doc;
  const signature = JSON.stringify([doc.state, doc.error, doc.rows.length, doc.has_audio, doc.overview,
    doc.sections.map(s => [s.state, s.points.length])]);
  if (signature === drawKey) return;
  drawKey = signature;
  el("notebook").hidden = false;
  el("lesson-title").textContent = doc.title;
  el("provenance").textContent = sourceText[doc.kind] + " · " + (doc.engine === "local" ? "本机 Qwen3 8B" : "GPT");
  el("note-status").textContent = doc.error || (doc.state === "done" && !doc.overview.length ?
    "整理完成，未提取到可引用的课堂要点。" : stateText[doc.state] +
    (doc.sections.length ? " · 小结 " + doc.sections.filter(s => s.state === "done").length + "/" + doc.sections.length : ""));
  el("retry-notes").hidden = doc.state !== "error";
  el("notes-export").hidden = !doc.sections.some(s => s.points.length);
  el("subs-export").hidden = !doc.rows.length;
  el("notes-export").href = api + "/" + doc.id + "/export/notes";
  el("subs-export").href = api + "/" + doc.id + "/export/subtitles";
  const player = el("player");
  if (doc.has_audio && player.hidden) { player.src = api + "/" + doc.id + "/audio"; player.hidden = false; }
  const evidence = sources(doc), blocks = [];
  if (doc.overview.length) blocks.push(pointList(doc.sections.length === 1 ? "课堂小结" : "整堂课总览", doc.overview, evidence));
  for (const s of doc.sections) {
    if (s.points.length && !(doc.sections.length === 1 && doc.overview.length))
      blocks.push(pointList("小结 " + s.number + (s.start != null && doc.rows[0]?.start != null ?
        " · " + stamp(s.start) + " – " + stamp(s.end) : ""), s.points, evidence));
  }
  el("notes").replaceChildren(...blocks);
  const rows = doc.rows.map(r => {
    const li = document.createElement("li"); li.id = "row-" + r.id;
    const t = node(doc.has_audio ? "button" : "span", label(r), doc.has_audio ? "row-seek" : "stamp");
    if (doc.has_audio) t.onclick = () => seek(r.start, true);
    li.append(t, node("p", r.zh), node("p", r.en, "en")); return li;
  });
  el("review-rows").replaceChildren(...rows);
  if (focused && evidence.has(focused) && el("source-detail").hidden) focusSource(focused, false);
  if (!wasDone && doc.state === "done") refreshList().catch(() => {});
}
async function poll() {
  if (fetching || !selected) return;
  const id = selected; fetching = true;
  try { const doc = await call(api + "/" + id); if (selected === id) draw(doc); }
  catch (err) { if (selected === id) showNotice(err.message, true); }
  finally { fetching = false; if (selected && id !== selected) poll(); }
}
async function upload(file) {
  if (!file || busy || uploading) return;
  const ext = "." + file.name.split(".").pop().toLowerCase();
  if (!allowed[view]?.split(",").includes(ext)) { showNotice("请选择入口所列的文件格式。", true); return; }
  uploading = true; lockControls(); showNotice("正在导入 " + file.name + "…");
  try {
    const form = new FormData();
    form.set("file", file); form.set("engine", el("engine").value); form.set("course", el("course").value);
    const doc = await call(api + "/import", {method: "POST", body: form});
    selectLesson(doc.id); await refreshList(); showNotice();
  } catch (err) { showNotice(err.message, true); }
  finally { uploading = false; lockControls(); el("lesson-file").value = ""; }
}
function lockControls() {
  for (const control of [...document.querySelectorAll("[data-view]"), el("engine"), el("course"), el("library"), el("choose-file")])
    control.disabled = busy || uploading || Boolean(pendingSave);
}
export function captureState(state) {
  busy = ["starting", "recording", "draining", "paused"].includes(state);
  lockControls();
  el("retain").disabled = busy;
}
export async function createLive() {
  const doc = await call(api + "/live", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({course: el("course").value, engine: el("engine").value, retain: el("retain").checked})});
  selectLesson(doc.id); refreshList().catch(() => {});
  return new LiveNotebook(doc.id);
}
class LiveNotebook {
  constructor(id) {
    this.id = id; this.chunks = []; this.total = 0; this.offset = 0; this.rowCount = 0; this.number = 0;
    this.queue = []; this.sending = false; this.manual = false; this.closed = false;
  }
  audio(buffer) { this.chunks.push(buffer); this.total += buffer.byteLength / 2; }
  advance(rows, final = false) {
    if (this.closed) return;
    const stable = final ? rows.length : Math.max(0, rows.length - 1);
    let count = this.rowCount;
    const complete = i => /[.!?。！？]["'”’)]*$/.test(rows[i].en.trim()) || rows[i+1]?.start - rows[i].end >= 1;
    if (final) count = rows.length;
    else if (this.manual) {
      for (let i = this.rowCount; i < stable; i++) if (complete(i)) count = i + 1;
    } else {
      for (let i = this.rowCount; i < stable; i++) {
        if (rows[i].end - this.offset / 16000 >= 300 && complete(i)) { count = i + 1; break; }
      }
    }
    if (!final && count === this.rowCount) return;
    const end = final ? this.total : Math.min(this.total, Math.round(rows[count-1].end * 16000));
    if (end > this.offset) {
      const raw = new Blob(this.chunks), bytes = (end - this.offset) * 2;
      const form = new FormData();
      form.set("number", ++this.number); form.set("offset", this.offset);
      const bounded = t => Math.max(this.offset / 16000, Math.min(end / 16000, t));
      form.set("rows", JSON.stringify(rows.slice(this.rowCount, count).map(r => ({...r, start: bounded(r.start), end: bounded(r.end)}))));
      form.set("audio", raw.slice(0, bytes), "section.pcm");
      this.chunks = bytes < raw.size ? [raw.slice(bytes)] : [];
      this.offset = end; this.rowCount = count; this.manual = false;
      this.queue.push(["sections", {method: "POST", body: form}]);
    }
    if (final) {
      this.closed = true;
      this.queue.push(["finish", {method: "POST"}]);
      pendingSave = this; lockControls();
    }
    this.flush();
  }
  async flush() {
    if (this.sending) return;
    this.sending = true;
    try {
      while (this.queue.length) {
        const [route, options] = this.queue[0];
        await call(api + "/" + this.id + "/" + route, options);
        this.queue.shift();
      }
      if (pendingSave === this) pendingSave = null;
      el("retry-save").hidden = true; lockControls(); poll();
    } catch (err) {
      pendingSave = this; lockControls(); el("retry-save").hidden = false;
      showNotice("保存课堂遇到问题：" + err.message, true);
    } finally { this.sending = false; }
  }
}
export function canStart() { return !pendingSave && !uploading; }
export function initNotebook(notify) {
  showNotice = notify;
  document.querySelectorAll("[data-view]").forEach(b => b.onclick = () => {
    switchView(b.dataset.view); selectLesson(""); showNotice();
  });
  el("engine").onchange = engineInfo;
  el("library").onchange = () => {
    const id = el("library").value; switchView(id ? "review" : "live"); selectLesson(id); showNotice();
  };
  el("choose-file").onclick = () => el("lesson-file").click();
  el("lesson-file").onchange = e => upload(e.target.files[0]);
  const zone = el("drop-zone");
  zone.ondragover = e => { e.preventDefault(); zone.classList.add("over"); };
  zone.ondragleave = () => zone.classList.remove("over");
  zone.ondrop = e => { e.preventDefault(); zone.classList.remove("over"); upload(e.dataTransfer.files[0]); };
  el("retry-notes").onclick = async () => {
    try { await call(api + "/" + selected + "/retry", {method: "POST"}); poll(); }
    catch (err) { showNotice(err.message, true); }
  };
  el("retry-save").onclick = () => pendingSave?.flush();
  window.addEventListener("beforeunload", e => {
    if (busy || pendingSave) { e.preventDefault(); e.returnValue = ""; }
  });
  const hash = new URLSearchParams(location.hash.slice(1));
  if (hash.has("lesson")) { switchView("review"); selectLesson(hash.get("lesson"), hash.get("source")); }
  refreshList().catch(err => showNotice(err.message, true));
  setInterval(() => { if (!snapshot || !["done", "error"].includes(snapshot.state)) poll(); }, 1800);
}
