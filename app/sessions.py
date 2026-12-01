"""
sessions.py — Lógica de negocio de sesiones y cola secuencial de transcripción.

Si llegan múltiples sesiones al mismo tiempo, todas entran a una cola
secuencial (`asyncio.Queue`) y se procesan de una en una. Dentro de cada
sesión, `transcriber.py` envía los fragmentos FLAC en paralelo usando
distintos tokens de Groq en rotación alfabética por ronda.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
import shutil
import subprocess
from typing import Awaitable, Callable, Optional
import uuid

from fastapi import HTTPException

from . import database, transcriber
from .logger import get_logger

log = get_logger("sessions")

_FFMPEG_CONCAT_EXTS = {"mp4", "m4a", "aac", "mp3", "ogg"}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def concatenate_session_dir(audio_dir: Path) -> Path:
    """
    Concatena `chunk_*.*` en `audio_dir` generando un archivo continuo para
    transcripción sin perder calidad (mantiene stream webm o concatena mp4/m4a).
    Si ya existe `final.*`, lo devuelve directamente si no hay nuevos chunks.
    """
    fragments = sorted(audio_dir.glob("chunk_*.*"))
    if not fragments:
        for candidate in ("final.wav", "final.flac", "final.mp3", "final.webm", "final.m4a"):
            p = audio_dir / candidate
            if p.exists():
                return p
        raise RuntimeError(f"No hay fragmentos ni audio final en {audio_dir}")

    first_ext = fragments[0].suffix.lstrip(".").lower()
    out_path = audio_dir / f"final.{first_ext}"

    if first_ext in _FFMPEG_CONCAT_EXTS:
        concat_list = audio_dir / "concat_list.txt"
        with open(concat_list, "w", encoding="utf-8") as f:
            for frag in fragments:
                escaped = str(frag).replace("'", "'\\''")
                f.write(f"file '{escaped}'\n")
        try:
            subprocess.run(
                [
                    "ffmpeg", "-y",
                    "-f", "concat", "-safe", "0",
                    "-i", str(concat_list),
                    "-c", "copy",
                    str(out_path),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        finally:
            concat_list.unlink(missing_ok=True)
    else:
        with open(out_path, "wb") as outfile:
            for frag in fragments:
                with open(frag, "rb") as infile:
                    shutil.copyfileobj(infile, outfile)

    return out_path


async def create_session(
    db_path: Path,
    audio_root: Path,
    base_public_url: str,
    *,
    api_key_record: dict,
    user_key: Optional[str] = None,
    titulo: Optional[str] = None,
    descripcion: Optional[str] = None,
) -> dict:
    """Crea una nueva sesión en SQLite y prepara su carpeta de audio."""
    session_id = str(uuid.uuid4())
    token = secrets.token_hex(24)
    session_audio_dir = audio_root / session_id
    session_audio_dir.mkdir(parents=True, exist_ok=True)

    rec = await database.insert_session(
        db_path,
        {
            "id": session_id,
            "token": token,
            "source": api_key_record["source"],
            "api_key_id": api_key_record["id"],
            "user_key": user_key,
            "titulo": (titulo or "").strip() or None,
            "descripcion": (descripcion or "").strip() or None,
            "status": "created",
            "audio_dir": str(session_audio_dir),
        },
    )

    recording_url = f"{base_public_url.rstrip('/')}/?token={token}"
    return {
        "session_id": rec["id"],
        "token": rec["token"],
        "source": rec["source"],
        "user_key": rec["user_key"],
        "recording_url": recording_url,
        "status": rec["status"],
    }


async def require_session_by_token(db_path: Path, token: str) -> dict:
    """Obtiene una sesión por token público o lanza HTTPException."""
    if not token or len(token) < 20:
        raise HTTPException(status_code=422, detail="Token de sesión inválido")
    rec = await database.get_session_by_token(db_path, token)
    if not rec:
        raise HTTPException(status_code=404, detail="Sesión no encontrada")
    return rec


async def require_session_for_user(db_path: Path, session_id: str, user_key: str) -> dict:
    """Obtiene una sesión verificando que pertenezca al `user_key` dueño (sin importar el source)."""
    rec = await database.get_session_by_id(db_path, session_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Sesión no encontrada")
    if not rec.get("user_key") or rec["user_key"] != user_key:
        raise HTTPException(status_code=403, detail="Sesión pertenece a otro usuario")
    return rec


async def set_recording_state(db_path: Path, session: dict, new_state: str) -> dict:
    """Actualiza estado de grabación (`grabando` | `pausada`) de forma idempotente."""
    normalized = "recording" if new_state in ("grabando", "recording") else "paused"
    updates: dict = {"status": normalized}
    if normalized == "recording" and not session.get("recording_started_at"):
        updates["recording_started_at"] = _utc_now_iso()
    return await database.update_session_fields(db_path, session["id"], **updates)


def format_session_summary(rec: dict) -> dict:
    """Serializa una fila de `sessions` al formato público de listado/detalle."""
    speakers = None
    if rec.get("speakers"):
        try:
            speakers = json.loads(rec["speakers"])
        except Exception:
            speakers = None

    return {
        "session_id": rec["id"],
        "token": rec["token"],
        "source": rec["source"],
        "user_key": rec["user_key"],
        "titulo": rec["titulo"],
        "descripcion": rec["descripcion"],
        "status": rec["status"],
        "duration_s": rec["duration_s"],
        "speakers": speakers,
        "audio_chunks_flac": rec.get("audio_chunks_flac") or 0,
        "audio_deleted": bool(rec.get("audio_deleted")),
        "transcription_error": rec.get("transcription_error"),
        "created_at": rec["created_at"],
        "finalized_at": rec.get("finalized_at"),
        "transcribed_at": rec.get("transcribed_at"),
        "client_retrieved": bool(rec.get("client_retrieved")),
    }


class SessionQueue:
    """
    Cola secuencial de sesiones de transcripción.
    Garantiza que solo se procese 1 sesión a la vez (cuidando memoria ONNX),
    sin bloquear la recepción de nuevos chunks o sesiones.
    """

    def __init__(
        self,
        db_path: Path,
        jobs_root: Path,
        segmentation_model: Path,
        embedding_model: Path,
        processor: Optional[Callable[[str], Awaitable[None]]] = None,
    ):
        self.db_path = db_path
        self.jobs_root = jobs_root
        self.segmentation_model = segmentation_model
        self.embedding_model = embedding_model
        self._custom_processor = processor
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._enqueued: set[str] = set()
        self._worker_task: Optional[asyncio.Task] = None
        self._active_lock = asyncio.Lock()

    async def start(self) -> None:
        """Arranca el worker y re-encola sesiones pendientes tras un reinicio."""
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._worker_loop(), name="session-queue-worker")
            pending_ids = await database.list_pending_queue_sessions(self.db_path)
            for sid in pending_ids:
                await self.enqueue(sid, mark_queued=False)
            if pending_ids:
                log.info(f"Re-encoladas {len(pending_ids)} sesiones pendientes tras arranque.")

    async def stop(self) -> None:
        """Detiene limpiamente el worker de cola."""
        if self._worker_task and not self._worker_task.done():
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass

    async def enqueue(self, session_id: str, *, mark_queued: bool = True) -> int:
        """Agrega una sesión a la cola (idempotente si ya está en cola)."""
        if mark_queued:
            await database.update_session_fields(
                self.db_path,
                session_id,
                status="queued",
                finalized_at=_utc_now_iso(),
                transcription_error=None,
            )
        if session_id not in self._enqueued:
            self._enqueued.add(session_id)
            await self._queue.put(session_id)
            log.info(f"[session {session_id}] Encolada (pendientes en cola: {self._queue.qsize()})")
        return self._queue.qsize()

    def qsize(self) -> int:
        return self._queue.qsize()

    async def _worker_loop(self) -> None:
        while True:
            session_id = await self._queue.get()
            try:
                async with self._active_lock:
                    if self._custom_processor is not None:
                        await self._custom_processor(session_id)
                    else:
                        await self._process_session(session_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.error(f"[session {session_id}] Error no controlado en worker de cola: {exc}")
            finally:
                self._enqueued.discard(session_id)
                self._queue.task_done()

    async def _process_session(self, session_id: str) -> None:
        session = await database.get_session_by_id(self.db_path, session_id)
        if not session:
            log.warning(f"[session {session_id}] No encontrada en DB al desencolar.")
            return

        await database.update_session_fields(
            self.db_path,
            session_id,
            status="transcribing",
            transcription_error=None,
        )

        try:
            audio_dir = Path(session["audio_dir"])
            input_audio = await asyncio.to_thread(concatenate_session_dir, audio_dir)
            await database.update_session_fields(self.db_path, session_id, audio_path=str(input_audio))

            out_dir = self.jobs_root / session_id

            def _acquire(excluded: Optional[set[str]] = None):
                return database.acquire_groq_token_sync(self.db_path, exclude_ids=excluded)

            def _report_err(token_id: str, status_code: Optional[int], msg: str):
                database.report_groq_token_error_sync(self.db_path, token_id, status_code, msg)

            summary = await asyncio.to_thread(
                transcriber.transcribe_audio_file,
                input_audio_path=input_audio,
                output_dir=out_dir,
                segmentation_model=self.segmentation_model,
                embedding_model=self.embedding_model,
                acquire_token=_acquire,
                report_token_error=_report_err,
                session_meta={
                    "session_id": session_id,
                    "source": session["source"],
                    "user_key": session.get("user_key"),
                    "titulo": session.get("titulo"),
                    "created_at": session.get("created_at"),
                },
            )

            await database.update_session_fields(
                self.db_path,
                session_id,
                status="done",
                result_json=str(summary["json_path"]),
                result_md=str(summary["md_path"]),
                duration_s=summary["duration_s"],
                speakers=summary["speakers"],
                groq_tokens_used=summary["tokens_used"],
                audio_chunks_flac=summary["chunks_count"],
                transcribed_at=_utc_now_iso(),
            )
            log.info(
                f"[session {session_id}] Transcripción completada "
                f"({summary['duration_s']:.1f}s, {len(summary['speakers'])} hablantes)"
            )
        except Exception as exc:
            log.error(f"[session {session_id}] Error en transcripción: {exc}")
            await database.update_session_fields(
                self.db_path,
                session_id,
                status="error",
                transcription_error=str(exc)[:1000],
            )
