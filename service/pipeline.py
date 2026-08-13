"""Pipeline real (sin torch) para la demo local del flujo SPHERE/Highcut.

Reimplementa en Python "de servicio" lo que hoy son celdas de Notebooks 01-03.
`easyocr`/`openai-whisper` (torch) no tienen wheel para Python 3.13 en Mac Intel
en este entorno, así que OCR y transcripción usan reemplazos sin-torch con la
misma salida funcional: `rapidocr` (ONNXRuntime) y `faster-whisper`
(CTranslate2). El logo usa cv2.ORB, igual que Notebook 02, sin dependencia nueva.
Reusa rules/ tal cual (run_qc, normalize_codec) sin tocarlo.
"""
from __future__ import annotations

import base64
import math
import os
import subprocess
import threading
import uuid
from pathlib import Path
from typing import Any, Optional

import cv2
import imageio_ffmpeg
import numpy as np
import pyloudnorm as pyln
from pydantic import BaseModel
from scipy.io import wavfile

from rules.checks import normalize_codec
from rules.engine import run_qc
from rules.loaders import load_brief, load_profile

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
GEMINI_MODEL = "gemini-3.6-flash"
MAX_FRAMES_FOR_GEMINI = 30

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
_genai_client = None
_genai_client_checked = False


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


def _get_genai_client():
    """None si no hay GEMINI_API_KEY -- las reglas de Gemini quedan NOT_EVALUATED,
    nunca un error duro (mismo principio de degradación que el resto del pipeline)."""
    global _genai_client, _genai_client_checked
    if not _genai_client_checked:
        _genai_client_checked = True
        api_key = os.environ.get("GEMINI_API_KEY")
        if api_key:
            from google import genai

            _genai_client = genai.Client(api_key=api_key)
    return _genai_client


# ---- Schemas Pydantic para salida estructurada de Gemini (Interactions API) ----

class ProductDetection(BaseModel):
    identifiable: bool
    reasoning: str


class CompositionAnalysis(BaseModel):
    well_composed: bool
    reasoning: str
    issues: list[str]


class VisualGeminiAnalysis(BaseModel):
    product_detection: Optional[ProductDetection] = None
    composition_analysis: Optional[CompositionAnalysis] = None


class MusicVoiceAnalysis(BaseModel):
    narration_audible: bool
    reasoning: str


class MessageCompliance(BaseModel):
    compliant: bool
    reasoning: str
    matched_messages: list[str]
    missing_messages: list[str]


class BrandPositioning(BaseModel):
    compliant: bool
    reasoning: str


class DisclaimerCheck(BaseModel):
    required: bool
    found: bool
    matched_text: Optional[str] = None


class GuidelineCompliance(BaseModel):
    compliant: bool
    reasoning: str
    disclaimer_check: Optional[DisclaimerCheck] = None


class SemanticAnalysis(BaseModel):
    message_compliance: Optional[MessageCompliance] = None
    brand_positioning: Optional[BrandPositioning] = None
    guideline_compliance: Optional[GuidelineCompliance] = None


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
        speech_result = _transcribe(audio_path) if audio_present else None
        speech_summary, transcript_text = speech_result if speech_result else (None, "")

        profile = load_profile(PROFILE_PATH)
        brief = load_brief(BRIEF_PATH) if BRIEF_PATH.exists() else None

        _set_step(job_id, "ai")
        product_description = ((brief or {}).get("semantic") or {}).get("product_description")
        visual_ai = _analyze_visual_gemini(frame_paths, product_description)
        music_voice_analysis = _analyze_audio_gemini(audio_path) if audio_present else None
        ocr_lines = [t for f in frames_analysis for t in f.get("text", [])]
        semantic_ai = _analyze_semantic_gemini(ocr_lines, transcript_text, brief)

        _set_step(job_id, "report")
        visual_summary: dict[str, Any] = {"dominant_colors": dominant_colors, **text_summary, **visual_ai}
        if logo_detection is not None:
            visual_summary["logo_detection"] = logo_detection

        audio_summary: dict[str, Any] = {}
        if silence_analysis is not None:
            audio_summary["silence_analysis"] = silence_analysis
        if loudness_analysis is not None:
            audio_summary["loudness_analysis"] = loudness_analysis
        if speech_summary is not None:
            audio_summary.update(speech_summary)
        if music_voice_analysis is not None:
            audio_summary["music_voice_analysis"] = music_voice_analysis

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
            "audio": {"summary": audio_summary, "transcript": {"text": transcript_text}},
        }
        if semantic_ai:
            asset_knowledge["semantic"] = semantic_ai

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


def _transcribe(audio_path: Path) -> tuple[dict[str, Any], str] | None:
    model = _get_whisper_model()
    segments_iter, info = model.transcribe(str(audio_path), language=None)
    segments = list(segments_iter)
    text = " ".join(s.text.strip() for s in segments).strip()
    words = text.split()
    summary = {
        "language": info.language,
        "speech_detected": len(words) > 0,
        "word_count": len(words),
        "segments": len(segments),
    }
    return summary, text


def _analyze_visual_gemini(frame_paths: list[Path], product_description: str | None) -> dict[str, Any]:
    client = _get_genai_client()
    if client is None or not frame_paths:
        return {}

    want_product = bool(product_description and product_description.strip())
    prompt_parts = [
        "Eres un revisor de QC visual para creatividades publicitarias de video.",
        f"Se te muestran {len(frame_paths)} frames extraídos del video (1 por segundo aprox).",
        "",
        "## Evaluación: composición y legibilidad general",
        "Evalúa la composición general de los frames (encuadre, jerarquía visual, "
        "legibilidad más allá del conteo de palabras). Completa 'composition_analysis': "
        "well_composed=true si la composición es adecuada para una pieza publicitaria; "
        "issues con una lista breve de problemas encontrados (vacía si no hay problemas).",
    ]
    if want_product:
        prompt_parts += [
            "",
            "## Evaluación: identificabilidad del producto",
            f'Producto anunciado según el brief: "{product_description}"',
            "Completa 'product_detection': identifiable=true si el producto descrito es "
            "visualmente identificable en los frames mostrados.",
        ]
    else:
        prompt_parts.append("\nDeja 'product_detection' en null -- no se pidió esta evaluación.")

    image_parts = []
    for p in frame_paths[:MAX_FRAMES_FOR_GEMINI]:
        with open(p, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("ascii")
        image_parts.append({"type": "image", "data": b64, "mime_type": "image/jpeg"})

    try:
        interaction = client.interactions.create(
            model=GEMINI_MODEL,
            input=[*image_parts, {"type": "text", "text": "\n".join(prompt_parts)}],
            response_format=[{
                "type": "text",
                "mime_type": "application/json",
                "schema": VisualGeminiAnalysis.model_json_schema(),
            }],
        )
        parsed = VisualGeminiAnalysis.model_validate_json(interaction.output_text)
    except Exception as e:
        print(f"⚠️ Análisis visual por Gemini omitido por error: {e}")
        return {}

    result: dict[str, Any] = {}
    if parsed.composition_analysis is not None:
        result["composition_analysis"] = parsed.composition_analysis.model_dump()
    if want_product and parsed.product_detection is not None:
        result["product_detection"] = parsed.product_detection.model_dump()
    return result


def _analyze_audio_gemini(audio_path: Path) -> dict[str, Any] | None:
    client = _get_genai_client()
    if client is None:
        return None

    with open(audio_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    prompt = (
        "Eres un revisor de QC de audio para creatividades publicitarias de video. "
        "Escucha el audio adjunto y evalúa el balance entre música/efectos de fondo y "
        "voz/narración. Completa 'narration_audible': true si la voz/narración se escucha "
        "claramente por encima de la música o el sonido ambiente en todo momento relevante; "
        "false si la música la opaca en algún tramo significativo."
    )
    try:
        interaction = client.interactions.create(
            model=GEMINI_MODEL,
            input=[
                {"type": "audio", "data": b64, "mime_type": "audio/wav"},
                {"type": "text", "text": prompt},
            ],
            response_format=[{
                "type": "text",
                "mime_type": "application/json",
                "schema": MusicVoiceAnalysis.model_json_schema(),
            }],
        )
        parsed = MusicVoiceAnalysis.model_validate_json(interaction.output_text)
    except Exception as e:
        print(f"⚠️ Análisis música/voz por Gemini omitido por error: {e}")
        return None

    return parsed.model_dump()


def _analyze_semantic_gemini(ocr_lines: list[str], transcript_text: str, brief: dict[str, Any] | None) -> dict[str, Any]:
    client = _get_genai_client()
    if client is None:
        return {}

    semantic_cfg = (brief or {}).get("semantic") or {}
    legal_cfg = (brief or {}).get("legal") or {}
    key_messages = semantic_cfg.get("key_messages") or []
    brand_positioning_statement = semantic_cfg.get("brand_positioning_statement")
    guidelines_text = semantic_cfg.get("guidelines_text")
    disclaimer_required = legal_cfg.get("disclaimer_required")
    disclaimer_text_contains = legal_cfg.get("disclaimer_text_contains") or []

    want_message = bool(key_messages)
    want_brand = bool(brand_positioning_statement)
    want_guideline = bool(guidelines_text) or bool(disclaimer_required)
    if not (want_message or want_brand or want_guideline):
        return {}

    prompt_parts = [
        "Eres un revisor de cumplimiento de marca para creatividades publicitarias de video.",
        "Texto detectado por OCR en los frames del video:",
        "\n".join(f"- {t}" for t in ocr_lines) or "(sin texto OCR detectado)",
        "",
        "Transcripción del audio:",
        transcript_text or "(sin transcripción)",
        "",
    ]
    if want_message:
        prompt_parts += [
            "## Evaluación 1: cumplimiento de mensaje",
            "Mensajes clave que el brief exige comunicar:",
            "\n".join(f"- {m}" for m in key_messages),
            "Completa 'message_compliance': compliant=true si el OCR+transcripción comunican "
            "razonablemente estos mensajes (no requiere texto literal exacto); matched_messages "
            "con los detectados, missing_messages con los que no.",
            "",
        ]
    if want_brand:
        prompt_parts += [
            "## Evaluación 2: posicionamiento de marca",
            f'Statement de posicionamiento de marca del brief: "{brand_positioning_statement}"',
            "Completa 'brand_positioning': compliant=true si el tono/mensaje comunicado es "
            "consistente con ese posicionamiento.",
            "",
        ]
    if want_guideline:
        prompt_parts.append("## Evaluación 3: cumplimiento de lineamientos")
        if guidelines_text:
            prompt_parts.append(f'Lineamientos generales del brief: "{guidelines_text}"')
        if disclaimer_required:
            prompt_parts.append(
                "Este brief EXIGE un disclaimer legal. Frases aproximadas que debería contener "
                f"(no exactas): {disclaimer_text_contains or '(no especificadas; solo verificar que exista algún disclaimer)'}"
            )
        prompt_parts.append(
            "Completa 'guideline_compliance': compliant=true si se cumplen los lineamientos Y "
            "(si aplica) el disclaimer. Completa 'disclaimer_check' SOLO si se pidió evaluar un "
            "disclaimer arriba (required según si el brief lo exige, found=true si el "
            "OCR/transcript contiene un disclaimer razonablemente equivalente, matched_text con "
            "el texto encontrado o null)."
        )
    prompt_parts.append(
        "\nIMPORTANTE: completa SOLO los campos de las evaluaciones solicitadas arriba; deja los "
        "demás campos del JSON en null."
    )

    try:
        interaction = client.interactions.create(
            model=GEMINI_MODEL,
            input="\n".join(prompt_parts),
            response_format=[{
                "type": "text",
                "mime_type": "application/json",
                "schema": SemanticAnalysis.model_json_schema(),
            }],
        )
        parsed = SemanticAnalysis.model_validate_json(interaction.output_text)
    except Exception as e:
        print(f"⚠️ Análisis semántico por Gemini omitido por error: {e}")
        return {}

    result: dict[str, Any] = {}
    if want_message and parsed.message_compliance is not None:
        result["message_compliance"] = parsed.message_compliance.model_dump()
    if want_brand and parsed.brand_positioning is not None:
        result["brand_positioning"] = parsed.brand_positioning.model_dump()
    if want_guideline and parsed.guideline_compliance is not None:
        result["guideline_compliance"] = parsed.guideline_compliance.model_dump()
    return result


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
