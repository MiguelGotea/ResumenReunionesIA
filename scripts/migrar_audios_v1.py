"""
migrar_audios_v1.py — Script manual para migrar grabaciones legacy V1 (carpetas
numéricas en /opt/resumen-reuniones-ia/audio/<erp_id>/) al flujo de Murmullo V2.

Uso en el VPS (dentro de /opt/resumen-reuniones-ia):
  # 1. Ver qué carpetas legacy existen sin modificar nada:
  ./venv/bin/python scripts/migrar_audios_v1.py --list

  # 2. Probar primero con una o dos sesiones específicas (ej. 20 y 27):
  ./venv/bin/python scripts/migrar_audios_v1.py --ids 20,27 --user-key uk_...

  # 3. Migrar todas las carpetas numéricas pendientes:
  ./venv/bin/python scripts/migrar_audios_v1.py --all --user-key uk_...

Qué hace por cada <erp_id>:
  1. Crea una sesión en Murmullo V2 (POST /api/sessions).
  2. Vincula por hardlink (sin duplicar espacio en disco; o --copy para copiar)
     el archivo final.* (o chunks si no hay final.*) en audio/<session_id>/.
  3. Llama POST /api/finalizar/<token> para que SessionQueue la transcriba
     con Groq Whisper v3 turbo + diarización local sherpa-onnx.
  4. Guarda marca `.migrated_v2.json` para no duplicar si se vuelve a correr.
  5. Genera un archivo SQL opcional (--sql-out) con los UPDATE para vincular
     las filas históricas en la tabla `resumen_reuniones_ia` del ERP.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from typing import Optional

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = PROJECT_ROOT / "data" / "murmullo.db"
DEFAULT_AUDIO = PROJECT_ROOT / "audio"
FINAL_PRIORITY = (
    "final.mp3",
    "final.wav",
    "final.flac",
    "final.m4a",
    "final.mp4",
    "final.ogg",
    "final.webm",
)


def find_legacy_folders(audio_root: Path) -> list[int]:
    if not audio_root.exists():
        return []
    ids: list[int] = []
    for entry in audio_root.iterdir():
        if entry.is_dir() and entry.name.isdigit():
            ids.append(int(entry.name))
    return sorted(ids)


def resolve_legacy_audio(folder: Path) -> tuple[Optional[Path], list[Path]]:
    """Retorna (final_file, chunk_files)."""
    for name in FINAL_PRIORITY:
        cand = folder / name
        if cand.exists() and cand.stat().st_size > 0:
            return cand, []
    chunks = sorted(folder.glob("chunk_*.*"))
    return None, [c for c in chunks if c.stat().st_size > 0]


def lookup_api_key(db_path: Path, source: str) -> Optional[str]:
    if not db_path.exists():
        return None
    con = sqlite3.connect(str(db_path))
    try:
        row = con.execute(
            "SELECT api_key FROM api_keys WHERE source = ? AND active = 1 ORDER BY created_at LIMIT 1",
            (source,),
        ).fetchone()
        return row[0] if row else None
    finally:
        con.close()


def lookup_single_user_key(db_path: Path) -> Optional[str]:
    if not db_path.exists():
        return None
    con = sqlite3.connect(str(db_path))
    try:
        rows = con.execute(
            "SELECT user_key FROM users WHERE active = 1 ORDER BY created_at"
        ).fetchall()
        if len(rows) == 1:
            return rows[0][0]
        return None
    finally:
        con.close()


def link_or_copy(src: Path, dst: Path, force_copy: bool = False) -> str:
    if dst.exists():
        dst.unlink()
    if not force_copy:
        try:
            os.link(src, dst)
            return "hardlink"
        except OSError:
            pass
    shutil.copy2(src, dst)
    return "copy"


def main() -> int:
    parser = argparse.ArgumentParser(description="Migra audios V1 numéricos a Murmullo V2")
    parser.add_argument("--list", action="store_true", help="Lista carpetas legacy y sus tamaños")
    parser.add_argument("--ids", type=str, default="", help="IDs numéricos separados por coma (ej: 20,27,31)")
    parser.add_argument("--all", action="store_true", help="Migrar todas las carpetas numéricas encontradas")
    parser.add_argument("--user-key", type=str, default="", help="user_key (uk_...) dueña en Murmullo V2")
    parser.add_argument("--api-key", type=str, default="", help="X-Murmullo-Key (si se omite, lee SQLite)")
    parser.add_argument("--source", type=str, default="ERP_PITAYA", help="Source para buscar api_key en SQLite")
    parser.add_argument("--base-url", type=str, default="http://127.0.0.1:8888", help="URL local de Murmullo V2")
    parser.add_argument("--audio-dir", type=Path, default=DEFAULT_AUDIO, help="Directorio raíz de audio")
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB, help="Ruta a murmullo.db")
    parser.add_argument("--sql-out", type=Path, default=Path("/tmp/vincular_erp_legacy.sql"), help="Archivo SQL de salida")
    parser.add_argument("--copy", action="store_true", help="Copiar archivo en vez de usar hardlink")
    parser.add_argument("--force", action="store_true", help="Re-migrar aunque exista .migrated_v2.json")
    parser.add_argument("--dry-run", action="store_true", help="Simular sin crear sesiones ni encolar")
    args = parser.parse_args()

    legacy_ids = find_legacy_folders(args.audio_dir)
    if args.list or (not args.ids and not args.all):
        print(f"Carpetas legacy encontradas en {args.audio_dir} ({len(legacy_ids)}):")
        for eid in legacy_ids:
            folder = args.audio_dir / str(eid)
            final_f, chunks = resolve_legacy_audio(folder)
            marker = folder / ".migrated_v2.json"
            status_m = " [YA MIGRADA]" if marker.exists() else ""
            if final_f:
                mb = final_f.stat().st_size / (1024 * 1024)
                print(f"  - ID {eid:>3}: {final_f.name} ({mb:.2f} MB){status_m}")
            elif chunks:
                total_mb = sum(c.stat().st_size for c in chunks) / (1024 * 1024)
                print(f"  - ID {eid:>3}: {len(chunks)} chunks ({total_mb:.2f} MB){status_m}")
            else:
                print(f"  - ID {eid:>3}: SIN AUDIO{status_m}")
        if not args.ids and not args.all and not args.list:
            print("\nUsa --ids 20,27 o --all para migrar.")
        return 0

    if args.ids:
        selected = [int(x.strip()) for x in args.ids.split(",") if x.strip()]
    else:
        selected = legacy_ids

    if not selected:
        print("No hay IDs seleccionados para migrar.")
        return 1

    api_key = args.api_key.strip() or lookup_api_key(args.db_path, args.source)
    if not api_key:
        print(f"ERROR: No se encontró api_key activa para source={args.source}. Pásala con --api-key.", file=sys.stderr)
        return 1

    user_key = args.user_key.strip() or lookup_single_user_key(args.db_path)
    if not user_key:
        print("ERROR: Especifica --user-key uk_... (hay 0 o múltiples usuarios en SQLite).", file=sys.stderr)
        return 1

    headers = {
        "X-Murmullo-Key": api_key,
        "X-Murmullo-User": user_key,
    }
    base_url = args.base_url.rstrip("/")
    sql_lines: list[str] = [
        "-- Ejecutar en phpMyAdmin / MySQL del ERP solo para las reuniones históricas",
        "-- que quieras vincular directamente con su nueva sesión en Murmullo V2.",
        "-- Si prefieres importarlas manualmente desde 'Sesiones Externas' en el ERP, no hace falta correr este SQL.",
        "",
    ]
    migrated_count = 0

    with httpx.Client(timeout=30.0) as client:
        for eid in selected:
            folder = args.audio_dir / str(eid)
            if not folder.is_dir():
                print(f"[SKIP] ID {eid}: carpeta no existe ({folder})")
                continue

            marker = folder / ".migrated_v2.json"
            if marker.exists() and not args.force:
                info = json.loads(marker.read_text(encoding="utf-8"))
                print(f"[SKIP] ID {eid}: ya migrada -> session_id={info.get('session_id')}")
                continue

            final_f, chunks = resolve_legacy_audio(folder)
            if not final_f and not chunks:
                print(f"[SKIP] ID {eid}: no tiene final.* ni chunks válidos")
                continue

            desc_src = final_f.name if final_f else f"{len(chunks)} chunks"
            if args.dry_run:
                print(f"[DRY-RUN] Migraría ID {eid} ({desc_src}) para user_key={user_key}")
                continue

            resp_create = client.post(
                f"{base_url}/api/sessions",
                headers=headers,
                json={
                    "user_key": user_key,
                    "titulo": f"Reunión histórica ERP #{eid}",
                    "descripcion": f"Migrada desde V1 (audio/{eid})",
                },
            )
            if resp_create.status_code != 200:
                print(f"[ERROR] ID {eid}: POST /api/sessions -> HTTP {resp_create.status_code}: {resp_create.text}")
                continue

            created = resp_create.json()
            session_id = created["session_id"]
            token = created["token"]
            dst_dir = args.audio_dir / session_id
            dst_dir.mkdir(parents=True, exist_ok=True)

            if final_f:
                mode = link_or_copy(final_f, dst_dir / final_f.name, force_copy=args.copy)
            else:
                mode = "none"
                for c in chunks:
                    mode = link_or_copy(c, dst_dir / c.name, force_copy=args.copy)

            resp_fin = client.post(f"{base_url}/api/finalizar/{token}", headers=headers)
            if resp_fin.status_code != 200:
                print(f"[ERROR] ID {eid}: POST /api/finalizar/{token} -> HTTP {resp_fin.status_code}: {resp_fin.text}")
                continue

            fin_json = resp_fin.json()
            marker.write_text(
                json.dumps(
                    {
                        "erp_id": eid,
                        "session_id": session_id,
                        "token": token,
                        "user_key": user_key,
                        "mode": mode,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            migrated_count += 1
            print(
                f"[OK] ID {eid} -> session_id={session_id} ({desc_src}, {mode}, "
                f"cola_pos={fin_json.get('queue_position')})"
            )

            sql_lines.append(
                f"UPDATE resumen_reuniones_ia "
                f"SET murmullo_session_id = '{session_id}', "
                f"token = '{token}', "
                f"murmullo_source = COALESCE(murmullo_source, '{args.source}') "
                f"WHERE id = {eid};"
            )

    if not args.dry_run and migrated_count > 0:
        args.sql_out.write_text("\n".join(sql_lines) + "\n", encoding="utf-8")
        print(f"\nMigradas {migrated_count} sesiones. SQL de vínculo guardado en: {args.sql_out}")
        print("Seguimiento en vivo: journalctl -u resumen-reuniones-ia -f")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
