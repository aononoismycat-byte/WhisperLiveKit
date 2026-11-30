"""Score the frozen classroom ASR and MT sample from ACL 60/60 on a CUDA GPU."""
import argparse
import hashlib
import json
import re
import xml.etree.ElementTree as ET
from difflib import SequenceMatcher
from pathlib import Path

import jiwer
import sacrebleu
import torch  # Load the CUDA runtime before CTranslate2 opens the decoder on Windows.
from faster_whisper import WhisperModel
from huggingface_hub import snapshot_download

from classroom.__main__ import CACHE, MT_FILES, MT_NAME
from classroom.captions import ClassroomCaptions
from classroom.timeline import NEGATIONS, NUMBERS, NUMBER_WORDS
from transformers.models.whisper.english_normalizer import EnglishTextNormalizer

NUMBER_NORMALIZER = EnglishTextNormalizer({})


def words(text):
    return " ".join(re.findall(r"[a-z0-9]+(?:'[a-z0-9]+)*", text.lower().replace("’", "'")))


def talk_ids(directory, talk):
    xml = next(directory.glob("text/xml/*.en-xx.en.xml"))
    start = 1
    for doc in ET.parse(xml).iter("doc"):
        end = start + len(doc.findall("seg"))
        if doc.get("docid") == talk:
            return range(start, end)
        start = end
    raise ValueError(f"Talk missing from {xml}: {talk}")


def feature_errors(tagged, hypothesis):
    """Count reference occurrences whose normalized words fail to align."""
    reference = []
    spans = {"tagged_terms": [], "negations": []}
    for match in re.finditer(r"\[([^\]]+)\]|([^\[]+)", tagged):
        start = len(reference)
        reference.extend(words(match[1] or match[2]).split())
        if match[1] and len(reference) > start:
            spans["tagged_terms"].append((start, len(reference), match[1]))
    for i, token in enumerate(reference):
        if token in NEGATIONS or token.endswith("n't"):
            spans["negations"].append((i, i + 1, token))
    def normalize(tokens):
        return [NUMBERS.get(token, token) for token in tokens]
    matcher = SequenceMatcher(None, normalize(reference), normalize(words(hypothesis).split()), autojunk=False)
    aligned = {i for start, _, size in matcher.get_matching_blocks() for i in range(start, start + size)}
    result = {name: {"total": len(ranges), "mismatches": [t for a, b, t in ranges if not all(i in aligned for i in range(a, b))]}
              for name, ranges in spans.items()}
    # Compare numeric quantities, so written and spoken forms such as 24 and
    # "twenty four" agree. An alphanumeric metric name (e.g. F1) is a term.
    def quantities(text):
        plain = re.sub(r"\b[a-z]+\d+\b", " metric ", text.lower().replace("[", "").replace("]", ""))
        if not any(t.isdigit() or t in NUMBERS or t in NUMBER_WORDS for t in re.findall(r"[a-z]+|\d+", plain)):
            return []
        normalized = NUMBER_NORMALIZER(plain)
        return [q.replace(",", "") if q != "one" else "1"
                for q in re.findall(r"(?<!\w)(?:[+-]?\d[\d,]*(?:\.\d+)?%?|one)(?!\w)", normalized)]
    wanted, actual = quantities(tagged), quantities(hypothesis)
    matches = SequenceMatcher(None, wanted, actual, autojunk=False)
    result["numbers"] = {"total": len(wanted), "mismatches": [
        q for op, a, b, _, _ in matches.get_opcodes() if op != "equal" for q in wanted[a:b]]}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("eval", type=Path, help="Directory containing segmented_wavs/gold and text/txt")
    parser.add_argument("--asr-model", required=True, type=Path)
    parser.add_argument("--output", type=Path, required=True)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--diagnostic", action="store_true", help="Use eval cases 120 and 401 instead of the frozen sample")
    group.add_argument("--talk", help="Score every official segment in this talk, e.g. 2022.acl-long.268 from dev")
    args = parser.parse_args()
    if not torch.cuda.is_available():
        parser.error("This comparison requires the CUDA configuration used for both model runs")
    refs = {}
    for language in ("en", "zh"):
        path = next(args.eval.glob(f"text/txt/ACL.6060.*.en-xx.{language}.txt"))
        refs[language] = path.read_text(encoding="utf-8-sig").splitlines()
    asr = WhisperModel(str(args.asr_model), device="cuda", compute_type="float16")
    mt = ClassroomCaptions(snapshot_download(
        MT_NAME, cache_dir=CACHE, allow_patterns=MT_FILES, local_files_only=True,
    ))
    rows = []
    indices = [120, 401] if args.diagnostic else range(4, 413, 8)
    tags = None
    if args.talk:
        indices = talk_ids(args.eval, args.talk)
        tags = next(args.eval.glob("text/tagged_terminology/*.en-xx.en.txt")).read_text(encoding="utf-8-sig").splitlines()
    for index in indices:
        wav = args.eval / "segmented_wavs" / "gold" / f"sent_{index}.wav"
        segments, _ = asr.transcribe(str(wav), language="en", beam_size=5, word_timestamps=True)
        english = " ".join(seg.text.strip() for seg in segments).strip()
        reference = refs["en"][index - 1]
        spoken, oracle = mt.translate([english, reference], "general")
        rows.append(dict(id=index, sha256=hashlib.sha256(wav.read_bytes()).hexdigest(),
                         en=reference, zh=refs["zh"][index - 1], asr=english, oral=spoken, oracle=oracle))
        if tags:
            rows[-1]["features"] = feature_errors(tags[index-1], english)
    error = jiwer.process_words([words(r["en"]) for r in rows], [words(r["asr"]) for r in rows])
    summary = dict(rows=len(rows), word_errors=error.substitutions + error.deletions + error.insertions,
                   reference_words=error.hits + error.substitutions + error.deletions, wer=100 * error.wer)
    for name in ("oral", "oracle"):
        summary[name + "_chrf"] = sacrebleu.corpus_chrf([r[name] for r in rows], [[r["zh"] for r in rows]]).score
    if tags:
        for name in rows[0]["features"]:
            categories = [r["features"][name] for r in rows]
            summary[name] = dict(mismatches=sum(len(c["mismatches"]) for c in categories), total=sum(c["total"] for c in categories))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(dict(summary=summary, rows=rows), ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
