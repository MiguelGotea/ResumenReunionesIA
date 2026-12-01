"""
main.py — FastAPI app V2 (Murmullo: captación + cola secuencial + Groq/sherpa-onnx)

Endpoints de gestión de sesiones (X-Murmullo-Key):
    POST   /api/sessions
    GET    /api/sessions
    GET    /api/sessions/{session_id}
    GET    /api/sessions/{session_id}/result?format=json|md
    DELETE /api/sessions/{session_id}/audio

Endpoints de captación (token público de sesión):
    GET    /api/info/{token}
    POST   /api/fragmento/{token}
    POST   /api/estado/{token}
    POST   /api/finalizar/{token}
    POST   /api/reprocesar/{token}
    GET    /api/audio_descarga/{token}
    DELETE /api/audio/{session_id}

Administración interna:
    GET    /admin
    /api/admin/*   (X-Admin-Key)

Health y estáticos:
    GET    /health
    /              (StaticFiles app/static)
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Callable, Optional

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import admin_routes, audio as audio_module, auth, config, database, sessions
from .logger import get_logger

log = get_logger("main")

_SPANISH_STATE_MAP = {
    "created": "creada",
    "recording": "grabando",
    "paused": "pausada",
    "queued": "procesando",
    "transcribing": "procesando",
    "done": "completada",
    "error": "procesando",
}

_TERMINAL_STATES = {"queued", "transcribing", "done", "error"}


class CreateSessionBody(BaseModel):
    user_key: Optional[str] = None
    titulo: Optional[str] = None
    descripcion: Optional[str] = None


class UpdateEstadoBody(BaseModel):
    estado: str


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def create_app(
    *,
    db_path: Optional[Path] = None,
    audio_dir: Optional[Path] = None,
    jobs_dir: Optional[Path] = None,
    segmentation_model: Optional[Path] = None,
    embedding_model: Optional[Path] = None,
    base_public_url: Optional[str] = None,
    admin_panel_key: Optional[str] = None,
    seed_api_keys: Optional[list[dict]] = None,
    queue_processor: Optional[Callable] = None,
) -> FastAPI:
    """Factory de aplicación FastAPI para producción y pruebas aisladas."""
    resolved_db = db_path or config.DB_PATH
    resolved_audio = audio_dir or config.AUDIO_DIR
    resolved_jobs = jobs_dir or config.JOBS_DIR
    resolved_seg = segmentation_model or config.SHERPA_SEGMENTATION_MODEL
    resolved_emb = embedding_model or config.SHERPA_EMBEDDING_MODEL
    resolved_url = (base_public_url or config.BASE_PUBLIC_URL).rstrip("/")
    resolved_admin_key = admin_panel_key if admin_panel_key is not None else config.ADMIN_PANEL_KEY

    if seed_api_keys is None:
        seeds = []
        if config.MURMULLO_KEY_ERP:
            seeds.append({
                "id": "erp_pitaya",
                "api_key": config.MURMULLO_KEY_ERP,
                "source": "ERP_PITAYA",
                "description": "ERP Batidos Pitaya",
            })
        if config.MURMULLO_KEY_RELOJ:
            seeds.append({
                "id": "reloj_pitaya",
                "api_key": config.MURMULLO_KEY_RELOJ,
                "source": "RELOJ_PITAYA",
                "description": "App Wear OS Reloj Pitaya",
            })
    else:
        seeds = seed_api_keys

    session_queue = sessions.SessionQueue(
        db_path=resolved_db,
        jobs_root=resolved_jobs,
        segmentation_model=resolved_seg,
        embedding_model=resolved_emb,
        processor=queue_processor,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        resolved_audio.mkdir(parents=True, exist_ok=True)
        resolved_jobs.mkdir(parents=True, exist_ok=True)
        await database.init_db(resolved_db, seed_api_keys=seeds)
        await session_queue.start()
        yield
        await session_queue.stop()

    application = FastAPI(
        title="Murmullo — Resumen de Reuniones",
        description="Servicio autónomo de captación y transcripción de audio (V2)",
        version="2.0.0",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )

    require_api_key = auth.make_api_key_dependency(lambda: resolved_db)
    require_user_key = auth.make_user_key_dependency(lambda: resolved_db)
    static_dir = Path(__file__).parent / "static"

    application.include_router(
        admin_routes.build_admin_router(
            get_db_path=lambda: resolved_db,
            get_admin_key=lambda: resolved_admin_key,
            static_dir=static_dir,
        )
    )

    # ── Gestión de sesiones (multi-app con propiedad estricta por user_key) ───

    @application.post("/api/sessions")
    async def crear_sesion(
        body: CreateSessionBody,
        x_murmullo_user: Optional[str] = Header(None, alias="X-Murmullo-User"),
        api_rec: dict = Depends(require_api_key),
    ):
        raw_user_key = (body.user_key or x_murmullo_user or "").strip()
        if not raw_user_key:
            raise HTTPException(
                status_code=422,
                detail="user_key es obligatorio (en body.user_key o header X-Murmullo-User)",
            )
        valid_uk = await auth.validate_optional_user_key(resolved_db, raw_user_key)
        created = await sessions.create_session(
            resolved_db,
            resolved_audio,
            resolved_url,
            api_key_record=api_rec,
            user_key=valid_uk,
            titulo=body.titulo,
            descripcion=body.descripcion,
        )
        return JSONResponse(created)

    @application.get("/api/sessions")
    async def listar_sesiones(
        status: Optional[str] = Query(None),
        source: Optional[str] = Query(None),
        since: Optional[str] = Query(None),
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        _api_rec: dict = Depends(require_api_key),
        valid_uk: str = Depends(require_user_key),
    ):
        # Siempre filtra por `user_key` sin importar de qué `source` provenga la sesión.
        # Prohibido listar sesiones solo por `source`.
        rows, total = await database.list_sessions(
            resolved_db,
            source=source.strip() if source else None,
            user_key=valid_uk,
            status=status,
            since=since,
            limit=limit,
            offset=offset,
        )
        return JSONResponse({
            "sessions": [sessions.format_session_summary(r) for r in rows],
            "total": total,
        })

    @application.get("/api/sessions/{session_id}")
    async def detalle_sesion(
        session_id: str,
        _api_rec: dict = Depends(require_api_key),
        valid_uk: str = Depends(require_user_key),
    ):
        rec = await sessions.require_session_for_user(resolved_db, session_id, valid_uk)
        data = sessions.format_session_summary(rec)
        if rec["status"] == "done":
            data["result_urls"] = {
                "json": f"/api/sessions/{session_id}/result?format=json",
                "md": f"/api/sessions/{session_id}/result?format=md",
            }
        return JSONResponse(data)

    @application.get("/api/sessions/{session_id}/result")
    async def resultado_sesion(
        session_id: str,
        format: Optional[str] = Query(None, pattern="^(json|md)$"),
        _api_rec: dict = Depends(require_api_key),
        valid_uk: str = Depends(require_user_key),
    ):
        rec = await sessions.require_session_for_user(resolved_db, session_id, valid_uk)
        if rec["status"] != "done":
            raise HTTPException(
                status_code=409,
                detail=f"Resultado aún no disponible (status={rec['status']})",
            )

        json_path = Path(rec["result_json"]) if rec.get("result_json") else None
        md_path = Path(rec["result_md"]) if rec.get("result_md") else None
        if not json_path or not json_path.exists() or not md_path or not md_path.exists():
            raise HTTPException(status_code=404, detail="Archivos de resultado no encontrados en disco")

        await database.update_session_fields(
            resolved_db,
            session_id,
            client_retrieved=1,
            client_retrieved_at=_utc_now_iso(),
        )

        if format == "json":
            return FileResponse(
                json_path,
                media_type="application/json",
                filename=f"murmullo_{session_id}.json",
            )
        if format == "md":
            return FileResponse(
                md_path,
                media_type="text/markdown; charset=utf-8",
                filename=f"murmullo_{session_id}.md",
            )

        payload = json.loads(json_path.read_text(encoding="utf-8"))
        trans = payload.get("transcription", {})
        segs = trans.get("segments", [])
        words_count = sum(len(s.get("words", [])) for s in segs)

        return JSONResponse({
            "session_id": session_id,
            "status": rec["status"],
            "titulo": rec["titulo"],
            "source": rec["source"],
            "user_key": rec["user_key"],
            "result": {
                "json_url": f"/api/sessions/{session_id}/result?format=json",
                "md_url": f"/api/sessions/{session_id}/result?format=md",
                "summary": {
                    "duration_s": trans.get("duration_s", rec["duration_s"]),
                    "speakers_count": len(trans.get("speakers", [])),
                    "words_count": words_count,
                    "blocks_count": len(trans.get("blocks_10min", [])),
                },
            },
        })

    @application.delete("/api/sessions/{session_id}/audio")
    async def borrar_audio_sesion(
        session_id: str,
        _api_rec: dict = Depends(require_api_key),
        valid_uk: str = Depends(require_user_key),
    ):
        await sessions.require_session_for_user(resolved_db, session_id, valid_uk)
        borrado = audio_module.delete_audio(session_id, audio_root=resolved_audio)
        await database.update_session_fields(resolved_db, session_id, audio_deleted=1)
        return JSONResponse({
            "success": True,
            "borrado": borrado,
            "session_id": session_id,
            "mensaje": "Audio eliminado" if borrado else "La carpeta de audio ya no existía",
        })

    # ── Endpoints de captación (token público de sesión) ──────────────────────

    @application.get("/api/info/{token}")
    async def info_sesion(token: str):
        rec = await sessions.require_session_by_token(resolved_db, token)
        fragment_count = audio_module.get_fragment_count(rec["id"], audio_root=resolved_audio)
        return JSONResponse({
            "success": True,
            "session_id": rec["id"],
            "reunion_id": rec["id"],
            "titulo": rec.get("titulo") or "Reunión",
            "descripcion": rec.get("descripcion") or "",
            "estado": _SPANISH_STATE_MAP.get(rec["status"], rec["status"]),
            "status": rec["status"],
            "fragment_count": fragment_count,
        })

    @application.post("/api/fragmento/{token}")
    async def recibir_fragmento(
        token: str,
        chunk_number: int = Form(...),
        file: UploadFile = File(...),
    ):
        rec = await sessions.require_session_by_token(resolved_db, token)
        if rec["status"] in _TERMINAL_STATES:
            raise HTTPException(
                status_code=409,
                detail=f"No se puede agregar fragmentos: la sesión está en estado '{rec['status']}'",
            )

        data = await file.read()
        mime_type = file.content_type or "audio/webm"
        audio_module.save_fragment(rec["id"], chunk_number, data, mime_type, audio_root=resolved_audio)

        if rec["status"] in ("created", "paused"):
            await sessions.set_recording_state(resolved_db, rec, "grabando")

        fragment_count = audio_module.get_fragment_count(rec["id"], audio_root=resolved_audio)
        return JSONResponse({
            "success": True,
            "chunk_saved": chunk_number,
            "total_chunks": fragment_count,
            "size_bytes": len(data),
        })

    @application.post("/api/estado/{token}")
    async def actualizar_estado(token: str, body: UpdateEstadoBody):
        rec = await sessions.require_session_by_token(resolved_db, token)
        nuevo = body.estado
        if nuevo not in ("grabando", "pausada"):
            raise HTTPException(
                status_code=422,
                detail=f"Estado inválido: '{nuevo}'. Solo se acepta 'grabando' o 'pausada'.",
            )
        if rec["status"] in _TERMINAL_STATES:
            raise HTTPException(
                status_code=409,
                detail=f"La sesión ya finalizó (status='{rec['status']}')",
            )

        target_internal = "recording" if nuevo == "grabando" else "paused"
        if rec["status"] == target_internal:
            return JSONResponse({
                "success": True,
                "estado": nuevo,
                "session_id": rec["id"],
                "reunion_id": rec["id"],
                "idempotent": True,
            })

        await sessions.set_recording_state(resolved_db, rec, nuevo)
        return JSONResponse({
            "success": True,
            "estado": nuevo,
            "session_id": rec["id"],
            "reunion_id": rec["id"],
        })

    @application.post("/api/finalizar/{token}")
    async def finalizar_sesion(token: str):
        rec = await sessions.require_session_by_token(resolved_db, token)
        if rec["status"] not in ("created", "recording", "paused"):
            raise HTTPException(
                status_code=409,
                detail=f"No se puede finalizar: la sesión está en estado '{rec['status']}'",
            )

        qsize = await session_queue.enqueue(rec["id"])
        return JSONResponse({
            "success": True,
            "message": "Grabación finalizada y encolada para transcripción.",
            "session_id": rec["id"],
            "reunion_id": rec["id"],
            "queue_position": qsize,
        })

    @application.post("/api/reprocesar/{token}")
    async def reprocesar_sesion(
        token: str,
        _api_rec: dict = Depends(require_api_key),
        valid_uk: str = Depends(require_user_key),
    ):
        rec = await sessions.require_session_by_token(resolved_db, token)
        if not rec.get("user_key") or rec["user_key"] != valid_uk:
            raise HTTPException(status_code=403, detail="Sesión pertenece a otro usuario")
        if rec.get("audio_deleted"):
            raise HTTPException(status_code=409, detail="No se puede reprocesar: el audio fue borrado")

        qsize = await session_queue.enqueue(rec["id"])
        return JSONResponse({
            "success": True,
            "message": "Reprocesamiento encolado.",
            "session_id": rec["id"],
            "queue_position": qsize,
        })

    @application.get("/api/audio_descarga/{token}")
    async def descargar_audio(token: str):
        rec = await sessions.require_session_by_token(resolved_db, token)
        audio_path = audio_module.get_audio_path(rec["id"], audio_root=resolved_audio)
        if not audio_path:
            raise HTTPException(status_code=404, detail="Audio no encontrado o ya fue borrado.")

        ext_mime = {
            ".mp3": "audio/mpeg",
            ".wav": "audio/wav",
            ".flac": "audio/flac",
            ".webm": "audio/webm",
            ".m4a": "audio/mp4",
            ".mp4": "audio/mp4",
            ".ogg": "audio/ogg",
        }
        return FileResponse(
            audio_path,
            media_type=ext_mime.get(audio_path.suffix.lower(), "application/octet-stream"),
            filename=f"sesion_{rec['id']}{audio_path.suffix}",
        )

    @application.delete("/api/audio/{session_id}")
    async def borrar_audio_legacy(
        session_id: str,
        _api_rec: dict = Depends(require_api_key),
        valid_uk: str = Depends(require_user_key),
    ):
        await sessions.require_session_for_user(resolved_db, session_id, valid_uk)
        borrado = audio_module.delete_audio(session_id, audio_root=resolved_audio)
        await database.update_session_fields(resolved_db, session_id, audio_deleted=1)
        return JSONResponse({
            "success": True,
            "borrado": borrado,
            "session_id": session_id,
        })

    @application.get("/health")
    async def health():
        return JSONResponse({
            "status": "ok",
            "service": "resumen-reuniones-ia",
            "version": "2.0.0",
            "queue_size": session_queue.qsize(),
        })

    # Montar estáticos al final para no colisionar con rutas /api/*, /admin y /health
    application.mount("/", StaticFiles(directory=str(static_dir), html=True), name="static")
    return application


app = create_app()
