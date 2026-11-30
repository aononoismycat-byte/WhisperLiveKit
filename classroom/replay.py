"""Replay a lecture file through the same local WebSocket used by the classroom page."""
import argparse
import asyncio
import json
import math
import statistics
import time
from pathlib import Path

import av
from websockets.asyncio.client import connect

from whisperlivekit.timed_objects import format_subtitle_timestamp


def audio_blocks(source, seconds):
    remaining = int(seconds * 32000)
    converter = av.AudioResampler(rate=16000, layout="mono", format="s16")
    pending = bytearray()
    with av.open(str(source)) as media:
        for frame in media.decode(audio=0):
            for block in converter.resample(frame):
                data = block.to_ndarray().tobytes()[:remaining]
                pending.extend(data)
                remaining -= len(data)
            while len(pending) >= 6400:
                yield bytes(pending[:6400])
                del pending[:6400]
            if remaining <= 0:
                break
        if remaining > 0:
            for block in converter.resample(None):
                data = block.to_ndarray().tobytes()[:remaining]
                pending.extend(data)
                remaining -= len(data)
    if pending:
        yield bytes(pending)


def seconds_in(label):
    value = 0.0
    for part in str(label).split(":"):
        value = value * 60 + float(part)
    return value


async def replay(args):
    url = f"ws://127.0.0.1:{args.port}/asr?language=en&course={args.course}"
    rows, revisions = [], []
    audio_time = 0.0
    async with connect(url, max_size=None, proxy=None) as ws:
        config = json.loads(await ws.recv())
        if not config.get("useAudioWorklet"):
            raise RuntimeError(f"Expected a local PCM session: {config}")
        started = time.monotonic()

        async def receive():
            nonlocal rows
            async for raw in ws:
                message = json.loads(raw)
                if message.get("type") == "ready_to_stop":
                    return
                if message.get("error") or message.get("translation_error"):
                    raise RuntimeError(message.get("error") or message["translation_error"])
                if "lines" not in message:
                    continue
                latest = [x for x in message["lines"] if x.get("speaker") != -2 and x.get("text")]
                now = time.monotonic() - started
                for index, line in enumerate(latest):
                    if index >= len(revisions):
                        revisions.append(now)
                    elif index >= len(rows) or (line.get("translation"), line["end"]) != (rows[index].get("translation"), rows[index]["end"]):
                        revisions[index] = now
                rows = latest
            raise RuntimeError("Session closed before delivering its final captions")

        receiver = asyncio.create_task(receive())
        next_send = started
        next_report = 60
        try:
            for block in audio_blocks(args.file, args.seconds):
                duration = len(block) / 32000
                audio_time += duration
                if args.speed > 0:
                    rate = args.speed
                    if rate > 1:
                        caption_end = seconds_in(rows[-1]["end"]) if rows else 0
                        if audio_time - caption_end > 8:
                            rate = 1
                        next_send = max(next_send, time.monotonic()) + duration / rate
                    else:
                        next_send = started + audio_time / rate
                    await asyncio.sleep(max(0, next_send - time.monotonic()))
                if receiver.done():
                    await receiver
                    raise RuntimeError("Session ended before the input file")
                await ws.send(block)
                if audio_time >= next_report:
                    print(f"已输入 {audio_time:.0f} 秒，已收到 {len(rows)} 段英文及译文。", flush=True)
                    next_report += 60
            await ws.send(b"")
            await asyncio.wait_for(receiver, timeout=150)
        finally:
            receiver.cancel()
            await asyncio.gather(receiver, return_exceptions=True)
    translated = [(i, x) for i, x in enumerate(rows) if x.get("translation", "").strip()]
    if not translated:
        raise RuntimeError("No translated captions were received")
    report = {"audio_seconds": round(audio_time, 2), "elapsed_seconds": round(time.monotonic()-started, 2),
              "speed": args.speed, "english_segments": len(rows), "translated_segments": len(translated)}
    if args.speed > 1:
        report["effective_speed"] = round(audio_time / (time.monotonic() - started), 2)
    if args.speed == 1:
        delays = sorted(max(0, revisions[i] - seconds_in(x["end"])) for i, x in translated)
        report.update(median_seconds=round(statistics.median(delays), 2),
                      p95_seconds=round(delays[math.ceil(.95 * len(delays)) - 1], 2))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        captions = []
        for index, row in enumerate(rows, 1):
            start = seconds_in(row["start"])
            end = max(start + .1, seconds_in(row["end"]))
            captions.append(f"{index}\n{format_subtitle_timestamp(start, 'srt')} --> {format_subtitle_timestamp(end, 'srt')}\n"
                            + row.get("translation", "").strip() + "\n" + row["text"].strip())
        args.output.write_text("\n\n".join(captions) + "\n", encoding="utf-8-sig")
    print(json.dumps(report, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="以课堂播放速度测量本地字幕效果")
    parser.add_argument("file", type=Path)
    parser.add_argument("--seconds", type=float, default=600)
    parser.add_argument("--speed", type=float, default=1)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--course", choices=("general", "probability"), default="probability")
    parser.add_argument("--output", type=Path)
    asyncio.run(replay(parser.parse_args()))
