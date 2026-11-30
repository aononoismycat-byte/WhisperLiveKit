import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / ".cache" / "huggingface" / "hub"
ASR_NAME = "Systran/faster-whisper-small"
MT_NAME = "facebook/nllb-200-distilled-600M"
MT_FILES = ["config.json", "generation_config.json", "pytorch_model.bin",
            "sentencepiece.bpe.model", "special_tokens_map.json", "tokenizer.json", "tokenizer_config.json"]


def asr_path(download=False):
    from huggingface_hub import snapshot_download

    for cache in (CACHE, ROOT.parent / ".whisper_models"):
        repo = cache / "models--Systran--faster-whisper-small"
        ref = repo / "refs" / "main"
        if ref.is_file():
            model = repo / "snapshots" / ref.read_text().strip()
            if all((model / name).is_file() for name in ("model.bin", "config.json", "tokenizer.json")):
                return model
    if download:
        return Path(snapshot_download(ASR_NAME, cache_dir=CACHE))
    raise FileNotFoundError("缺少英文识别模型。请先运行 python -m classroom --prepare")


def serve(port):
    if sys.platform == "win32":
        # CTranslate2's asynchronous CUDA allocator can abort on Windows.
        os.environ.setdefault("CT2_CUDA_ALLOCATOR", "cub_caching")

    import uvicorn
    from fastapi import HTTPException, Request, WebSocket
    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles
    from starlette.middleware.trustedhost import TrustedHostMiddleware
    from whisperlivekit.basic_server import create_app
    from whisperlivekit.config import WhisperLiveKitConfig

    from huggingface_hub import snapshot_download
    from .audio import list_devices, stream_input
    from .captions import ClassroomCaptions
    from .lesson_api import install

    config = WhisperLiveKitConfig(
        lan="en", backend="faster-whisper", backend_policy="localagreement", caption_phrases=True,
        model_size="small", model_path=str(asr_path()), pcm_input=True, warmup_file="",
        pause_segmentation_seconds=1.0, min_chunk_size=0.5,
        asr_coalesce_min_s=0.6, max_concurrent_sessions=2,
    )
    app = create_app(config)
    snapshot = snapshot_download(MT_NAME, cache_dir=CACHE, local_files_only=True, allow_patterns=MT_FILES)
    app.state.classroom_captions = ClassroomCaptions(snapshot)
    library = install(app, os.environ.get("CLASSROOM_LESSONS_DIR", ROOT / ".cache" / "lessons"), asr_path)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.get("/classroom-api/health")
    def health():
        return {"app": "classroom-zh", "ready": app.state.transcription_engine is not None}

    @app.get("/classroom-api/devices")
    def devices():
        return list_devices()

    @app.post("/classroom-api/exit")
    async def exit_app(request: Request):
        if request.headers.get("origin") != str(request.base_url).rstrip("/"):
            raise HTTPException(403)
        if library.tasks or any((getattr(c, "scope", None) or {}).get("type") == "websocket" for c in server.server_state.connections):
            raise HTTPException(409, "请先结束收听，并等待笔记整理完成。")
        server.should_exit = True
        return {"stopping": True}

    @app.websocket("/classroom-api/input")
    async def native_input(socket: WebSocket):
        await stream_input(socket)

    @app.get("/classroom-api/pcm.js")
    def pcm_worklet():
        return FileResponse(ROOT / "whisperlivekit" / "web" / "pcm_worklet.js", media_type="text/javascript")

    app.mount("/classroom", StaticFiles(directory=Path(__file__).parent / "static", html=True))
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="info", access_log=False))
    try:
        server.run()
    finally:
        library.close()


def ready(base):
    try:
        with urllib.request.urlopen(base + "/classroom-api/health", timeout=1) as response:
            status = json.load(response)
            return status.get("app") == "classroom-zh" and status.get("ready")
    except (OSError, ValueError, urllib.error.URLError):
        return False


def open_when_ready(base):
    for _ in range(180):
        if ready(base):
            webbrowser.open(base + "/classroom/")
            return
        time.sleep(1)


def main():
    parser = argparse.ArgumentParser(description="本地英文课堂中文字幕")
    parser.add_argument("--prepare", action="store_true", help="下载本地模型")
    parser.add_argument("--open", action="store_true", help="就绪后打开字幕页")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    os.environ["HF_HUB_CACHE"] = str(CACHE)
    os.environ["HF_HOME"] = str(CACHE.parent)
    os.environ["HF_HUB_OFFLINE"] = "0" if args.prepare else "1"
    if args.prepare:
        from huggingface_hub import snapshot_download
        asr_path(download=True)
        from .captions import prepare_weights
        snapshot = snapshot_download(MT_NAME, cache_dir=CACHE, allow_patterns=MT_FILES)
        prepare_weights(snapshot)
        print("英文识别和中文翻译模型已就绪。")
        return
    base = f"http://127.0.0.1:{args.port}"
    if ready(base):
        if args.open:
            webbrowser.open(base + "/classroom/")
        return
    if args.open:
        threading.Thread(target=open_when_ready, args=(base,), daemon=True).start()
    serve(args.port)


if __name__ == "__main__":
    main()
