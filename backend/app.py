"""
Sensywave API

Run (development):
    uvicorn app:app --reload --port 8000
Then open http://localhost:8000
"""
from __future__ import annotations

import os
import shutil
import tempfile
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

import mastering

BASE = Path(__file__).resolve().parent
FRONTEND = BASE.parent / "frontend"
JOBS = Path(os.environ.get("SENSYWAVE_JOBS", tempfile.gettempdir())) / "sensywave_jobs"
JOBS.mkdir(parents=True, exist_ok=True)

MAX_MB = int(os.environ.get("SENSYWAVE_MAX_MB", "80"))
KEEP_MINUTES = int(os.environ.get("SENSYWAVE_KEEP_MINUTES", "60"))
ALLOWED = {".wav", ".mp3", ".flac", ".m4a", ".aac", ".ogg", ".aif", ".aiff"}

app = FastAPI(title="Sensywave AI Mastering")


def cleanup_old_jobs():
    limit = time.time() - KEEP_MINUTES * 60
    for d in JOBS.iterdir():
        if d.is_dir() and d.stat().st_mtime < limit:
            shutil.rmtree(d, ignore_errors=True)


async def save_upload(up: UploadFile, dest: Path) -> Path:
    ext = Path(up.filename or "").suffix.lower()
    if ext not in ALLOWED:
        raise HTTPException(400, f"Unsupported file type: {ext or 'unknown'}. Please upload WAV, MP3, FLAC or M4A.")
    path = dest.with_suffix(ext)
    size = 0
    with open(path, "wb") as f:
        while chunk := await up.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_MB * 1024 * 1024:
                raise HTTPException(413, f"File exceeds the {MAX_MB} MB limit.")
            f.write(chunk)
    return path


@app.get("/api/styles")
def styles():
    return {"styles": {k: {"label": v["label"], "desc": v["desc"]} for k, v in mastering.STYLES.items()}}


@app.post("/api/master")
async def master(
    song: UploadFile = File(...),
    style: str = Form("universal"),
    target_lufs: float = Form(-14.0),
    intensity: float = Form(1.0),
    bass_db: float = Form(0.0),
    bright_db: float = Form(0.0),
    width_db: float = Form(0.0),
):
    if style not in mastering.STYLES:
        raise HTTPException(400, f"Unknown style: {style}")
    cleanup_old_jobs()
    job_id = uuid.uuid4().hex[:12]
    job = JOBS / job_id
    job.mkdir()

    try:
        path = await save_upload(song, job / "input")
        clamp = lambda v, lo, hi: max(lo, min(hi, v))
        s = mastering.MasterSettings(
            style=style,
            target_lufs=clamp(target_lufs, -20.0, -7.0),
            intensity=clamp(intensity, 0.0, 1.5),
            bass_db=clamp(bass_db, -4.0, 4.0),
            bright_db=clamp(bright_db, -4.0, 4.0),
            width_db=clamp(width_db, -4.0, 4.0),
        )
        # CPU-heavy: run in a thread so the server keeps answering other requests
        result = await run_in_threadpool(mastering.master_track, str(path), s)

        await run_in_threadpool(mastering.save_wav, str(job / "sensywave_master.wav"), result["final"])
        await run_in_threadpool(mastering.save_mp3, str(job / "sensywave_master.mp3"), result["final"])
        await run_in_threadpool(mastering.save_mp3, str(job / "before.mp3"), result["before"], "192k")
        path.unlink(missing_ok=True)
    except HTTPException:
        shutil.rmtree(job, ignore_errors=True)
        raise
    except ValueError as e:  # unreadable / too short file
        shutil.rmtree(job, ignore_errors=True)
        raise HTTPException(422, str(e))
    except Exception:
        shutil.rmtree(job, ignore_errors=True)
        raise HTTPException(500, "Something went wrong while processing the audio.")

    base = f"/api/files/{job_id}"
    return {
        "id": job_id,
        "stats": result["stats"],
        "files": {
            "before": f"{base}/before.mp3",
            "mp3": f"{base}/sensywave_master.mp3",
            "wav": f"{base}/sensywave_master.wav",
        },
    }


@app.get("/api/files/{job_id}/{name}")
def get_file(job_id: str, name: str):
    if not job_id.isalnum() or name not in {"before.mp3", "sensywave_master.mp3", "sensywave_master.wav"}:
        raise HTTPException(404)
    path = JOBS / job_id / name
    if not path.exists():
        raise HTTPException(404, "File not found or expired.")
    media = "audio/wav" if name.endswith(".wav") else "audio/mpeg"
    return FileResponse(path, media_type=media, filename=name)


# The site (frontend/index.html) is served from the same server
app.mount("/", StaticFiles(directory=FRONTEND, html=True), name="site")
