"""
Pruebas automáticas de Fase 3 (SQLite, rotación equitativa Groq, cola secuencial y rutas /admin).
Se ejecuta sobre un directorio temporal aislado sin tocar producción.

Uso en VPS:
  /opt/resumen-reuniones-ia/venv/bin/python scripts/test_fase3.py
"""

import asyncio
from pathlib import Path
import sys
import tempfile

from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import admin_routes, database, sessions


async def test_db_and_groq_rotation(tmp: Path) -> None:
    db_path = tmp / "murmullo.db"
    await database.init_db(
        db_path,
        seed_api_keys=[
            {"id": "erp_pitaya", "api_key": "erp_test_key", "source": "ERP_PITAYA", "description": "ERP"},
            {"id": "reloj_pitaya", "api_key": "reloj_test_key", "source": "RELOJ_PITAYA", "description": "Reloj"},
        ],
    )

    # Registrar 3 tokens en desorden para validar orden alfabético + rondas equitativas
    t_c = await database.create_groq_token(db_path, "Cuenta C", "c@test.com", "gsk_c")
    t_a = await database.create_groq_token(db_path, "Cuenta A", "a@test.com", "gsk_a")
    t_b = await database.create_groq_token(db_path, "Cuenta B", "b@test.com", "gsk_b")

    picks = [
        database.acquire_groq_token_sync(db_path, today_override="2026-12-01").name
        for _ in range(7)
    ]
    expected = ["Cuenta A", "Cuenta B", "Cuenta C", "Cuenta A", "Cuenta B", "Cuenta C", "Cuenta A"]
    assert picks == expected, f"Rotación inesperada: {picks} != {expected}"

    # Simular error 429 en Cuenta B -> debe saltar a Cuenta C
    database.report_groq_token_error_sync(db_path, t_b["id"], 429, "rate limit")
    next_pick = database.acquire_groq_token_sync(db_path, today_override="2026-12-01").name
    assert next_pick == "Cuenta C", f"Debió saltar Cuenta B en cooldown, obtuvo {next_pick}"

    # Cambio de día -> resetea usos y vuelve al primero alfabéticamente (Cuenta A)
    next_day = database.acquire_groq_token_sync(db_path, today_override="2026-12-02").name
    assert next_day == "Cuenta A", f"Debió reiniciar a Cuenta A al cambiar de día, obtuvo {next_day}"

    # Validar creación de sesiones y aislamiento por source + user_key compartida
    u = await database.create_user(db_path, "Miguel")
    erp_key = await database.get_api_key_record(db_path, "erp_test_key")
    reloj_key = await database.get_api_key_record(db_path, "reloj_test_key")

    s1 = await sessions.create_session(
        db_path, tmp / "audio", "https://murmullo.gotealoayza.com",
        api_key_record=erp_key, user_key=u["user_key"], titulo="Desde ERP",
    )
    s2 = await sessions.create_session(
        db_path, tmp / "audio", "https://murmullo.gotealoayza.com",
        api_key_record=reloj_key, user_key=u["user_key"], titulo="Desde Reloj",
    )

    erp_rows, erp_total = await database.list_sessions(db_path, source="ERP_PITAYA")
    assert erp_total == 1 and erp_rows[0]["id"] == s1["session_id"]

    user_rows, user_total = await database.list_sessions(db_path, user_key=u["user_key"])
    assert user_total == 2 and {r["id"] for r in user_rows} == {s1["session_id"], s2["session_id"]}
    print("✓ DB SQLite, rotación alfabética por ronda, cooldown 429 y source/user_key OK")


async def test_sequential_queue(tmp: Path) -> None:
    db_path = tmp / "queue.db"
    await database.init_db(
        db_path,
        seed_api_keys=[{"id": "erp", "api_key": "k1", "source": "ERP_PITAYA"}],
    )
    key_rec = await database.get_api_key_record(db_path, "k1")

    running = 0
    max_concurrent = 0
    order = []

    async def fake_processor(session_id: str) -> None:
        nonlocal running, max_concurrent
        running += 1
        max_concurrent = max(max_concurrent, running)
        await asyncio.sleep(0.05)
        order.append(session_id)
        await database.update_session_fields(db_path, session_id, status="done")
        running -= 1

    queue = sessions.SessionQueue(
        db_path=db_path,
        jobs_root=tmp / "jobs",
        segmentation_model=tmp / "seg.onnx",
        embedding_model=tmp / "emb.onnx",
        processor=fake_processor,
    )
    await queue.start()

    created_ids = []
    for i in range(5):
        s = await sessions.create_session(
            db_path, tmp / "audio", "https://murmullo.gotealoayza.com",
            api_key_record=key_rec, titulo=f"Sesión {i}",
        )
        created_ids.append(s["session_id"])
        await queue.enqueue(s["session_id"])

    await queue._queue.join()
    await queue.stop()

    assert max_concurrent == 1, f"Se ejecutaron {max_concurrent} sesiones en paralelo (debe ser 1)"
    assert order == created_ids, f"Orden FIFO alterado: {order}"
    print("✓ Cola secuencial de sesiones (max_concurrent=1, FIFO) OK")


def test_admin_routes(tmp: Path) -> None:
    db_path = tmp / "admin.db"
    asyncio.run(database.init_db(db_path))

    app = FastAPI()
    static_dir = Path(__file__).resolve().parent.parent / "app" / "static"
    app.include_router(
        admin_routes.build_admin_router(
            get_db_path=lambda: db_path,
            get_admin_key=lambda: "secret_admin_123",
            static_dir=static_dir,
        )
    )

    client = TestClient(app)

    # /admin HTML accesible
    r_html = client.get("/admin")
    assert r_html.status_code == 200 and "Tokens Groq" in r_html.text

    # Sin key -> 401
    assert client.get("/api/admin/groq-tokens").status_code == 401

    headers = {"X-Admin-Key": "secret_admin_123"}

    # Crear usuario y validar user_key
    r_u = client.post("/api/admin/users", json={"description": "Miguel"}, headers=headers)
    assert r_u.status_code == 200
    assert r_u.json()["user"]["user_key"].startswith("uk_")

    # Crear token Groq con name + email + api_key y verificar enmascarado
    r_g = client.post(
        "/api/admin/groq-tokens",
        json={"name": "Cuenta Alpha", "email": "alpha@pitaya.com", "api_key": "gsk_1234567890abcdef"},
        headers=headers,
    )
    assert r_g.status_code == 200
    assert r_g.json()["token"]["api_key_masked"] == "gsk_12...cdef"
    assert r_g.json()["token"]["email"] == "alpha@pitaya.com"

    r_list = client.get("/api/admin/groq-tokens", headers=headers)
    assert r_list.status_code == 200 and len(r_list.json()["tokens"]) == 1
    print("✓ Panel Admin (/admin y /api/admin/*) OK")


def main() -> None:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        asyncio.run(test_db_and_groq_rotation(tmp))
        asyncio.run(test_sequential_queue(tmp))
        test_admin_routes(tmp)
    print("\n=== TODOS LOS TESTS DE FASE 3 PASARON ===")


if __name__ == "__main__":
    main()
