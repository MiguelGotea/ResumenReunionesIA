"""
audio.py — Manejo de fragmentos de audio en disco por sesión.
"""

from __future__ import annotations

from pathlib import Path
import shutil
from typing import Optional

from . import config
from .logger import get_logger

log = get_logger("audio")

_MIME_EXT = {
    "audio/webm": "webm",
    "audio/ogg": "ogg",
    "audio/mp4": "mp4",
    "audio/m4a": "m4a",
    "audio/x-m4a": "m4a",
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "video/webm": "webm",
    "application/octet-stream": "webm",
}


def session_dir(session_id: str | int, audio_root: Optional[Path] = None) -> Path:
    root = audio_root or config.AUDIO_DIR
    d = root / str(session_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def save_fragment(
    session_id: str | int,
    chunk_number: int,
    data: bytes,
    mime_type: str = "audio/webm",
    audio_root: Optional[Path] = None,
) -> Path:
    """Guarda un fragmento en AUDIO_DIR/<session_id>/chunk_<NNNN>.<ext>."""
    base_mime = (mime_type or "audio/webm").split(";")[0].strip().lower()
    ext = _MIME_EXT.get(base_mime, "webm")
    fname = f"chunk_{chunk_number:04d}.{ext}"
    path = session_dir(session_id, audio_root) / fname

    with open(path, "wb") as f:
        f.write(data)

    log.info(f"[session {session_id}] Fragmento guardado: {fname} ({len(data) / 1024:.1f} KB)")
    return path


def get_fragment_count(session_id: str | int, audio_root: Optional[Path] = None) -> int:
    """Retorna el número de fragmentos guardados para la sesión."""
    root = audio_root or config.AUDIO_DIR
    d = root / str(session_id)
    if not d.exists():
        return 0
    return len(list(d.glob("chunk_*.*")))


def delete_audio(session_id: str | int, audio_root: Optional[Path] = None) -> bool:
    """Borra la carpeta completa de audio de una sesión."""
    root = audio_root or config.AUDIO_DIR
    d = root / str(session_id)
    if d.exists():
        shutil.rmtree(d)
        log.info(f"[session {session_id}] Carpeta de audio eliminada: {d}")
        return True
    log.warning(f"[session {session_id}] Carpeta de audio no encontrada: {d}")
    return False


def get_audio_path(session_id: str | int, audio_root: Optional[Path] = None) -> Optional[Path]:
    """Retorna la ruta de audio final si existe."""
    root = audio_root or config.AUDIO_DIR
    d = root / str(session_id)
    for name in ("final.wav", "final.flac", "final.mp3", "final.webm", "final.m4a", "final.mp4", "final.ogg"):
        p = d / name
        if p.exists():
            return p
    return None
