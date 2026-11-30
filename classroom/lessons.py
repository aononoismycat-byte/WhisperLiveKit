"""Persist a lesson and process its notes independently of the live caption socket."""
import json
import logging
import multiprocessing
import re
import threading
import uuid
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .lesson_audio import RATE, convert_upload, recognize, recognize_on_cpu, wave_slice, wave_writer
from .summarize import summarize
from .timeline import mark_disagreements, parse_transcript, sections

logger = logging.getLogger(__name__)


def pieces(text, limit):
    """Keep full sentences where possible and split oversized single paragraphs."""
    parts, line = [], ""
    for word in re.findall(r"\S+\s*", text):
        if len(line) + len(word) > limit and line:
            parts.append(line.strip())
            line = ""
        while len(word) > limit:
            parts.append(word[:limit].strip())
            word = word[limit:]
        line += word
    if line.strip():
        parts.append(line.strip())
    return parts


def bounded_summary(evidence, engine, live, overview=False):
    """Carry original citations through any reductions needed for the context window."""
    groups, group, size = [], [], 0
    for e in evidence:
        length = len(e["text"]) + 60
        if group and size + length > 12500:
            groups.append(group)
            group, size = [], 0
        group.append(e)
        size += length
    if group:
        groups.append(group)
    points = [p for batch in groups for p in summarize(batch, engine, live=live, overview=overview)]
    if not overview or len(groups) <= 1 or not points:
        return points
    # All intermediate points already cite original sentences.
    reduced = [dict(id=str(i), text=p["text"], flags=[]) for i, p in enumerate(points)]
    merged = bounded_summary(reduced, engine, live, True)
    for p in merged:
        p["refs"] = list(dict.fromkeys(key for i in p["refs"] for key in points[int(i)]["refs"]))
    return merged


class LessonLibrary:
    def __init__(self, root, model, translator, asr_path, capturing=lambda: False):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.model = model
        self.translate = translator
        self.asr_path = asr_path
        self.capturing = capturing
        self.review_pool = None
        self.lock = threading.RLock()
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lesson-notes")
        self.tasks = set()
        self.volatile = {}
        for path in self.root.glob("*/lesson.json"):
            with self.edit(path.parent.name) as doc:
                if doc["state"] not in ("done", "error") or not doc["sealed"]:
                    doc.update(state="error", error="上次的课堂处理已中断，可以继续整理已保存的内容。", sealed=True)

    def path(self, key):
        if not re.fullmatch(r"[0-9a-f]{32}", key):
            raise KeyError(key)
        return self.root / key

    def read(self, key):
        with self.lock:
            path = self.path(key) / "lesson.json"
            if not path.is_file():
                raise KeyError(key)
            return json.loads(path.read_text(encoding="utf-8"))

    def save(self, doc):
        folder = self.path(doc["id"])
        tmp = folder / "lesson.tmp"
        tmp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        tmp.replace(folder / "lesson.json")

    @contextmanager
    def edit(self, key):
        with self.lock:
            doc = self.read(key)
            yield doc
            self.save(doc)

    def list(self):
        fields = ("id", "title", "kind", "created", "state")
        docs = [self.read(p.parent.name) for p in self.root.glob("*/lesson.json")]
        return [{k: d[k] for k in fields} for d in sorted(docs, key=lambda d: d["created"], reverse=True)]

    def create(self, kind, title, engine, course, retain=False):
        key = uuid.uuid4().hex
        now = datetime.now().astimezone()
        doc = dict(id=key, created=now.isoformat(), title=title or now.strftime("课堂 %m-%d %H:%M"), kind=kind,
                   engine=engine, course=course, retain=retain, has_audio=False, samples=0, rows=[], sections=[],
                   overview=[], sealed=kind != "live", state="listening" if kind == "live" else "processing", error="")
        with self.lock:
            self.path(key).mkdir()
            self.save(doc)
        return doc

    def submit(self, key, fn, *args):
        def run():
            try:
                fn(key, *args)
            except Exception as exc:
                logger.exception("Lesson job failed for %s", key)
                with self.edit(key) as doc:
                    doc.update(state="error", error=str(exc) or "处理未完成，可以重试。")
        with self.lock:
            future = self.pool.submit(run)
            self.tasks.add(future)
        def finished(f):
            with self.lock:
                self.tasks.discard(f)
        future.add_done_callback(finished)

    def recognize_audio(self, source, live=False, **options):
        if not live and not self.capturing():
            return recognize(self.model(), source, **options)
        # A separate CPU worker keeps review inference off the caption process.
        if self.review_pool is None:
            self.review_pool = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"))
        try:
            return self.review_pool.submit(recognize_on_cpu, str(self.asr_path()), source, options).result()
        except BrokenProcessPool as exc:
            self.review_pool.shutdown()
            self.review_pool = None
            raise ValueError("后台英文复识进程中断，可以重试小结。") from exc

    def close(self):
        self.pool.shutdown()
        if self.review_pool is not None:
            self.review_pool.shutdown()

    def translate_rows(self, rows, course):
        pending = [(i, text) for i, r in enumerate(rows) if r["en"] and not r["zh"]
                   for text in pieces(r["en"], 550)]
        for offset in range(0, len(pending), 12):
            batch = pending[offset:offset+12]
            results = self.translate([part for _, part in batch], course)
            for (i, _), zh in zip(batch, results, strict=True):
                rows[i]["zh"] += zh

    @staticmethod
    def section(doc, rows, start, end):
        first = len(doc["rows"])
        doc["rows"].extend(dict(row, id=first+i+1) for i, row in enumerate(rows))
        sec = dict(number=len(doc["sections"])+1, first=first, count=len(rows), start=start, end=end,
                   evidence=[], points=[], state="queued", error="")
        doc["sections"].append(sec)
        return sec

    def import_file(self, key):
        doc = self.read(key)
        folder = self.path(key)
        source = next(folder.glob("input.*"), None)
        if not doc["sections"]:
            if doc["kind"] == "text":
                rows = parse_transcript(source.read_bytes(), source.suffix)
                duration = max((r["end"] or 0 for r in rows), default=0)
            else:
                duration = convert_upload(source, folder / "audio.wav")
                with self.edit(key) as current:
                    current["has_audio"] = True
                rows = self.recognize_audio(str(folder / "audio.wav"))
                if not rows:
                    raise ValueError("录音中没有识别到英文语音。")
            self.translate_rows(rows, doc["course"])
            groups = list(sections(rows))
            with self.edit(key) as current:
                current["samples"] = round(duration * RATE)
                last_end = 0
                for i, group in enumerate(groups):
                    # Cover the complete recording, including leading/trailing silence.
                    end = duration if i == len(groups)-1 else group[-1]["end"]
                    self.section(current, group, last_end, end)
                    last_end = end
            if doc["kind"] == "audio":
                source.unlink(missing_ok=True)
        self.complete(key)

    def checkpoint(self, key, number, offset, rows, pcm):
        with self.edit(key) as doc:
            if doc["kind"] != "live":
                raise ValueError("这节课来自导入文件。")
            if 1 <= number <= len(doc["sections"]):
                prior = doc["sections"][number - 1]
                if round(prior["start"] * RATE) == offset and round(prior["end"] * RATE) == offset + len(pcm)//2:
                    return
                raise ValueError("同一小结收到了不同的音频范围。")
            if doc["sealed"] or number != len(doc["sections"])+1 or offset != doc["samples"]:
                raise ValueError("小结顺序或音频起点不一致，请重试保存。")
            end = offset + len(pcm)//2
            if not pcm or len(pcm) % 2:
                raise ValueError("音频块无效。")
            if any(r["start"] < offset/RATE-.15 or r["end"] > end/RATE+.15 or r["end"] < r["start"] for r in rows):
                raise ValueError("字幕超出本段音频范围。")
            if doc["retain"]:
                path = self.path(key) / "live.pcm"
                with path.open("r+b" if path.exists() else "wb") as f:
                    f.seek(offset * 2)
                    f.write(pcm)
            else:
                self.volatile[key, number] = pcm
            self.section(doc, rows, offset / RATE, end / RATE)
            doc["samples"] = end
        self.submit(key, self.write_section, number)

    def seal(self, key):
        with self.edit(key) as doc:
            if doc["sealed"]:
                return
            doc.update(sealed=True, state="processing")
        self.submit(key, self.complete)

    def section_pcm(self, key, sec):
        folder = self.path(key)
        if (folder / "audio.wav").exists():
            return wave_slice(folder / "audio.wav", sec["start"], sec["end"])
        begin, end = (round(sec[k] * RATE) for k in ("start", "end"))
        if (folder / "live.pcm").exists():
            with (folder / "live.pcm").open("rb") as f:
                f.seek(begin * 2)
                return f.read((end - begin) * 2)
        return self.volatile.get((key, sec["number"]))

    def evidence(self, doc, sec, rows):
        if doc["kind"] == "text":
            evidence = []
            for r in rows:
                for sentence in re.split(r"(?<=[.!?。！？])\s+", r["en"] or r["zh"]):
                    for part in pieces(sentence, 1500):
                        evidence.append(dict(text=part, start=r["start"], end=r["end"], paragraph=r["paragraph"],
                                             row=r["id"], flags=[]))
            return evidence
        pcm = self.section_pcm(doc["id"], sec)
        if pcm is None:
            # Across a service restart, unsaved live audio cannot be recovered.
            return [dict(text=r["en"], start=r["start"], end=r["end"], row=r["id"],
                         flags=["本段原声不可复识"]) for r in rows if r["en"]]
        # Use terminology only when the caption pass heard the method. Keep
        # both readings so a vocabulary hint cannot overwrite the original.
        hotwords = "cross-validation, folds" if any(re.search(r"\bcross[- ]validat", r["en"], re.I) for r in rows) else None
        reviewed = self.recognize_audio(pcm, live=doc["kind"] == "live" and not doc["sealed"],
                                        review=True, offset=sec["start"], hotwords=hotwords)
        evidence = []
        for r in reviewed:
            overlaps = [c for c in rows if c["start"] < r["end"] and c["end"] > r["start"]]
            anchor = max(overlaps, key=lambda c: min(c["end"], r["end"])-max(c["start"], r["start"]), default=None)
            evidence.append(dict(text=r["en"], start=r["start"], end=r["end"], row=anchor["id"] if anchor else None, flags=[]))
        if not evidence:
            return [dict(text=r["en"], start=r["start"], end=r["end"], row=r["id"],
                         flags=["复识未检出这句"]) for r in rows if r["en"]]
        mark_disagreements(rows, evidence)
        return evidence

    def write_section(self, key, number):
        doc = self.read(key)
        sec = doc["sections"][number-1]
        if sec["state"] == "done":
            return
        rows = doc["rows"][sec["first"]:sec["first"]+sec["count"]]
        try:
            if "reviewed" not in sec:
                evidence = self.evidence(doc, sec, rows)
                for i, e in enumerate(evidence, 1):
                    e["id"] = f"{number}-{i}"
                with self.edit(key) as current:
                    current["sections"][number-1].update(evidence=evidence, reviewed=True, state="writing")
                self.volatile.pop((key, number), None)
            else:
                evidence = sec["evidence"]
            live = self.capturing() or (doc["kind"] == "live" and not self.read(key)["sealed"])
            points = bounded_summary(evidence, doc["engine"], live)
            with self.edit(key) as current:
                current["sections"][number-1].update(points=points, state="done", error="")
        except Exception as exc:
            with self.edit(key) as current:
                current["sections"][number-1].update(state="error", error=str(exc))
            raise

    def complete(self, key):
        doc = self.read(key)
        folder = self.path(key)
        if doc["retain"] and (folder / "live.pcm").is_file():
            with (folder / "live.pcm").open("rb") as src, wave_writer(folder / "audio.tmp") as out:
                while block := src.read(1024 * 1024):
                    out.writeframesraw(block)
            (folder / "audio.tmp").replace(folder / "audio.wav")
            with self.edit(key) as current:
                current["has_audio"] = True
            (folder / "live.pcm").unlink()
        for sec in doc["sections"]:
            if sec["state"] != "done":
                self.write_section(key, sec["number"])
        doc = self.read(key)
        points = [p for s in doc["sections"] for p in s["points"]]
        if len([s for s in doc["sections"] if s["points"]]) > 1:
            selected = {k for p in points for k in p["refs"]}
            sources = [e for s in doc["sections"] for e in s["evidence"] if e["id"] in selected]
            points = bounded_summary(sources, doc["engine"], self.capturing(), overview=True)
        with self.edit(key) as current:
            current.update(overview=points, state="done", error="")

    def retry(self, key):
        with self.edit(key) as doc:
            if doc["state"] != "error":
                return
            doc.update(state="processing" if doc["sealed"] else "listening", error="")
        if doc["kind"] != "live":
            self.submit(key, self.import_file)
        elif doc["sealed"]:
            self.submit(key, self.complete)
        else:
            for s in doc["sections"]:
                if s["state"] == "error":
                    self.submit(key, self.write_section, s["number"])
