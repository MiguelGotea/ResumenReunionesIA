"""
auth.py — Autenticación por API Key de herramienta, user_key opcional y clave Admin.
"""

from __future__ import annotations

import hmac
from pathlib import Path
from typing import Callable, Optional

from fastapi import Header, HTTPException, Query

from . import database


def make_api_key_dependency(get_db_path: Callable[[], Path]):
    """Crea la dependencia FastAPI para validar `X-Murmullo-Key`."""

    async def require_api_key(
        x_murmullo_key: Optional[str] = Header(None, alias="X-Murmullo-Key"),
    ) -> dict:
        if not x_murmullo_key:
            raise HTTPException(status_code=401, detail="Header X-Murmullo-Key requerido")
        rec = await database.get_api_key_record(get_db_path(), x_murmullo_key.strip())
        if not rec:
            raise HTTPException(status_code=401, detail="X-Murmullo-Key inválido o inactivo")
        return rec

    return require_api_key


def make_user_key_dependency(get_db_path: Callable[[], Path]):
    """
    Crea la dependencia FastAPI para exigir una `user_key` válida
    (vía header `X-Murmullo-User` o query `?user_key=`).
    """

    async def require_user_key(
        x_murmullo_user: Optional[str] = Header(None, alias="X-Murmullo-User"),
        user_key: Optional[str] = Query(None),
    ) -> str:
        raw = (x_murmullo_user or user_key or "").strip()
        if not raw:
            raise HTTPException(
                status_code=401,
                detail="Se requiere user_key (header X-Murmullo-User o query user_key). "
                       "No se permite listar sesiones solo por source.",
            )
        user = await database.get_user_by_key(get_db_path(), raw)
        if not user:
            raise HTTPException(status_code=403, detail="user_key no encontrada o inactiva")
        return raw

    return require_user_key


def make_admin_key_dependency(get_admin_key: Callable[[], str]):
    """Crea la dependencia FastAPI para proteger rutas `/api/admin/*`."""

    async def require_admin_key(
        x_admin_key: Optional[str] = Header(None, alias="X-Admin-Key"),
    ) -> None:
        expected = get_admin_key()
        if not expected:
            raise HTTPException(status_code=503, detail="ADMIN_PANEL_KEY no configurada en el servidor")
        if not x_admin_key or not hmac.compare_digest(x_admin_key.strip(), expected):
            raise HTTPException(status_code=401, detail="X-Admin-Key inválido")

    return require_admin_key


async def validate_optional_user_key(db_path: Path, user_key: Optional[str]) -> Optional[str]:
    """Valida que `user_key` exista y esté activa si fue proporcionada."""
    if not user_key:
        return None
    cleaned = user_key.strip()
    if not cleaned:
        return None
    user = await database.get_user_by_key(db_path, cleaned)
    if not user:
        raise HTTPException(status_code=404, detail="user_key no encontrada o inactiva")
    return cleaned
