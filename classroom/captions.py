"""Translate the exact English text shown on each classroom subtitle line."""
import asyncio
import logging
import re
import tempfile
from dataclasses import replace
from pathlib import Path

from whisperlivekit.timed_objects import FrontData

ROOT = Path(__file__).resolve().parents[1]
WEIGHTS = ROOT / ".cache" / "nllb-ct2"
TERMS = {
    "moment generating function": "矩生成函数", "moment-generating function": "矩生成函数",
    "probability generating function": "概率生成函数", "characteristic function": "特征函数",
    "probability mass function": "概率质量函数", "probability density function": "概率密度函数",
    "cumulative distribution function": "累积分布函数", "distribution function": "分布函数",
    "conditional expectation": "条件期望", "expected value": "期望值", "expectation": "期望",
    "expected waiting time": "期望等待时间", "random variable": "随机变量",
    "stationary distribution": "平稳分布", "Markov chain": "马尔可夫链", "Poisson process": "泊松过程",
    "probability distribution": "概率分布", "covariance": "协方差", "variance": "方差",
    "standard deviation": "标准差", "independence": "独立性", "kth derivative": "k 阶导数",
    "first derivative": "一阶导数", "second derivative": "二阶导数", "kth moment": "k 阶矩",
    "first moment": "一阶矩", "second moment": "二阶矩", "factorial moment": "阶乘矩",
    "central moment": "中心矩", "factorial": "阶乘", "Taylor expansion": "泰勒展开",
    "tower property": "塔式法则", "one-to-one correspondence": "一一对应关系",
    "linear transform": "线性变换", "linear combination": "线性组合", "product": "乘积",
    "iid": "独立同分布", "i.i.d.": "独立同分布", "nth power": "n 次方",
    "Cauchy density function": "柯西密度函数", "Cauchy density": "柯西密度",
    "Cauchy distribution": "柯西分布", "Cauchy random variable": "柯西随机变量",
    "Cauchy": "柯西", "Poisson": "泊松", "binomial": "二项", "convolution formula": "卷积公式",
    "complex number": "复数", "complex function": "复函数", "complex integral": "复积分",
    "absolute value": "绝对值", "modulus": "模", "phi t": "φ(t)",
}
PHRASES = {k.lower(): v for k, v in TERMS.items()}
TERM_PATTERN = re.compile(r"\b(" + "|".join(re.escape(k) for k in sorted(PHRASES, key=len, reverse=True))
                          + r")(?:s)?\b", re.I)
MARKER = re.compile(r"[\[【［]\s*(7\d{3})\s*[\]】］]")
CLAUSE = re.compile(r"[, ]+\b(?=(?:so|because|and then|due to|owing to|whereas|although|even though)\s)", re.I)
COORDINATE = re.compile(r"\s+\band\s+(?=(?:apply|evaluate|compare|compute|estimate|measure|report|test|train)\b)", re.I)
FOLD_COUNT = dict(zip("one two three four five six seven eight nine ten".split(), "一二三四五六七八九十"))
FOLD_METHOD = re.compile(
    r"(?:(?:we\s+)?(?:apply|use|perform|run|conduct)\s+)?"
    r"(?P<n>\d+|k|one|two|three|four|five|six|seven|eight|nine|ten)[- ]folds?\s+cross[- ]validation[.!]?", re.I)
COMPARISON = re.compile(
    r"\b(less|greater)\s+(?:than\s+or\s+equal\s+to|or\s+equal\s+to|equal\s+(?:to|than))"
    r"\s+(-?\d+(?:\.\d+)?|zero|one)\b", re.I)
STANDALONE = {"okay?": "对吧？", "okay.": "好。", "and vice versa.": "反之亦然。", "vice versa.": "反之亦然。"}


def protect_terms(text):
    values = {}
    def protect(match):
        key = str(7001 + len(values))
        values[key] = PHRASES[match.group(1).lower()]
        return "[" + key + "]"
    if MARKER.search(text):
        return text, {}
    return TERM_PATTERN.sub(protect, text), values


def prepare_weights(snapshot):
    if (WEIGHTS / "model.bin").is_file():
        return
    from ctranslate2.converters import TransformersConverter
    with tempfile.TemporaryDirectory(dir=WEIGHTS.parent) as tmp:
        output = Path(tmp) / "model"
        TransformersConverter(str(snapshot)).convert(str(output), quantization="int8")
        output.replace(WEIGHTS)


class ClassroomCaptions:
    def __init__(self, snapshot):
        import ctranslate2
        import torch
        from transformers import AutoTokenizer

        device = "cuda" if torch.cuda.is_available() else "cpu"
        precision = "int8_float16" if device == "cuda" else "int8"
        self.tokenizer = AutoTokenizer.from_pretrained(str(snapshot), src_lang="eng_Latn", local_files_only=True)
        self.engine = ctranslate2.Translator(str(WEIGHTS), device=device, compute_type=precision, intra_threads=4)
        self.active_streams = 0

    def decode(self, texts):
        ids = self.tokenizer(texts)["input_ids"]
        tokens = [self.tokenizer.convert_ids_to_tokens(row) for row in ids]
        output = self.engine.translate_batch(tokens, target_prefix=[["zho_Hans"] for _ in texts],
                                             beam_size=3, max_decoding_length=148)
        return [self.tokenizer.decode(self.tokenizer.convert_tokens_to_ids(row.hypotheses[0]),
                                      skip_special_tokens=True).strip() for row in output]

    def translate_clauses(self, texts, course):
        if course != "probability":
            return self.decode(texts)
        guarded = [protect_terms(text) for text in texts]
        result = self.decode([text for text, _ in guarded])
        for i, (_, terms) in enumerate(guarded):
            if not terms:
                continue
            # A model may omit a marker or change its spelling. Translate the
            # original wording in that case, so an identifier never replaces speech.
            if set(MARKER.findall(result[i])) != set(terms):
                result[i] = self.decode([texts[i]])[0]
            else:
                result[i] = MARKER.sub(lambda m: terms[m.group(1)], result[i])
        return result

    def translate_comparison(self, text):
        output = []
        end = 0
        for match in COMPARISON.finditer(text):
            before = text[end:match.start()].strip()
            if before:
                output.append(self.translate_clauses([before], "probability")[0].rstrip("。，,."))
            sign = "≤" if match[1].lower() == "less" else "≥"
            number = {"one": "1", "zero": "0"}.get(match[2].lower(), match[2])
            output.append(sign + " " + number)
            end = match.end()
        after = text[end:].strip()
        if any(c.isalnum() for c in after):
            after = self.translate_clauses([after], "probability")[0]
        return "".join(output) + after

    def translate(self, texts, course):
        # Long spoken clauses can be silently skipped by the translation model.
        # Keep them in order while still sending one batch to the GPU.
        groups = [[part for clause in (CLAUSE.split(text) if len(text) >= 85 else [text])
                   for part in (COORDINATE.split(clause) if len(clause) >= 65 else [clause])] for text in texts]
        translations = {}
        pending = []
        for parts in groups:
            for part in parts:
                if part in translations:
                    continue
                method = FOLD_METHOD.fullmatch(part.strip())
                if method:
                    count = method["n"].lower()
                    translations[part] = ("采用" if method.start("n") else "") + FOLD_COUNT.get(count, count) + "折交叉验证。"
                elif not any(char.isalnum() for char in part):
                    translations[part] = part
                elif part.lower() in STANDALONE:
                    translations[part] = STANDALONE[part.lower()]
                elif course == "probability" and COMPARISON.search(part):
                    translations[part] = self.translate_comparison(part)
                else:
                    translations[part] = None
                    pending.append(part)
        if pending:
            translations.update(zip(pending, self.translate_clauses(pending, course), strict=True))
        return ["，".join(translations[part].rstrip("。，,.") if i + 1 < len(parts) else translations[part]
                         for i, part in enumerate(parts)) for parts in groups]

    async def stream(self, responses, course):
        self.active_streams = getattr(self, "active_streams", 0) + 1
        try:
            async for snapshot in self.translated_stream(responses, course):
                yield snapshot
        finally:
            self.active_streams -= 1

    async def translated_stream(self, responses, course):
        cache = {}
        async for snapshot in responses:
            if snapshot.status == "error":
                yield snapshot
                return
            texts = [line.text.strip() for line in snapshot.lines if line.text and line.text.strip()]
            missing = list(dict.fromkeys(text for text in texts if text not in cache))
            try:
                if missing:
                    translations = await asyncio.to_thread(self.translate, missing, course)
                    if any(not line for line in translations):
                        raise ValueError("翻译引擎返回了空字幕。")
                    cache.update(zip(missing, translations))
            except Exception:
                logging.getLogger(__name__).exception("Classroom translation failed")
                yield FrontData(status="error", error="中文翻译中断。可导出已完成的双语字幕。")
                return
            lines = [replace(line, translation=cache[line.text.strip()]) if line.text and line.text.strip()
                     else line for line in snapshot.lines]
            # Discard obsolete versions of the currently evolving line.
            cache = {text: cache[text] for text in texts}
            yield replace(snapshot, lines=lines)
