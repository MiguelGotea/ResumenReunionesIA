"""
admin_routes.py — Endpoints administrativos internos (/admin y /api/admin/*)
para gestionar `users` (`user_key`), `groq_tokens` (name, email, api_key) y `api_keys`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from . import auth, database


class CreateUserBody(BaseModel):
    description: str


class ToggleActiveBody(BaseModel):
    active: bool


class CreateGroqTokenBody(BaseModel):
    name: str
    email: str
    api_key: str


class UpdateGroqTokenBody(BaseModel):
    active: Optional[bool] = None
    clear_cooldown: bool = False
    name: Optional[str] = None
    email: Optional[str] = None


class CreateApiKeyBody(BaseModel):
    source: str
    description: str = ""


def _mask_key(raw: str) -> str:
    if len(raw) <= 10:
        return "***"
    return f"{raw[:6]}...{raw[-4:]}"


def build_admin_router(
    get_db_path: Callable[[], Path],
    get_admin_key: Callable[[], str],
    static_dir: Path,
) -> APIRouter:
    """Construye el router de administración protegido por `X-Admin-Key`."""
    require_admin = auth.make_admin_key_dependency(get_admin_key)
    router = APIRouter()

    @router.get("/admin", include_in_schema=False)
    async def admin_page():
        admin_html = static_dir / "admin.html"
        if not admin_html.exists():
            raise HTTPException(status_code=404, detail="admin.html no encontrado")
        return FileResponse(admin_html, media_type="text/html")

    # ── Usuarios (user_key) ──────────────────────────────────────────────────

    @router.get("/api/admin/users", dependencies=[Depends(require_admin)])
    async def list_users():
        rows = await database.list_users(get_db_path())
        return {"users": rows}

    @router.post("/api/admin/users", dependencies=[Depends(require_admin)])
    async def create_user(body: CreateUserBody):
        if not body.description.strip():
            raise HTTPException(status_code=422, detail="La descripción es requerida")
        user = await database.create_user(get_db_path(), body.description)
        return {"user": user}

    @router.patch("/api/admin/users/{user_id}", dependencies=[Depends(require_admin)])
    async def toggle_user(user_id: str, body: ToggleActiveBody):
        user = await database.set_user_active(get_db_path(), user_id, body.active)
        if not user:
            raise HTTPException(status_code=404, detail="Usuario no encontrado")
        return {"user": user}

    # ── Tokens de Groq (name, email, api_key) ────────────────────────────────

    @router.get("/api/admin/groq-tokens", dependencies=[Depends(require_admin)])
    async def list_groq_tokens():
        rows = await database.list_groq_tokens(get_db_path())
        safe_rows = []
        for r in rows:
            item = dict(r)
            item["api_key_masked"] = _mask_key(item.pop("api_key", ""))
            safe_rows.append(item)
        return {"tokens": safe_rows}

    @router.post("/api/admin/groq-tokens", dependencies=[Depends(require_admin)])
    async def create_groq_token(body: CreateGroqTokenBody):
        if not body.name.strip() or not body.email.strip() or not body.api_key.strip():
            raise HTTPException(status_code=422, detail="name, email y api_key son requeridos")
        try:
            row = await database.create_groq_token(
                get_db_path(), body.name, body.email, body.api_key
            )
        except Exception as exc:
            raise HTTPException(status_code=409, detail=f"No se pudo registrar token: {exc}")
        row["api_key_masked"] = _mask_key(row.pop("api_key", ""))
        return {"token": row}

    @router.patch("/api/admin/groq-tokens/{token_id}", dependencies=[Depends(require_admin)])
    async def update_groq_token(token_id: str, body: UpdateGroqTokenBody):
        row = await database.update_groq_token(
            get_db_path(),
            token_id,
            active=body.active,
            clear_cooldown=body.clear_cooldown,
            name=body.name,
            email=body.email,
        )
        if not row:
            raise HTTPException(status_code=404, detail="Token no encontrado")
        row["api_key_masked"] = _mask_key(row.pop("api_key", ""))
        return {"token": row}

    @router.delete("/api/admin/groq-tokens/{token_id}", dependencies=[Depends(require_admin)])
    async def delete_groq_token(token_id: str):
        deleted = await database.delete_groq_token(get_db_path(), token_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Token no encontrado")
        return {"deleted": True, "token_id": token_id}

    # ── Herramientas / Sources (api_keys) ────────────────────────────────────

    @router.get("/api/admin/api-keys", dependencies=[Depends(require_admin)])
    async def list_api_keys():
        rows = await database.list_api_keys(get_db_path())
        return {"api_keys": rows}

    @router.post("/api/admin/api-keys", dependencies=[Depends(require_admin)])
    async def create_api_key(body: CreateApiKeyBody):
        if not body.source.strip():
            raise HTTPException(status_code=422, detail="source es requerido")
        try:
            rec = await database.create_api_key(get_db_path(), body.source, body.description)
        except Exception as exc:
            raise HTTPException(status_code=409, detail=f"No se pudo crear API key: {exc}")
        return {"api_key": rec}

    @router.patch("/api/admin/api-keys/{key_id}", dependencies=[Depends(require_admin)])
    async def toggle_api_key(key_id: str, body: ToggleActiveBody):
        rec = await database.set_api_key_active(get_db_path(), key_id, body.active)
        if not rec:
            raise HTTPException(status_code=404, detail="API key no encontrada")
        return {"api_key": rec}

    return router
