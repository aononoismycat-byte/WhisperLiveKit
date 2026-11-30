"""Windows audio devices as mono, 16 kHz, signed 16-bit PCM."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import av
import numpy as np
import pyaudiowpatch as pa
from fastapi import WebSocketDisconnect


def wasapi_inputs(host):
    api = host.get_host_api_info_by_type(pa.paWASAPI)
    try:
        default_loop = host.get_default_wasapi_loopback()["index"]
    except (LookupError, OSError):
        default_loop = -1
    devices = []
    for item in host.get_device_info_generator():
        if item["hostApi"] != api["index"] or not item.get("isLoopbackDevice"):
            continue
        devices.append({
            "id": item["index"], "name": item["name"].removesuffix(" [Loopback]"),
            "mode": "playback", "default": item["index"] == default_loop,
        })
    return devices


def list_devices():
    try:
        with pa.PyAudio() as host:
            return {"devices": wasapi_inputs(host)}
    except (OSError, LookupError) as exc:
        return {"devices": [], "error": f"无法读取 Windows 声音设备。{exc}"}


class InputDevice:
    def __init__(self, host, device_id, mode, loop, chunks):
        if not any(d["id"] == device_id and d["mode"] == mode for d in wasapi_inputs(host)):
            raise ValueError("所选设备已断开，请重新选择。")
        device = host.get_device_info_by_index(device_id)
        self.rate = int(device["defaultSampleRate"])
        self.frames = self.rate // 10
        self.channels = min(2, int(device["maxInputChannels"]))
        self.converter = av.AudioResampler(format="s16", layout="mono", rate=16000)
        self.overflow = False

        def enqueue(raw, status):
            if chunks.full() or status & pa.paInputOverflow:
                self.overflow = True
            if not chunks.full():
                chunks.put_nowait(raw)

        def capture(raw, frame_count, timing, status):
            loop.call_soon_threadsafe(enqueue, raw, status)
            return (None, pa.paContinue)

        self.stream = host.open(format=pa.paInt16, channels=self.channels, rate=self.rate, input=True,
                                input_device_index=device_id, frames_per_buffer=self.frames, stream_callback=capture)

    def convert(self, frame):
        return b"".join(f.to_ndarray().tobytes() for f in self.converter.resample(frame))

    def pcm(self, data):
        if self.overflow:
            raise OSError("音频输入积压，请重新开始收听。")
        samples = np.frombuffer(data, dtype="<i2").reshape(1, -1)
        frame = av.AudioFrame.from_ndarray(samples, format="s16", layout="stereo" if self.channels == 2 else "mono")
        frame.sample_rate = self.rate
        return self.convert(frame)


async def stream_input(socket):
    origin = urlsplit(socket.headers.get("origin", ""))
    if origin.scheme != "http" or origin.netloc != socket.headers.get("host"):
        await socket.close(code=1008)
        return
    await socket.accept()
    host = device = stop = pending = None
    # WASAPI initializes a COM apartment on the thread that opens PortAudio.
    loop = asyncio.get_running_loop()
    worker = ThreadPoolExecutor(max_workers=1)
    try:
        device_id = int(socket.query_params.get("device", ""))
        mode = socket.query_params.get("mode")
        host = await loop.run_in_executor(worker, pa.PyAudio)
        chunks = asyncio.Queue(maxsize=50)
        device = await loop.run_in_executor(worker, InputDevice, host, device_id, mode, loop, chunks)
        await socket.send_json({"type": "ready"})
        stop = asyncio.create_task(socket.receive())
        while not stop.done():
            pending = asyncio.create_task(chunks.get())
            done, _ = await asyncio.wait((pending, stop), return_when=asyncio.FIRST_COMPLETED)
            if pending in done:
                pcm = device.pcm(pending.result())
                if pcm:
                    await socket.send_bytes(pcm)
                pending = None
        if stop.result()["type"] != "websocket.disconnect":
            await loop.run_in_executor(worker, device.stream.stop_stream)
            if pending and pending.done():
                await socket.send_bytes(device.pcm(pending.result()))
                pending = None
            while not chunks.empty():
                await socket.send_bytes(device.pcm(chunks.get_nowait()))
            tail = device.convert(None)
            if tail:
                await socket.send_bytes(tail)
            await socket.send_json({"type": "ended"})
    except WebSocketDisconnect:
        pass
    except (OSError, ValueError, LookupError) as exc:
        await socket.send_json({"type": "error", "message": f"收音中断，请检查所选设备。{exc}"})
    finally:
        tasks = [task for task in (stop, pending) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if device:
            await loop.run_in_executor(worker, device.stream.close)
        if host:
            await loop.run_in_executor(worker, host.terminate)
        worker.shutdown()
        try:
            await socket.close()
        except (RuntimeError, WebSocketDisconnect):
            pass
