"""
database.py — Capa de persistencia SQLite para Murmullo (V2)

Tablas:
  - api_keys    : llaves por herramienta/aplicación (source: ERP_PITAYA, RELOJ_PITAYA, ...)
  - users       : llaves personales por usuario (user_key: uk_...)
  - groq_tokens : pool de cuentas Groq (name, email, api_key) con rotación equitativa diaria
  - sessions    : registro central de captación y transcripción
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
import sqlite3
from typing import Optional
import uuid

import aiosqlite

from .logger import get_logger
from .transcriber import GroqTokenCandidate

log = get_logger("database")

_SCHEMA_SQL = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS api_keys (
    id          TEXT PRIMARY KEY,
    api_key     TEXT UNIQUE NOT NULL,
    source      TEXT NOT NULL,
    description TEXT,
    active      INTEGER DEFAULT 1,
    created_at  TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS users (
    id          TEXT PRIMARY KEY,
    user_key    TEXT UNIQUE NOT NULL,
    description TEXT NOT NULL,
    active      INTEGER DEFAULT 1,
    created_at  TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS groq_tokens (
    id                  TEXT PRIMARY KEY,
    name                TEXT NOT NULL,
    email               TEXT NOT NULL,
    api_key             TEXT UNIQUE NOT NULL,
    active              INTEGER DEFAULT 1,
    last_used_date      TEXT,
    uses_today          INTEGER DEFAULT 0,
    total_uses          INTEGER DEFAULT 0,
    last_used_at        TEXT,
    cooldown_until      TEXT,
    last_error          TEXT,
    created_at          TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS sessions (
    id                   TEXT PRIMARY KEY,
    token                TEXT UNIQUE NOT NULL,
    source               TEXT NOT NULL,
    api_key_id           TEXT NOT NULL,
    user_key             TEXT,
    titulo               TEXT,
    descripcion          TEXT,
    status               TEXT DEFAULT 'created',
    audio_dir            TEXT,
    audio_path           TEXT,
    audio_deleted        INTEGER DEFAULT 0,
    result_json          TEXT,
    result_md            TEXT,
    transcription_error  TEXT,
    duration_s           REAL,
    speakers             TEXT,
    model_used           TEXT DEFAULT 'groq:whisper-large-v3-turbo+sherpa-onnx',
    groq_tokens_used     TEXT,
    audio_chunks_flac    INTEGER DEFAULT 0,
    created_at           TEXT DEFAULT (datetime('now')),
    recording_started_at TEXT,
    finalized_at         TEXT,
    transcribed_at       TEXT,
    client_retrieved     INTEGER DEFAULT 0,
    client_retrieved_at  TEXT,
    FOREIGN KEY (api_key_id) REFERENCES api_keys(id),
    FOREIGN KEY (user_key)   REFERENCES users(user_key)
);

CREATE INDEX IF NOT EXISTS idx_sessions_token      ON sessions(token);
CREATE INDEX IF NOT EXISTS idx_sessions_source     ON sessions(source, status);
CREATE INDEX IF NOT EXISTS idx_sessions_user_key   ON sessions(user_key, status);
CREATE INDEX IF NOT EXISTS idx_groq_rotation       ON groq_tokens(active, last_used_date, uses_today, name);
"""


def _utc_today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _utc_now_sqlite() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _row_to_dict(row: sqlite3.Row | aiosqlite.Row | None) -> Optional[dict]:
    if row is None:
        return None
    return dict(row)


async def init_db(db_path: Path, seed_api_keys: Optional[list[dict]] = None) -> None:
    """Inicializa el esquema SQLite en WAL mode y sincroniza llaves de herramientas."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(str(db_path)) as db:
        await db.executescript(_SCHEMA_SQL)
        if seed_api_keys:
            for item in seed_api_keys:
                key_val = (item.get("api_key") or "").strip()
                if not key_val:
                    continue
                await db.execute(
                    """
                    INSERT INTO api_keys (id, api_key, source, description, active)
                    VALUES (?, ?, ?, ?, 1)
                    ON CONFLICT(id) DO UPDATE SET
                        api_key = excluded.api_key,
                        source  = excluded.source,
                        description = excluded.description
                    """,
                    (item["id"], key_val, item["source"], item.get("description", "")),
                )
        await db.commit()
    log.info(f"Base de datos SQLite inicializada: {db_path}")


# ── API Keys (herramientas / sources) ─────────────────────────────────────────

async def get_api_key_record(db_path: Path, api_key: str) -> Optional[dict]:
    async with aiosqlite.connect(str(db_path)) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM api_keys WHERE api_key = ? AND active = 1",
            (api_key,),
        ) as cur:
            return _row_to_dict(await cur.fetchone())


async def list_api_keys(db_path: Path) -> list[dict]:
    async with aiosqlite.connect(str(db_path)) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM api_keys ORDER BY LOWER(source) ASC") as cur:
            return [dict(r) for r in await cur.fetchall()]


async def create_api_key(db_path: Path, source: str, description: str = "") -> dict:
    key_id = source.strip().lower().replace(" ", "_")
    raw_key = f"mk_{secrets.token_hex(28)}"
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute(
            "INSERT INTO api_keys (id, api_key, source, description, active) VALUES (?, ?, ?, ?, 1)",
            (key_id, raw_key, source.strip().upper(), description.strip()),
        )
        await db.commit()
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM api_keys WHERE id = ?", (key_id,)) as cur:
            return dict(await cur.fetchone())


async def set_api_key_active(db_path: Path, key_id: str, active: bool) -> Optional[dict]:
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute("UPDATE api_keys SET active = ? WHERE id = ?", (1 if active else 0, key_id))
        await db.commit()
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM api_keys WHERE id = ?", (key_id,)) as cur:
            return _row_to_dict(await cur.fetchone())


# ── Users (user_key por persona) ──────────────────────────────────────────────

async def get_user_by_key(db_path: Path, user_key: str) -> Optional[dict]:
    async with aiosqlite.connect(str(db_path)) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM users WHERE user_key = ? AND active = 1",
            (user_key,),
        ) as cur:
            return _row_to_dict(await cur.fetchone())


async def list_users(db_path: Path) -> list[dict]:
    async with aiosqlite.connect(str(db_path)) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users ORDER BY created_at DESC, LOWER(description) ASC") as cur:
            return [dict(r) for r in await cur.fetchall()]


async def create_user(db_path: Path, description: str) -> dict:
    uid = str(uuid.uuid4())
    user_key = f"uk_{secrets.token_hex(24)}"
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute(
            "INSERT INTO users (id, user_key, description, active) VALUES (?, ?, ?, 1)",
            (uid, user_key, description.strip()),
        )
        await db.commit()
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE id = ?", (uid,)) as cur:
            return dict(await cur.fetchone())


async def set_user_active(db_path: Path, user_id: str, active: bool) -> Optional[dict]:
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute("UPDATE users SET active = ? WHERE id = ?", (1 if active else 0, user_id))
        await db.commit()
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE id = ?", (user_id,)) as cur:
            return _row_to_dict(await cur.fetchone())


# ── Groq Tokens (pool + rotación equitativa diaria en orden alfabético) ────────

async def list_groq_tokens(db_path: Path) -> list[dict]:
    today = _utc_today()
    async with aiosqlite.connect(str(db_path)) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT *,
                   CASE WHEN last_used_date = ? THEN uses_today ELSE 0 END AS effective_uses_today
            FROM groq_tokens
            ORDER BY LOWER(name) ASC, LOWER(email) ASC, id ASC
            """,
            (today,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def create_groq_token(db_path: Path, name: str, email: str, api_key: str) -> dict:
    tid = str(uuid.uuid4())
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute(
            """
            INSERT INTO groq_tokens (id, name, email, api_key, active)
            VALUES (?, ?, ?, ?, 1)
            """,
            (tid, name.strip(), email.strip().lower(), api_key.strip()),
        )
        await db.commit()
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM groq_tokens WHERE id = ?", (tid,)) as cur:
            return dict(await cur.fetchone())


async def update_groq_token(
    db_path: Path,
    token_id: str,
    *,
    active: Optional[bool] = None,
    clear_cooldown: bool = False,
    name: Optional[str] = None,
    email: Optional[str] = None,
) -> Optional[dict]:
    fields: list[str] = []
    params: list = []
    if active is not None:
        fields.append("active = ?")
        params.append(1 if active else 0)
    if clear_cooldown:
        fields.append("cooldown_until = NULL")
        fields.append("last_error = NULL")
    if name is not None:
        fields.append("name = ?")
        params.append(name.strip())
    if email is not None:
        fields.append("email = ?")
        params.append(email.strip().lower())

    if not fields:
        return None

    params.append(token_id)
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute(f"UPDATE groq_tokens SET {', '.join(fields)} WHERE id = ?", params)
        await db.commit()
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM groq_tokens WHERE id = ?", (token_id,)) as cur:
            return _row_to_dict(await cur.fetchone())


async def delete_groq_token(db_path: Path, token_id: str) -> bool:
    async with aiosqlite.connect(str(db_path)) as db:
        cur = await db.execute("DELETE FROM groq_tokens WHERE id = ?", (token_id,))
        await db.commit()
        return cur.rowcount > 0


def acquire_groq_token_sync(
    db_path: Path,
    exclude_ids: Optional[set[str]] = None,
    today_override: Optional[str] = None,
) -> GroqTokenCandidate:
    """
    Selecciona atómicamente (BEGIN IMMEDIATE) el siguiente token de Groq:
      1. Reinicia `uses_today = 0` para tokens cuya `last_used_date` no es hoy.
      2. Ordena disponibles por:
           `uses_today ASC, LOWER(name) ASC, LOWER(email) ASC, id ASC`
         garantizando rondas equitativas en orden alfabético antes de repetir token.
      3. Incrementa `uses_today` y `total_uses` en la misma transacción.
    """
    today = today_override or _utc_today()
    now_str = _utc_now_sqlite()
    excluded = list(exclude_ids or ())

    conn = sqlite3.connect(str(db_path), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE groq_tokens SET uses_today = 0 WHERE last_used_date IS NULL OR last_used_date != ?",
            (today,),
        )

        exclude_clause = ""
        params: list = [now_str]
        if excluded:
            placeholders = ",".join("?" for _ in excluded)
            exclude_clause = f"AND id NOT IN ({placeholders})"
            params.extend(excluded)

        row = conn.execute(
            f"""
            SELECT id, name, email, api_key
            FROM groq_tokens
            WHERE active = 1
              AND (cooldown_until IS NULL OR cooldown_until <= ?)
              {exclude_clause}
            ORDER BY uses_today ASC, LOWER(name) ASC, LOWER(email) ASC, id ASC
            LIMIT 1
            """,
            params,
        ).fetchone()

        if row is None:
            conn.execute("ROLLBACK")
            raise RuntimeError("No hay tokens de Groq activos disponibles (todos agotados, en cooldown o excluidos).")

        conn.execute(
            """
            UPDATE groq_tokens
            SET last_used_date = ?,
                uses_today     = uses_today + 1,
                total_uses     = total_uses + 1,
                last_used_at   = ?
            WHERE id = ?
            """,
            (today, now_str, row["id"]),
        )
        conn.execute("COMMIT")
        return GroqTokenCandidate(
            id=row["id"],
            name=row["name"],
            email=row["email"],
            api_key=row["api_key"],
        )
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def report_groq_token_error_sync(
    db_path: Path,
    token_id: str,
    status_code: Optional[int],
    message: str,
    cooldown_minutes: int = 60,
) -> None:
    """Registra error en un token Groq: 429 aplica cooldown temporal, 401/403 desactiva."""
    err_clean = (message or "")[:500]
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        if status_code == 429:
            conn.execute(
                """
                UPDATE groq_tokens
                SET cooldown_until = datetime('now', ?),
                    last_error     = ?
                WHERE id = ?
                """,
                (f"+{cooldown_minutes} minutes", err_clean, token_id),
            )
        elif status_code in (401, 403):
            conn.execute(
                """
                UPDATE groq_tokens
                SET active     = 0,
                    last_error = ?
                WHERE id = ?
                """,
                (err_clean, token_id),
            )
        else:
            conn.execute(
                "UPDATE groq_tokens SET last_error = ? WHERE id = ?",
                (err_clean, token_id),
            )
        conn.commit()
    finally:
        conn.close()


# ── Sessions ──────────────────────────────────────────────────────────────────

async def insert_session(db_path: Path, session_data: dict) -> dict:
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute(
            """
            INSERT INTO sessions (
                id, token, source, api_key_id, user_key, titulo, descripcion,
                status, audio_dir
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_data["id"],
                session_data["token"],
                session_data["source"],
                session_data["api_key_id"],
                session_data.get("user_key"),
                session_data.get("titulo"),
                session_data.get("descripcion"),
                session_data.get("status", "created"),
                session_data.get("audio_dir"),
            ),
        )
        await db.commit()
    return await get_session_by_id(db_path, session_data["id"])


async def get_session_by_id(db_path: Path, session_id: str) -> Optional[dict]:
    async with aiosqlite.connect(str(db_path)) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)) as cur:
            return _row_to_dict(await cur.fetchone())


async def get_session_by_token(db_path: Path, token: str) -> Optional[dict]:
    async with aiosqlite.connect(str(db_path)) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM sessions WHERE token = ?", (token,)) as cur:
            return _row_to_dict(await cur.fetchone())


async def list_sessions(
    db_path: Path,
    *,
    source: Optional[str] = None,
    user_key: Optional[str] = None,
    status: Optional[str] = None,
    since: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[dict], int]:
    where: list[str] = []
    params: list = []

    if source:
        where.append("source = ?")
        params.append(source)
    if user_key:
        where.append("user_key = ?")
        params.append(user_key)
    if status:
        where.append("status = ?")
        params.append(status)
    if since:
        where.append("created_at >= ?")
        params.append(since)

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""

    async with aiosqlite.connect(str(db_path)) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(f"SELECT COUNT(*) AS c FROM sessions {where_sql}", params) as cur:
            total = (await cur.fetchone())["c"]

        async with db.execute(
            f"""
            SELECT * FROM sessions
            {where_sql}
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        ) as cur:
            rows = [dict(r) for r in await cur.fetchall()]
    return rows, total


async def update_session_fields(db_path: Path, session_id: str, **fields) -> Optional[dict]:
    if not fields:
        return await get_session_by_id(db_path, session_id)

    cols: list[str] = []
    params: list = []
    for k, v in fields.items():
        if isinstance(v, (list, dict)):
            v = json.dumps(v, ensure_ascii=False)
        cols.append(f"{k} = ?")
        params.append(v)

    params.append(session_id)
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute(f"UPDATE sessions SET {', '.join(cols)} WHERE id = ?", params)
        await db.commit()
    return await get_session_by_id(db_path, session_id)


async def list_pending_queue_sessions(db_path: Path) -> list[str]:
    """Devuelve IDs de sesiones que quedaron en `queued` o `transcribing` tras un reinicio."""
    async with aiosqlite.connect(str(db_path)) as db:
        async with db.execute(
            """
            SELECT id FROM sessions
            WHERE status IN ('queued', 'transcribing')
            ORDER BY finalized_at ASC, created_at ASC
            """
        ) as cur:
            return [r[0] for r in await cur.fetchall()]
