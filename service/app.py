"""Servicio local de demo: sirve el flujo HTML y expone /analyze + /status
sobre el pipeline real de service/pipeline.py. Uso: uvicorn service.app:app."""
from __future__ import annotations

from pathlib import Path

from dotenv import load_dotenv

load_dotenv()  # lee .env (GEMINI_API_KEY) antes de que pipeline.py lo consulte

from fastapi import FastAPI, File, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from typing import Optional

from . import pipeline

STATIC_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(title="SPHERE Highcut — demo local")


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return (STATIC_DIR / "sphere_flow.html").read_text(encoding="utf-8")


@app.post("/analyze")
async def analyze(file: UploadFile = File(...), logo: Optional[UploadFile] = File(None)) -> dict:
    data = await file.read()
    logo_bytes = await logo.read() if logo is not None else None
    logo_filename = logo.filename if logo is not None else None
    job_id = pipeline.create_job(data, file.filename or "video.mp4", logo_bytes, logo_filename)
    return {"job_id": job_id}


@app.get("/status/{job_id}")
async def status(job_id: str):
    job = pipeline.get_job(job_id)
    if job is None:
        return JSONResponse(status_code=404, content={"error": "job no encontrado"})
    return {
        "status": job["status"],
        "step": job["step"],
        "steps_done": job["steps_done"],
        "error": job.get("error"),
        "report": job.get("report"),
        "keyframes": job.get("keyframes", []),
        "job_id": job_id,
    }


@app.get("/keyframe/{job_id}/{filename}")
async def keyframe(job_id: str, filename: str):
    path = pipeline.JOBS_DIR / job_id / "frames" / filename
    if not path.exists():
        return JSONResponse(status_code=404, content={"error": "frame no encontrado"})
    return FileResponse(path)
