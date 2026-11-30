"""Decode uploads once for browser playback and timestamped offline inference."""
import re
import wave
from functools import lru_cache

import av
import numpy as np

from .timeline import ENDING

RATE = 16000


def wave_writer(path):
    writer = wave.open(str(path), "wb")
    writer.setparams((1, 2, RATE, 0, "NONE", ""))
    return writer


def convert_upload(source, target):
    tmp = target.with_suffix(".tmp")
    try:
        with av.open(str(source)) as container, wave_writer(tmp) as out:
            if not container.streams.audio:
                raise ValueError("这个文件没有音轨。")
            resampler = av.AudioResampler(format="s16", layout="mono", rate=RATE)
            for frame in container.decode(audio=0):
                for block in resampler.resample(frame):
                    out.writeframesraw(block.to_ndarray().tobytes())
            for block in resampler.resample(None):
                out.writeframesraw(block.to_ndarray().tobytes())
            duration = out.getnframes() / RATE
            if not duration:
                raise ValueError("文件中没有声音样本。")
        tmp.replace(target)
        return duration
    finally:
        tmp.unlink(missing_ok=True)


def wave_slice(path, start, end):
    with wave.open(str(path), "rb") as src:
        pos = min(src.getnframes(), round(start * RATE))
        src.setpos(pos)
        return src.readframes(max(0, round(end * RATE) - pos))


def recognize(model, source, *, review=False, offset=0, hotwords=None):
    if isinstance(source, bytes):
        if not source:
            return []
        source = np.frombuffer(source, dtype="<i2").astype(np.float32) / 32768
    result, _ = model.transcribe(source, language="en", beam_size=5 if review else 3,
                                 condition_on_previous_text=review, word_timestamps=True, vad_filter=True, hotwords=hotwords)
    rows, words = [], []

    def flush():
        if words:
            text = "".join(w.word for w in words).strip()
            if text:
                rows.append(dict(start=round(offset + words[0].start, 3), end=round(offset + words[-1].end, 3),
                                 en=text, zh=""))
            words.clear()

    for segment in result:
        for word in segment.words or ():
            if words and word.start - words[-1].end > 1.5:
                flush()
            words.append(word)
            if ENDING.search(word.word.strip()) and not re.fullmatch(r"\s*(?:Dr|Mr|Mrs|Prof|e\.g|i\.e)\.", word.word, re.I):
                flush()
            elif len(words) >= 75:
                flush()
    flush()
    return rows


@lru_cache(maxsize=1)
def cpu_model(path):
    from faster_whisper import WhisperModel

    return WhisperModel(path, device="cpu", compute_type="int8", cpu_threads=2)


def recognize_on_cpu(path, source, options):
    return recognize(cpu_model(path), source, **options)
