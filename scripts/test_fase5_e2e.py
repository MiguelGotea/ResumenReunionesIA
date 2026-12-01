"""
Script de validación end-to-end (Fase 5) contra el servicio vivo de Murmullo V2.
Crea una sesión real vía API, sube un audio real, finaliza, espera la
transcripción + diarización real (Groq + sherpa-onnx), descarga JSON y MD,
y valida el aislamiento entre sources.

Uso en VPS:
  /opt/resumen-reuniones-ia/venv/bin/python scripts/test_fase5_e2e.py \
    --audio /opt/resumen-reuniones-ia/audio/20/final.mp3
"""

import argparse
import os
from pathlib import Path
import sys
import time

from dotenv import load_dotenv
import requests


def main() -> None:
    base_dir = Path(__file__).resolve().parent.parent
    load_dotenv(base_dir / ".env")

    parser = argparse.ArgumentParser(description="Test E2E real Fase 5 contra Murmullo V2")
    parser.add_argument("--base-url", default="http://127.0.0.1:8888", help="URL base del servicio")
    parser.add_argument("--erp-key", default=os.getenv("MURMULLO_KEY_ERP", ""), help="API key ERP_PITAYA")
    parser.add_argument("--reloj-key", default=os.getenv("MURMULLO_KEY_RELOJ", ""), help="API key RELOJ_PITAYA")
    parser.add_argument("--user-key", required=True, help="user_key obligatoria creada en /admin (uk_...)")
    parser.add_argument("--audio", default="/opt/resumen-reuniones-ia/audio/20/final.mp3", help="Audio real para probar")
    parser.add_argument("--cleanup-audio", action="store_true", help="Borrar audio físico al finalizar prueba")
    args = parser.parse_args()

    if not args.erp_key:
        raise SystemExit("❌ Falta --erp-key o MURMULLO_KEY_ERP en .env")

    audio_path = Path(args.audio)
    if not audio_path.exists():
        raise SystemExit(f"❌ No existe archivo de audio: {audio_path}")

    base = args.base_url.rstrip("/")
    erp_headers = {"X-Murmullo-Key": args.erp_key, "X-Murmullo-User": args.user_key}

    # 1) Health check
    r_h = requests.get(f"{base}/health", timeout=10)
    r_h.raise_for_status()
    print(f"1. Health OK: {r_h.json()}")

    # 2) Crear sesión
    payload = {
        "titulo": f"E2E Fase 5 ({audio_path.parent.name})",
        "descripcion": "Prueba real",
        "user_key": args.user_key,
    }

    r_create = requests.post(f"{base}/api/sessions", json=payload, headers=erp_headers, timeout=15)
    r_create.raise_for_status()
    sess = r_create.json()
    session_id = sess["session_id"]
    token = sess["token"]
    print(f"2. Sesión creada: {session_id} | URL: {sess['recording_url']}")

    # 3) Verificar prohibición de listar sin user_key (401)
    if args.reloj_key:
        r_no_user = requests.get(
            f"{base}/api/sessions",
            headers={"X-Murmullo-Key": args.reloj_key},
            timeout=10,
        )
        assert r_no_user.status_code == 401, f"Se esperaba 401 sin user_key, obtuvo {r_no_user.status_code}"
        print("3. Bloqueo de listado sin user_key (401) verificado OK")

    # 4) Subir audio como fragmento 1 y finalizar
    mime = "audio/mpeg" if audio_path.suffix.lower() == ".mp3" else "audio/webm"
    with open(audio_path, "rb") as f:
        r_frag = requests.post(
            f"{base}/api/fragmento/{token}",
            data={"chunk_number": "1"},
            files={"file": (audio_path.name, f, mime)},
            timeout=120,
        )
    r_frag.raise_for_status()
    print(f"4. Audio subido ({r_frag.json()['size_bytes']} bytes)")

    r_fin = requests.post(f"{base}/api/finalizar/{token}", timeout=15)
    r_fin.raise_for_status()
    print(f"5. Finalizada y encolada: {r_fin.json()}")

    # 5) Polling hasta done o error
    deadline = time.time() + 600
    det = {}
    while time.time() < deadline:
        r_det = requests.get(f"{base}/api/sessions/{session_id}", headers=erp_headers, timeout=15)
        r_det.raise_for_status()
        det = r_det.json()
        st = det["status"]
        print(f"   Estado: {st}...")
        if st == "done":
            break
        if st == "error":
            raise SystemExit(f"❌ Sesión falló: {det.get('transcription_error')}")
        time.sleep(5)
    else:
        raise SystemExit("❌ Timeout esperando transcripción")

    # 6) Descargar envelope, JSON y MD
    r_env = requests.get(f"{base}/api/sessions/{session_id}/result", headers=erp_headers, timeout=15)
    r_env.raise_for_status()
    print(f"6. Envelope resultado: {r_env.json()['result']['summary']}")

    r_json = requests.get(f"{base}/api/sessions/{session_id}/result?format=json", headers=erp_headers, timeout=30)
    r_json.raise_for_status()
    data_json = r_json.json()
    print(
        f"7. JSON OK | hablantes={data_json['transcription']['speakers']} | "
        f"tokens_groq={data_json['metadata']['groq_tokens_used']}"
    )

    r_md = requests.get(f"{base}/api/sessions/{session_id}/result?format=md", headers=erp_headers, timeout=30)
    r_md.raise_for_status()
    preview = "\n".join(r_md.text.splitlines()[:12])
    print(f"8. MD preview:\n{preview}\n")

    if args.cleanup_audio:
        r_del = requests.delete(f"{base}/api/sessions/{session_id}/audio", headers=erp_headers, timeout=15)
        r_del.raise_for_status()
        print(f"9. Limpieza de audio OK: {r_del.json()}")

    print("=== VALIDACIÓN END-TO-END FASE 5 COMPLETADA ===")


if __name__ == "__main__":
    main()
