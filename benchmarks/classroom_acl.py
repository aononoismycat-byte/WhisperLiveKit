"""Score the frozen classroom ASR and MT sample from ACL 60/60 on a CUDA GPU."""
import argparse
import hashlib
import json
import re
from pathlib import Path

import jiwer
import sacrebleu
import torch  # Load the CUDA runtime before CTranslate2 opens the decoder on Windows.
from faster_whisper import WhisperModel
from huggingface_hub import snapshot_download

from classroom.__main__ import CACHE, MT_FILES, MT_NAME
from classroom.captions import ClassroomCaptions


def words(text):
    return " ".join(re.findall(r"[a-z0-9]+(?:'[a-z0-9]+)*", text.lower().replace("’", "'")))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("eval", type=Path, help="Directory containing segmented_wavs/gold and text/txt")
    parser.add_argument("--asr-model", required=True, type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--diagnostic", action="store_true", help="Use cases 120 and 401 instead of the frozen sample")
    args = parser.parse_args()
    if not torch.cuda.is_available():
        parser.error("This comparison requires the CUDA configuration used for both model runs")
    refs = {}
    for language in ("en", "zh"):
        path = args.eval / "text" / "txt" / f"ACL.6060.eval.en-xx.{language}.txt"
        refs[language] = path.read_text(encoding="utf-8-sig").splitlines()
    asr = WhisperModel(str(args.asr_model), device="cuda", compute_type="float16")
    mt = ClassroomCaptions(snapshot_download(
        MT_NAME, cache_dir=CACHE, allow_patterns=MT_FILES, local_files_only=True,
    ))
    rows = []
    for index in ([120, 401] if args.diagnostic else range(4, 413, 8)):
        wav = args.eval / "segmented_wavs" / "gold" / f"sent_{index}.wav"
        segments, _ = asr.transcribe(str(wav), language="en", beam_size=5, word_timestamps=True)
        english = " ".join(seg.text.strip() for seg in segments).strip()
        reference = refs["en"][index - 1]
        spoken, oracle = mt.translate([english, reference], "general")
        rows.append(dict(id=index, sha256=hashlib.sha256(wav.read_bytes()).hexdigest(),
                         en=reference, zh=refs["zh"][index - 1], asr=english, oral=spoken, oracle=oracle))
    error = jiwer.process_words([words(r["en"]) for r in rows], [words(r["asr"]) for r in rows])
    summary = dict(rows=len(rows), word_errors=error.substitutions + error.deletions + error.insertions,
                   reference_words=error.hits + error.substitutions + error.deletions, wer=100 * error.wer)
    for name in ("oral", "oracle"):
        summary[name + "_chrf"] = sacrebleu.corpus_chrf([r[name] for r in rows], [[r["zh"] for r in rows]]).score
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(dict(summary=summary, rows=rows), ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
