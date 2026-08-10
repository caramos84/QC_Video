# Demo local: pipeline real fuera de Colab

Sirve el flujo de 3 pantallas (`static/sphere_flow.html`: subir → procesando →
resultados) contra un servicio FastAPI que corre el pipeline real — no un mock —
y llama a `rules.engine.run_qc()` tal cual, sin tocar `rules/`.

## Uso

```bash
pip install -e ".[service]"
uvicorn service.app:app --host 127.0.0.1 --port 8420
```

Abrir `http://127.0.0.1:8420`. Perfil fijo (`meta_instagram_reels`) y brief fijo
(`samples/briefs/example_campaign_brief.yaml`) para esta primera versión — sin
selector en la UI todavía.

## Qué corre de verdad y qué no

| Señal | Cómo | Nota |
|---|---|---|
| Frames, metadata técnica, color dominante | `cv2` | igual que Notebooks 01/02 |
| OCR (texto, CTA) | `rapidocr` (ONNXRuntime) | reemplazo de `easyocr` |
| Logo (ORB, con imagen de referencia opcional) | `cv2.ORB` | igual que Notebook 02 |
| Transcripción, idioma, conteo de palabras | `faster-whisper` (CTranslate2) | reemplazo de `openai-whisper` |
| Silencios, loudness | `scipy` + `pyloudnorm` | igual que Notebook 03 |
| `SEMANTICA_*`, `VISUAL_PRODUCT_DETECTION`, `VISUAL_COMPOSITION`, `SONORA_MUSIC_VS_VOICE` | — | **no implementado acá** — necesitan Gemini, quedan `NOT_EVALUATED` por diseño |

**Por qué `rapidocr`/`faster-whisper` y no `easyocr`/`openai-whisper` (como los
notebooks):** ambos dependen de `torch`, que no publica wheel para Python 3.13 en
Mac Intel (x86_64) — no hay forma de instalarlo en este entorno, no fue una
elección de arquitectura. Producen el mismo contrato de datos
(`visual.frames[]`, `audio.summary.language/word_count/speech_detected`) que
consumen los mismos `check_*` de `rules/checks.py`; en una máquina con torch
disponible (Apple Silicon, o cualquier Linux/Windows con GPU) se podría volver a
`easyocr`/`openai-whisper` sin tocar `rules/` ni el resto del servicio.

## Qué falta para ser el servicio "real" del producto

- Conectar Gemini (semántica + producto/composición + música/voz) — falta
  `GEMINI_API_KEY`.
- Selector de profile/brief en la UI en vez de hardcodeado.
- `service/_jobs/` es un dict en memoria + carpeta en disco — sin persistencia
  real, sin auth, pensado para correr en localhost para una demo, no para
  desplegar.
