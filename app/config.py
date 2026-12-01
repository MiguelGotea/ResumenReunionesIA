"""
config.py — Configuración centralizada V2 desde variables de entorno.
"""

import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

# ── Directorios locales ──────────────────────────────────────
AUDIO_DIR = Path(os.getenv("AUDIO_DIR", str(BASE_DIR / "audio")))
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data")))
MODELS_DIR = Path(os.getenv("MODELS_DIR", str(BASE_DIR / "models")))
JOBS_DIR = Path(os.getenv("JOBS_DIR", str(BASE_DIR / "jobs")))

for _d in (AUDIO_DIR, DATA_DIR, MODELS_DIR, JOBS_DIR):
    _d.mkdir(parents=True, exist_ok=True)

DB_PATH = Path(os.getenv("DB_PATH", str(DATA_DIR / "murmullo.db")))

# ── URL pública del servicio ─────────────────────────────────
BASE_PUBLIC_URL = os.getenv("BASE_PUBLIC_URL", "https://murmullo.gotealoayza.com").rstrip("/")

# ── API Keys semilla por herramienta (sincronizadas al arranque) ──
MURMULLO_KEY_ERP = os.getenv("MURMULLO_KEY_ERP", "").strip()
MURMULLO_KEY_RELOJ = os.getenv("MURMULLO_KEY_RELOJ", "").strip()

# ── Panel de Administración (/admin) ─────────────────────────
ADMIN_PANEL_KEY = os.getenv("ADMIN_PANEL_KEY", "").strip()

# ── Modelos ONNX para diarización local (sherpa-onnx) ────────
_seg_default = MODELS_DIR / "sherpa-onnx-pyannote-segmentation-3-0" / "model.int8.onnx"
if not _seg_default.exists():
    _seg_alt = MODELS_DIR / "sherpa-onnx-pyannote-segmentation-3-0" / "model.onnx"
    if _seg_alt.exists():
        _seg_default = _seg_alt

SHERPA_SEGMENTATION_MODEL = Path(os.getenv("SHERPA_SEGMENTATION_MODEL", str(_seg_default)))
SHERPA_EMBEDDING_MODEL = Path(
    os.getenv("SHERPA_EMBEDDING_MODEL", str(MODELS_DIR / "nemo_en_titanet_small.onnx"))
)

# ── Servidor ─────────────────────────────────────────────────
PORT = int(os.getenv("PORT", "8888"))
