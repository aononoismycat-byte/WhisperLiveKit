"""Time and paragraph anchors shared by captions, notes, playback and exports."""
import html
import re
from collections import Counter
from difflib import SequenceMatcher

from whisperlivekit.timed_objects import format_subtitle_timestamp

HAN = re.compile(r"[\u3400-\u9fff]")
ENDING = re.compile(r"""[.!?。！？]["'”’）)]*$""")
CUE = re.compile(r"((?:\d+:)?\d{2}:\d{2}[.,]\d{3})\s+-->\s+((?:\d+:)?\d{2}:\d{2}[.,]\d{3})(?:\s+.*)?$")


def seconds(stamp):
    value = 0
    for part in stamp.replace(",", ".").split(":"):
        value = value * 60 + float(part)
    return round(value, 3)


def parse_transcript(data, extension):
    encodings = ["utf-16"] if data.startswith((b"\xff\xfe", b"\xfe\xff")) else ["utf-8-sig", "gb18030"]
    for enc in encodings:
        try:
            content = data.decode(enc).replace("\r\n", "\n").replace("\r", "\n").strip()
            break
        except UnicodeError:
            continue
    else:
        raise ValueError("无法读取文字编码，请将逐字稿另存为 UTF-8。")
    rows = []
    for block in re.split(r"\n[ \t]*\n+", content):
        lines = [s.strip() for s in block.splitlines() if s.strip()]
        if not lines:
            continue
        start = end = None
        if extension != ".txt":
            if lines[0].split()[0] in ("WEBVTT", "NOTE", "STYLE", "REGION"):
                continue
            cue_index = next((i for i in range(min(2, len(lines))) if CUE.fullmatch(lines[i])), None)
            if cue_index is None:
                raise ValueError("字幕块缺少有效的起止时间。")
            start, end = map(seconds, CUE.fullmatch(lines[cue_index]).groups())
            if end < start:
                raise ValueError("字幕的结束时间早于开始时间。")
            lines = [html.unescape(re.sub(r"<[^>]+>", "", line)).strip() for line in lines[cue_index + 1:]]
        en = " ".join(s for s in lines if not HAN.search(s)).strip()
        zh = " ".join(s for s in lines if HAN.search(s)).strip()
        if en or zh:
            rows.append(dict(en=en, zh=zh, start=start, end=end, paragraph=len(rows)+1))
    if not rows:
        raise ValueError("文件中没有可用的逐字稿。")
    return rows


def sections(rows):
    """Cut timed material at a sentence end near five minutes. TXT keeps paragraph anchors."""
    group = []
    size = 0
    for row in rows:
        group.append(row)
        size += len(row["en"] or row["zh"])
        if row["end"] is None:
            cut = size >= 4000
        else:
            cut = row["end"] - group[0]["start"] >= 300 and ENDING.search(row["en"] or row["zh"])
        if cut or size >= 10000:
            yield group
            group, size = [], 0
    if group:
        yield group


NUMBERS = dict(zip("zero one two three four five six seven eight nine ten eleven twelve".split(),
                   map(str, range(13))))
NUMBER_WORDS = set("thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty thirty forty fifty sixty seventy eighty ninety hundred thousand million billion half quarter percent".split())
NEGATIONS = {"no", "not", "never", "without", "neither", "nor", "cannot", "unless", "except"}
TERMS = re.compile(r"\b(?:cross[- ]validation|folds?|retrieval|transformers?|embeddings?|regularization|"
                   r"gradient|neural|corpus|accuracy|precision|recall|variance|probability|distribution|"
                   r"covariance|stochastic|derivative|axioms?|expectation|poisson|markov|regression)\b", re.I)
FORMULA = re.compile(r"[=<>≤≥±×÷∑∫^]|\b(?:equals?|minus|plus|squared|divided|multiplied|less|greater|over)\b", re.I)
TOKEN = re.compile(r"[a-z]+(?:['’][a-z]+)?|\d+(?:\.\d+)?|[=<>≤≥±×÷∑∫^%]", re.I)


def token_stream(rows, field):
    stream = []
    for index, row in enumerate(rows):
        for token in TOKEN.findall(row[field]):
            key = token.lower().replace("’", "'")
            stream.append((NUMBERS.get(key, key), token, index))
    return stream


def mark_disagreements(captions, evidence):
    """Align across sentence boundaries before attributing changed words to a source sentence."""
    if not evidence:
        return
    before = token_stream(captions, "en")
    after = token_stream(evidence, "text")
    frequency = Counter(k for k, _, _ in after)
    matcher = SequenceMatcher(None, [x[0] for x in before], [x[0] for x in after], autojunk=False)
    for op, a, b, c, d in matcher.get_opcodes():
        if op == "equal":
            continue
        changed = before[a:b] + after[c:d]
        keys = {x[0] for x in changed}
        phrase = " ".join(x[1] for x in changed)
        reasons = []
        if keys & NUMBER_WORDS or any(k[0].isdigit() or k == "%" for k in keys):
            reasons.append("数字")
        if keys & NEGATIONS or any(k.endswith("n't") for k in keys):
            reasons.append("否定或限定")
        if FORMULA.search(phrase):
            reasons.append("公式")
        recurring_term = op == "replace" and b-a <= 3 and d-c <= 3 and any(
            len(k) >= 5 and frequency[k] > 1 and k not in {
                "there", "their", "these", "those", "which", "would", "should", "could", "really",
                "about", "going", "something", "actually", "other", "first", "think", "right",
            } for k, _, _ in after[c:d])
        if recurring_term or TERMS.search(phrase) or any(t.isupper() and len(t) > 1 for _, t, _ in changed):
            reasons.append("术语")
        if not reasons:
            continue
        indices = {x[2] for x in after[c:d]}
        if not indices and after:
            indices.add(after[min(c, len(after)-1)][2])
        for index in indices:
            flags = evidence[index]["flags"]
            original = " ".join(t for _, t, _ in before[a:b])
            if original:
                alternatives = evidence[index].setdefault("alternative", [])
                if original not in alternatives:
                    alternatives.append(original)
            for reason in reasons:
                if reason not in flags:
                    flags.append(reason)


def source_label(row):
    if row["start"] is None:
        return f"第 {row['paragraph']} 段"
    return format_subtitle_timestamp(row["start"], "vtt").split(".")[0]


def export_lesson(lesson, kind, base):
    rows = lesson["rows"]
    if kind == "subtitles":
        if not rows:
            raise ValueError("还没有可导出的字幕。")
        if rows[0]["start"] is None:
            return "txt", "\n\n".join("\n".join(filter(None, (source_label(r), r["zh"], r["en"]))) for r in rows)
        return "srt", "\n\n".join(
            f"{i}\n{format_subtitle_timestamp(r['start'], 'srt')} --> {format_subtitle_timestamp(r['end'], 'srt')}\n"
            + "\n".join(filter(None, (r["zh"], r["en"]))) for i, r in enumerate(rows, 1))
    evidence = {e["id"]: e for section in lesson["sections"] for e in section["evidence"]}
    lines = ["# " + lesson["title"], "", "文字来源：" + {"text": "导入逐字稿", "audio": "导入录音", "live": "实时课堂"}[lesson["kind"]]]
    single = len(lesson["sections"]) == 1 and lesson["overview"]
    parts = [("课堂小结" if single else "整堂课总览", lesson["overview"])]
    if not single:
        parts.extend((f"小结 {s['number']}", s["points"]) for s in lesson["sections"] if s["points"])
    for name, points in parts:
        if not points:
            continue
        lines.extend(("", "## " + name, ""))
        for p in points:
            links = " ".join(f"[{source_label(evidence[k])}]({base}/classroom/#lesson={lesson['id']}&source={k})" for k in p["refs"])
            flag = "（待核对）" if any(evidence[k]["flags"] for k in p["refs"]) else ""
            lines.append(f"- {p['text']}{flag} {links}")
    return "md", "\n".join(lines)
