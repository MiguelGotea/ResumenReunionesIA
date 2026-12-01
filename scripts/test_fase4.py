"""
Pruebas de integración completas de Fase 4 (API V2 completa con SQLite, auth por source,
captación por token, cola secuencial, descarga de resultados JSON/MD y limpieza de audio).

Uso en VPS:
  /opt/resumen-reuniones-ia/venv/bin/python scripts/test_fase4.py
"""

import json
from pathlib import Path
import sys
import tempfile
import time

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import database, main as main_module


def main() -> None:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        db_path = tmp / "murmullo.db"
        audio_dir = tmp / "audio"
        jobs_dir = tmp / "jobs"

        async def fake_processor(session_id: str) -> None:
            out_dir = jobs_dir / session_id
            out_dir.mkdir(parents=True, exist_ok=True)
            j_path = out_dir / "result.json"
            m_path = out_dir / "result.md"
            j_path.write_text(
                json.dumps({
                    "session_id": session_id,
                    "transcription": {
                        "duration_s": 12.5,
                        "speakers": ["SPEAKER_00", "SPEAKER_01"],
                        "segments": [{"start": 0.0, "end": 3.0, "speaker": "SPEAKER_00", "text": "Hola", "words": [{"word": "Hola"}]}],
                        "blocks_10min": [{"block": 1}],
                    },
                }),
                encoding="utf-8",
            )
            m_path.write_text("# Transcripción\n[00:00:00] SPEAKER_00: Hola\n", encoding="utf-8")
            await database.update_session_fields(
                db_path,
                session_id,
                status="done",
                result_json=str(j_path),
                result_md=str(m_path),
                duration_s=12.5,
                speakers=["SPEAKER_00", "SPEAKER_01"],
                audio_chunks_flac=1,
            )

        app = main_module.create_app(
            db_path=db_path,
            audio_dir=audio_dir,
            jobs_dir=jobs_dir,
            base_public_url="https://murmullo.gotealoayza.com",
            admin_panel_key="admin_secret_test",
            seed_api_keys=[
                {"id": "erp_pitaya", "api_key": "key_erp", "source": "ERP_PITAYA", "description": "ERP"},
                {"id": "reloj_pitaya", "api_key": "key_reloj", "source": "RELOJ_PITAYA", "description": "Reloj"},
            ],
            queue_processor=fake_processor,
        )

        with TestClient(app) as client:
            # 1) Health
            r = client.get("/health")
            assert r.status_code == 200 and r.json()["version"] == "2.0.0"

            # 2) Crear dos user_keys distintos desde admin (Miguel y Otro Usuario)
            r_u1 = client.post(
                "/api/admin/users",
                json={"description": "Miguel"},
                headers={"X-Admin-Key": "admin_secret_test"},
            )
            assert r_u1.status_code == 200
            user_miguel = r_u1.json()["user"]["user_key"]

            r_u2 = client.post(
                "/api/admin/users",
                json={"description": "Usuario Externo"},
                headers={"X-Admin-Key": "admin_secret_test"},
            )
            assert r_u2.status_code == 200
            user_externo = r_u2.json()["user"]["user_key"]

            # 3) Crear sesiones para Miguel en ERP y en Reloj, y otra para Usuario Externo en el MISMO Reloj
            r_s1 = client.post(
                "/api/sessions",
                json={"user_key": user_miguel, "titulo": "Reunión ERP Miguel"},
                headers={"X-Murmullo-Key": "key_erp"},
            )
            assert r_s1.status_code == 200
            s1 = r_s1.json()
            assert s1["source"] == "ERP_PITAYA"

            r_s2 = client.post(
                "/api/sessions",
                json={"user_key": user_miguel, "titulo": "Reunión Reloj Miguel"},
                headers={"X-Murmullo-Key": "key_reloj"},
            )
            assert r_s2.status_code == 200
            s2 = r_s2.json()

            r_s3 = client.post(
                "/api/sessions",
                json={"user_key": user_externo, "titulo": "Reunión Reloj Externo"},
                headers={"X-Murmullo-Key": "key_reloj"},
            )
            assert r_s3.status_code == 200
            s3 = r_s3.json()

            # 4) Prohibido listar solo por source sin user_key -> 401
            r_no_user = client.get("/api/sessions", headers={"X-Murmullo-Key": "key_reloj"})
            assert r_no_user.status_code == 401

            # Miguel ve TODAS sus sesiones (ERP + Reloj), sin importar el source
            r_list_miguel = client.get(
                "/api/sessions",
                headers={"X-Murmullo-Key": "key_erp", "X-Murmullo-User": user_miguel},
            )
            assert r_list_miguel.status_code == 200
            assert r_list_miguel.json()["total"] == 2
            assert {x["session_id"] for x in r_list_miguel.json()["sessions"]} == {
                s1["session_id"], s2["session_id"]
            }

            # Usuario Externo en el MISMO Reloj NO ve las sesiones de Miguel
            r_list_ext = client.get(
                "/api/sessions",
                headers={"X-Murmullo-Key": "key_reloj", "X-Murmullo-User": user_externo},
            )
            assert r_list_ext.json()["total"] == 1
            assert r_list_ext.json()["sessions"][0]["session_id"] == s3["session_id"]

            r_cross = client.get(
                f"/api/sessions/{s2['session_id']}",
                headers={"X-Murmullo-Key": "key_reloj", "X-Murmullo-User": user_externo},
            )
            assert r_cross.status_code == 403

            # 5) Flujo de captación compatible con grabacion.js
            tok = s1["token"]
            assert client.get(f"/api/info/{tok}").json()["estado"] == "creada"
            assert client.post(f"/api/estado/{tok}", json={"estado": "grabando"}).json()["estado"] == "grabando"
            # Idempotencia
            assert client.post(f"/api/estado/{tok}", json={"estado": "grabando"}).json()["idempotent"] is True

            r_frag = client.post(
                f"/api/fragmento/{tok}",
                data={"chunk_number": "1"},
                files={"file": ("chunk_1.webm", b"fake-webm-bytes", "audio/webm")},
            )
            assert r_frag.status_code == 200 and r_frag.json()["total_chunks"] == 1

            r_fin = client.post(f"/api/finalizar/{tok}")
            assert r_fin.status_code == 200 and r_fin.json()["success"] is True

            # Esperar brevemente a que el worker de cola termine fake_processor
            miguel_headers = {"X-Murmullo-Key": "key_erp", "X-Murmullo-User": user_miguel}
            for _ in range(40):
                r_det = client.get(f"/api/sessions/{s1['session_id']}", headers=miguel_headers)
                if r_det.json()["status"] == "done":
                    break
                time.sleep(0.05)
            assert r_det.json()["status"] == "done"

            # 6) Resultados JSON y MD + marca client_retrieved (incluso consultando s1 con llave del Reloj si es el mismo usuario)
            r_env = client.get(f"/api/sessions/{s1['session_id']}/result", headers=miguel_headers)
            assert r_env.status_code == 200
            assert r_env.json()["result"]["summary"]["speakers_count"] == 2

            r_md = client.get(f"/api/sessions/{s1['session_id']}/result?format=md", headers=miguel_headers)
            assert r_md.status_code == 200 and "SPEAKER_00: Hola" in r_md.text

            r_json = client.get(f"/api/sessions/{s1['session_id']}/result?format=json", headers=miguel_headers)
            assert r_json.status_code == 200 and r_json.json()["session_id"] == s1["session_id"]

            assert client.get(f"/api/sessions/{s1['session_id']}", headers=miguel_headers).json()["client_retrieved"] is True

            # 7) Borrado físico de audio
            r_del = client.delete(f"/api/sessions/{s1['session_id']}/audio", headers=miguel_headers)
            assert r_del.status_code == 200 and r_del.json()["borrado"] is True

    print("\n=== TODOS LOS TESTS DE FASE 4 PASARON ===")


if __name__ == "__main__":
    main()
