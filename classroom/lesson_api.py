"""Local classroom library endpoints."""
import os
import shutil
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from .lessons import LessonLibrary
from .timeline import export_lesson

Engine = Literal["local", "gpt"]
Course = Literal["probability", "general"]
AUDIO = {".mp3", ".m4a", ".wav", ".mp4"}
TEXT = {".srt", ".vtt", ".txt"}


class LiveOptions(BaseModel):
    engine: Engine = "local"
    course: Course = "general"
    retain: bool = False


class LiveRow(BaseModel):
    start: float = Field(ge=0, allow_inf_nan=False)
    end: float = Field(ge=0, allow_inf_nan=False)
    en: str
    zh: str


def local_origin(request: Request):
    origin = request.headers.get("origin")
    if (origin and origin != str(request.base_url).rstrip("/")) or request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(403, "请从本机课堂页面打开笔记。")


def check_engine(engine):
    if engine == "gpt" and not os.environ.get("OPENAI_API_KEY"):
        raise HTTPException(400, "请在启动服务前设置 OPENAI_API_KEY，或选本机小结。")


def install(app, data_dir, asr_path):
    captions = app.state.classroom_captions
    library = LessonLibrary(data_dir, lambda: app.state.transcription_engine.asr.model,
                            captions.translate, asr_path, lambda: bool(captions.active_streams))
    router = APIRouter(prefix="/classroom-api", dependencies=[Depends(local_origin)])

    def lesson(key):
        try:
            return library.read(key)
        except KeyError:
            raise HTTPException(404, "找不到这节课。")

    @router.get("/lessons")
    def listing():
        return {"lessons": library.list(), "gpt_available": bool(os.environ.get("OPENAI_API_KEY"))}

    @router.get("/lessons/{key}")
    def detail(key: str):
        return lesson(key)

    @router.post("/lessons/live", status_code=201)
    def live(options: LiveOptions):
        check_engine(options.engine)
        return library.create("live", "", options.engine, options.course, options.retain)

    @router.post("/lessons/import", status_code=202)
    def upload(file: UploadFile = File(), engine: Engine = Form("local"), course: Course = Form("general")):
        check_engine(engine)
        filename = Path(file.filename or "")
        ext = filename.suffix.lower()
        if ext not in AUDIO | TEXT:
            raise HTTPException(400, "请选择 MP3、M4A、WAV、MP4、SRT、VTT 或 TXT。")
        doc = library.create("audio" if ext in AUDIO else "text", filename.stem, engine, course)
        try:
            with (library.path(doc["id"]) / ("input" + ext)).open("wb") as dest:
                shutil.copyfileobj(file.file, dest)
        except OSError as exc:
            with library.edit(doc["id"]) as current:
                current.update(state="error", error="无法保存上传文件，请重新导入。")
            raise HTTPException(507, "本机未能保存文件。") from exc
        library.submit(doc["id"], library.import_file)
        return doc

    @router.post("/lessons/{key}/sections", status_code=202)
    def checkpoint(key: str, number: int = Form(gt=0), offset: int = Form(ge=0),
                   rows: str = Form(), audio: UploadFile = File()):
        lesson(key)
        try:
            parsed = TypeAdapter(list[LiveRow]).validate_json(rows)
            library.checkpoint(key, number, offset, [r.model_dump() for r in parsed], audio.file.read())
        except (ValueError, ValidationError) as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"saved": number}

    @router.post("/lessons/{key}/finish", status_code=202)
    def finish(key: str):
        lesson(key)
        library.seal(key)
        return {"accepted": True}

    @router.post("/lessons/{key}/retry", status_code=202)
    def retry(key: str):
        lesson(key)
        library.retry(key)
        return {"accepted": True}

    @router.get("/lessons/{key}/audio")
    def audio(key: str):
        if not lesson(key)["has_audio"]:
            raise HTTPException(404, "这节课没有留存可回听的录音。")
        return FileResponse(library.path(key) / "audio.wav", media_type="audio/wav")

    @router.get("/lessons/{key}/export/{kind}")
    def export(key: str, kind: Literal["notes", "subtitles"], request: Request):
        doc = lesson(key)
        try:
            ext, content = export_lesson(doc, kind, str(request.base_url).rstrip("/"))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        name = quote(doc["title"] + ("-笔记." if kind == "notes" else "-双语稿.") + ext, safe="")
        return Response(("\ufeff" + content + "\n").encode(), media_type="text/plain; charset=utf-8",
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{name}"})

    app.include_router(router)
    return library
