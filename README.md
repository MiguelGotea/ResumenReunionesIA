# Murmullo V2 (`ResumenReunionesIA`) — Captación y Transcripción Diarizada

Servicio autónomo de grabación por fragmentos, transcripción paralela (**Groq `whisper-large-v3-turbo`** sobre FLAC 16 kHz mono) y diarización local de hablantes (**`sherpa-onnx`** `pyannote 3.0 int8` + `nemo_en_titanet_small.onnx` sobre WAV 16 kHz mono), desplegado en **`https://murmullo.gotealoayza.com`**.

> **Estado**: Producción (V2 desacoplado de la BD del ERP; atiende a ERP Batidos Pitaya, ReunionesWatch y clientes externos por `user_key`).

---

## Arquitectura del Sistema

```text
Clientes (ERP / Reloj Wear OS / Externos)               VPS DigitalOcean (murmullo.gotealoayza.com)
──────────────────────────────────────────              ──────────────────────────────────────────
ERP (Hostinger)  ──┐                                    /opt/resumen-reuniones-ia/
  resumen_reuniones.php                                   ├── app/main.py          (FastAPI + cola)
  murmullo_erp_helper.php (Gemini en PHP)                 ├── app/sessions.py      (SessionQueue)
                                   ── X-Murmullo-Key ─▶   ├── app/transcriber.py   (Groq FLAC + sherpa-onnx)
Reloj Wear OS    ──┘               ── X-Murmullo-User ─▶  ├── app/diarize_worker.py (ventanas 20m, low-RAM)
  ReunionesWatch (Android)                                ├── app/database.py      (SQLite data/murmullo.db)
                                                          ├── app/auth.py          (aislamiento por user_key)
                                                          └── app/static/          (UI grabación + /admin)
```

- **Aislamiento estricto por `user_key` (`uk_...`)**: cada usuario consulta sus propias sesiones sin importar la herramienta de origen (`ERP_PITAYA`, `RELOJ_PITAYA`, etc.); listar por `source` sin `user_key` está bloqueado (`401`).
- **Metadatos de negocio en el cliente**: `tipo_reunion` y `colaboradores` viven únicamente en el ERP; el VPS entrega `.json` + `.md` diarizado y el audio por `/api/audio_descarga/{token}`.

---

## Flujo End-to-End

1. **Creación**: el cliente llama a `POST /api/sessions` con `X-Murmullo-Key` y `X-Murmullo-User` -> recibe `session_id`, `token` y `recording_url` (`https://murmullo.gotealoayza.com/?token=...`).
2. **Captación**: la interfaz web (`grabacion.js`) o el reloj suben fragmentos vía `POST /api/fragmento/{token}` y actualizan pausa/grabación vía `POST /api/estado/{token}`.
3. **Finalización y Cola**: `POST /api/finalizar/{token}` encola la sesión en `SessionQueue` (1 sesión a la vez).
4. **Transcripción y Diarización**:
   - Convierte a WAV PCM 16-bit 16 kHz mono y fragmenta en FLAC `< 25 MB`.
   - Envía los fragmentos en paralelo a Groq `whisper-large-v3-turbo` rotando equitativamente las cuentas de `groq_tokens` (`uses_today ASC, LOWER(name) ASC`).
   - Ejecuta `diarize_worker.py` en subproceso aislado (`nice -n 10`; para audios > 40 min procesa en ventanas de 20 min y unifica hablantes por similitud de embeddings TitaNet).
   - Genera `jobs/<session_id>/result.json` y `result.md`.
5. **Consumo y Borrado**:
   - El ERP descarga `result?format=md` y `result?format=json` y ejecuta el análisis corporativo con Gemini en PHP.
   - Al aprobar en el ERP (`DELETE /api/sessions/{id}/audio`), el audio físico se elimina definitivamente del VPS.

---

## Panel Admin y Despliegue

- **Panel Admin**: `https://murmullo.gotealoayza.com/admin` (protegido con `ADMIN_PANEL_KEY` en `.env`) para administrar `api_keys`, `users` (`uk_...`) y `groq_tokens`.
- **Despliegue automático**:
  ```powershell
  .\.scripts\gitpush.ps1 "chore: tu mensaje"
  ```
- **Logs en vivo en el VPS**:
  ```bash
  journalctl -u resumen-reuniones-ia -n 80 --no-pager
  journalctl -u resumen-reuniones-ia -f
  ```
- **Migración de históricos V1**: ver [MIGRACION_HISTORICOS_RONDAS.md](docs/MIGRACION_HISTORICOS_RONDAS.md).
