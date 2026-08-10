"""Pipeline real (sin torch) para la demo local del flujo SPHERE/Highcut.

Reimplementa en Python "de servicio" lo que hoy son celdas de Notebooks 01-03.
`easyocr`/`openai-whisper` (torch) no tienen wheel para Python 3.13 en Mac Intel
en este entorno, así que OCR y transcripción usan reemplazos sin-torch con la
misma salida funcional: `rapidocr` (ONNXRuntime) y `faster-whisper`
(CTranslate2). El logo usa cv2.ORB, igual que Notebook 02, sin dependencia nueva.
Reusa rules/ tal cual (run_qc, normalize_codec) sin tocarlo.
"""
from __future__ import annotations

import math
import subprocess
import threading
import uuid
from pathlib import Path
from typing import Any

import cv2
import imageio_ffmpeg
import numpy as np
import pyloudnorm as pyln
from scipy.io import wavfile

from rules.checks import normalize_codec
from rules.engine import run_qc
from rules.loaders import load_brief, load_profile

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()

REPO_ROOT = Path(__file__).resolve().parents[1]
JOBS_DIR = REPO_ROOT / "service" / "_jobs"
JOBS_DIR.mkdir(parents=True, exist_ok=True)

PROFILE_PATH = REPO_ROOT / "profiles" / "meta_instagram_reels.yaml"
BRIEF_PATH = REPO_ROOT / "samples" / "briefs" / "example_campaign_brief.yaml"

FRAME_SAMPLE_MAX = 30
SILENCE_THRESHOLD_DB = -40
MIN_SILENCE_DURATION_S = 0.5
LOGO_MIN_GOOD_MATCHES = 10
LOWE_RATIO = 0.75

JOBS: dict[str, dict[str, Any]] = {}

_ocr_engine = None
_whisper_model = None


def _get_ocr_engine():
    global _ocr_engine
    if _ocr_engine is None:
        from rapidocr import RapidOCR

        _ocr_engine = RapidOCR()
    return _ocr_engine


def _get_whisper_model():
    global _whisper_model
    if _whisper_model is None:
        from faster_whisper import WhisperModel

        _whisper_model = WhisperModel("base", device="cpu", compute_type="int8")
    return _whisper_model


def create_job(video_bytes: bytes, filename: str, logo_bytes: bytes | None = None, logo_filename: str | None = None) -> str:
    job_id = uuid.uuid4().hex[:12]
    job_dir = JOBS_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    video_path = job_dir / filename
    video_path.write_bytes(video_bytes)

    logo_path = None
    if logo_bytes:
        logo_path = job_dir / ("logo_" + (logo_filename or "reference.jpg"))
        logo_path.write_bytes(logo_bytes)

    JOBS[job_id] = {
        "status": "running",
        "step": "frames",
        "steps_done": [],
        "report": None,
        "error": None,
        "keyframes": [],
    }
    t = threading.Thread(target=_run_pipeline, args=(job_id, video_path, job_dir, logo_path), daemon=True)
    t.start()
    return job_id


def get_job(job_id: str) -> dict[str, Any] | None:
    return JOBS.get(job_id)


def _set_step(job_id: str, step: str) -> None:
    job = JOBS[job_id]
    if job["step"] and job["step"] not in job["steps_done"]:
        job["steps_done"].append(job["step"])
    job["step"] = step


def _run_pipeline(job_id: str, video_path: Path, job_dir: Path, logo_path: Path | None) -> None:
    job = JOBS[job_id]
    try:
        _set_step(job_id, "frames")
        meta, frame_paths = _extract_frames(video_path, job_dir)

        _set_step(job_id, "visual")
        dominant_colors = _dominant_colors(frame_paths)
        frames_analysis, text_summary = _ocr_frames(frame_paths)
        logo_detection = _detect_logo(logo_path, frame_paths) if logo_path else None

        _set_step(job_id, "audio")
        audio_path = job_dir / "audio.wav"
        audio_present = _extract_audio(video_path, audio_path)
        silence_analysis = None
        loudness_analysis = None
        if audio_present:
            silence_analysis, loudness_analysis = _analyze_audio(audio_path)

        _set_step(job_id, "speech")
        speech_summary = _transcribe(audio_path) if audio_present else None

        _set_step(job_id, "report")
        visual_summary: dict[str, Any] = {"dominant_colors": dominant_colors, **text_summary}
        if logo_detection is not None:
            visual_summary["logo_detection"] = logo_detection

        audio_summary: dict[str, Any] = {}
        if silence_analysis is not None:
            audio_summary["silence_analysis"] = silence_analysis
        if loudness_analysis is not None:
            audio_summary["loudness_analysis"] = loudness_analysis
        if speech_summary is not None:
            audio_summary.update(speech_summary)

        asset_knowledge: dict[str, Any] = {
            "asset": {
                "metadata": {
                    "filename": video_path.name,
                    "duration": meta["duration"],
                    "fps": meta["fps"],
                    "width": meta["width"],
                    "height": meta["height"],
                    "orientation": meta["orientation"],
                    "audio_present": audio_present,
                    "file_size_bytes": meta["file_size_bytes"],
                    "codec": meta["codec"],
                },
            },
            "visual": {"summary": visual_summary, "frames": frames_analysis},
            "audio": {"summary": audio_summary},
        }

        profile = load_profile(PROFILE_PATH)
        brief = load_brief(BRIEF_PATH) if BRIEF_PATH.exists() else None
        report = run_qc(asset_knowledge, profile, brief=brief, asset_id=video_path.name)

        job["report"] = report.to_dict()
        job["asset_knowledge"] = asset_knowledge
        job["keyframes"] = [p.name for p in frame_paths]
        _set_step(job_id, "done")
        job["status"] = "done"
    except Exception as e:  # noqa: BLE001 -- el frontend necesita ver cualquier fallo, no solo los previstos
        import traceback

        job["status"] = "error"
        job["error"] = str(e)
        job["traceback"] = traceback.format_exc()


def _extract_frames(video_path: Path, job_dir: Path) -> tuple[dict[str, Any], list[Path]]:
    frames_dir = job_dir / "frames"
    frames_dir.mkdir(exist_ok=True)

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise RuntimeError("No se pudo abrir el video (formato no soportado por OpenCV).")

    fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
    frame_count_total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    fourcc_int = int(cap.get(cv2.CAP_PROP_FOURCC))
    fourcc = "".join(chr((fourcc_int >> (8 * i)) & 0xFF) for i in range(4)).strip().lower()
    codec = normalize_codec(fourcc) if fourcc else "unknown"
    duration = frame_count_total / fps if fps else 0.0

    step = max(int(round(fps)), 1)
    frame_paths: list[Path] = []
    idx = 0
    saved = 0
    while True:
        success, frame = cap.read()
        if not success:
            break
        if idx % step == 0 and saved < FRAME_SAMPLE_MAX:
            p = frames_dir / f"frame_{saved:04d}.jpg"
            cv2.imwrite(str(p), frame)
            frame_paths.append(p)
            saved += 1
        idx += 1
    cap.release()

    orientation = "vertical" if height > width else ("horizontal" if width > height else "square")
    meta = {
        "duration": round(duration, 2),
        "fps": round(fps, 2),
        "width": width,
        "height": height,
        "orientation": orientation,
        "file_size_bytes": video_path.stat().st_size,
        "codec": codec,
    }
    return meta, frame_paths


def _dominant_colors(frame_paths: list[Path], k: int = 5, max_samples_per_frame: int = 2000) -> list[str]:
    cv2.setRNGSeed(42)
    samples = []
    for p in frame_paths:
        bgr = cv2.imread(str(p))
        if bgr is None:
            continue
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        pixels = rgb.reshape(-1, 3)
        if len(pixels) > max_samples_per_frame:
            idx = np.random.choice(len(pixels), max_samples_per_frame, replace=False)
            pixels = pixels[idx]
        samples.append(pixels)
    if not samples:
        return []

    pool = np.vstack(samples).astype(np.float32)
    kk = min(k, len(pool))
    criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 20, 0.5)
    _, labels, centers = cv2.kmeans(pool, kk, None, criteria, attempts=3, flags=cv2.KMEANS_RANDOM_CENTERS)
    sizes = np.bincount(labels.flatten(), minlength=kk)
    order = np.argsort(-sizes)
    return ["#{:02X}{:02X}{:02X}".format(*[int(round(c)) for c in centers[i]]) for i in order]


def _ocr_frames(frame_paths: list[Path]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    engine = _get_ocr_engine()
    frames_analysis: list[dict[str, Any]] = []
    frames_with_text = 0
    max_words = 0

    for i, p in enumerate(frame_paths):
        texts: list[str] = []
        boxes: list[dict[str, Any]] = []
        try:
            result = engine(str(p))
            if result is not None and result.txts:
                texts = list(result.txts)
                for box, txt, score in zip(result.boxes, result.txts, result.scores):
                    boxes.append({
                        "text": txt,
                        "confidence": round(float(score), 4),
                        "bbox": [[round(float(x), 1), round(float(y), 1)] for x, y in box],
                    })
        except Exception:
            pass

        word_count = sum(len(t.split()) for t in texts)
        text_detected = len(texts) > 0
        if text_detected:
            frames_with_text += 1
        max_words = max(max_words, word_count)
        frames_analysis.append({
            "frame": p.name,
            "time": i,
            "text_detected": text_detected,
            "word_count": word_count,
            "text": texts,
            "bounding_boxes": boxes,
        })

    summary = {
        "frames_with_text": frames_with_text,
        "frames_processed": len(frame_paths),
        "max_words_in_frame": max_words,
    }
    return frames_analysis, summary


def _detect_logo(logo_path: Path, frame_paths: list[Path]) -> dict[str, Any] | None:
    ref_img = cv2.imread(str(logo_path), cv2.IMREAD_GRAYSCALE)
    if ref_img is None:
        return None

    orb = cv2.ORB_create(nfeatures=500)
    ref_kp, ref_des = orb.detectAndCompute(ref_img, None)
    bf = cv2.BFMatcher(cv2.NORM_HAMMING)

    detections = []
    frames_with_logo = 0
    for i, p in enumerate(frame_paths):
        frame_gray = cv2.imread(str(p), cv2.IMREAD_GRAYSCALE)
        if frame_gray is None:
            continue
        frame_h, frame_w = frame_gray.shape[:2]
        frame_kp, frame_des = orb.detectAndCompute(frame_gray, None)

        good_matches = []
        if ref_des is not None and frame_des is not None and len(frame_kp) > 0:
            matches = bf.knnMatch(ref_des, frame_des, k=2)
            for pair in matches:
                if len(pair) == 2:
                    m, n = pair
                    if m.distance < LOWE_RATIO * n.distance:
                        good_matches.append(m)

        detected = len(good_matches) >= LOGO_MIN_GOOD_MATCHES
        bbox_pct = None
        if detected:
            xs = [frame_kp[m.trainIdx].pt[0] for m in good_matches]
            ys = [frame_kp[m.trainIdx].pt[1] for m in good_matches]
            bbox_pct = {
                "x_min": round(min(xs) / frame_w, 4),
                "y_min": round(min(ys) / frame_h, 4),
                "x_max": round(max(xs) / frame_w, 4),
                "y_max": round(max(ys) / frame_h, 4),
            }
            frames_with_logo += 1

        detections.append({
            "frame": p.name,
            "time": i,
            "detected": detected,
            "match_count": len(good_matches),
            "bbox_pct": bbox_pct,
        })

    return {
        "reference_image": logo_path.name,
        "frames_analyzed": len(detections),
        "frames_with_logo": frames_with_logo,
        "detections": detections,
    }


def _transcribe(audio_path: Path) -> dict[str, Any] | None:
    model = _get_whisper_model()
    segments_iter, info = model.transcribe(str(audio_path), language=None)
    segments = list(segments_iter)
    text = " ".join(s.text.strip() for s in segments).strip()
    words = text.split()
    return {
        "language": info.language,
        "speech_detected": len(words) > 0,
        "word_count": len(words),
        "segments": len(segments),
    }


def _extract_audio(video_path: Path, audio_path: Path) -> bool:
    cmd = [
        FFMPEG, "-y", "-i", str(video_path),
        "-vn", "-acodec", "pcm_s16le", "-ar", "44100", "-ac", "1",
        str(audio_path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0 or not audio_path.exists():
        return False
    return audio_path.stat().st_size > 44  # más que solo el header WAV


def _analyze_audio(audio_path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    sample_rate, audio_raw = wavfile.read(str(audio_path))
    if audio_raw.ndim > 1:
        audio_float = audio_raw.mean(axis=1).astype(np.float32)
    else:
        audio_float = audio_raw.astype(np.float32)
    if audio_raw.dtype == np.int16:
        audio_float = audio_float / 32768.0
    elif audio_raw.dtype == np.int32:
        audio_float = audio_float / 2147483648.0

    window_size = max(int(0.05 * sample_rate), 1)
    n = len(audio_float)
    silent_segments = []
    in_silence = False
    silence_start = 0.0
    total_silence = 0.0
    max_silence = 0.0

    for start in range(0, n, window_size):
        chunk = audio_float[start:start + window_size]
        if len(chunk) == 0:
            continue
        rms = float(np.sqrt(np.mean(chunk.astype(np.float64) ** 2)))
        db = 20 * math.log10(rms) if rms > 0 else -math.inf
        t = start / sample_rate
        if db < SILENCE_THRESHOLD_DB:
            if not in_silence:
                in_silence = True
                silence_start = t
        elif in_silence:
            dur = t - silence_start
            if dur >= MIN_SILENCE_DURATION_S:
                silent_segments.append({"start": round(silence_start, 2), "end": round(t, 2), "duration": round(dur, 2)})
                total_silence += dur
                max_silence = max(max_silence, dur)
            in_silence = False

    if in_silence:
        t = n / sample_rate
        dur = t - silence_start
        if dur >= MIN_SILENCE_DURATION_S:
            silent_segments.append({"start": round(silence_start, 2), "end": round(t, 2), "duration": round(dur, 2)})
            total_silence += dur
            max_silence = max(max_silence, dur)

    duration_s = n / sample_rate if sample_rate else 0.0
    silence_analysis = {
        "silence_threshold_db": SILENCE_THRESHOLD_DB,
        "min_silence_duration_s": MIN_SILENCE_DURATION_S,
        "silent_segments": silent_segments,
        "total_silence_s": round(total_silence, 2),
        "silence_ratio": round(total_silence / duration_s, 4) if duration_s else 0.0,
        "max_silence_s": round(max_silence, 2),
    }

    try:
        meter = pyln.Meter(sample_rate)
        raw_lufs = meter.integrated_loudness(audio_float)
        integrated_lufs = round(float(raw_lufs), 2) if math.isfinite(raw_lufs) else None
    except Exception:
        integrated_lufs = None
    loudness_analysis = {
        "integrated_lufs": integrated_lufs,
        "measurement_standard": "ITU-R BS.1770 (pyloudnorm)",
    }

    return silence_analysis, loudness_analysis
