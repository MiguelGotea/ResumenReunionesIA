# Plan de Implementación — Versión 2 (Groq API + Diarización ONNX con sherpa-onnx)

> [!IMPORTANT]
> Esta es la **Versión 2 (Activa)** del plan de implementación.  
> **Motivo del cambio:** Los límites reales del VPS actual (1 vCPU, 1.9 GB RAM, 6.2 GB disco libre) hacen inviable ejecutar `faster-whisper large-v3-turbo` + PyTorch/WhisperX en tiempo razonable sin saturar CPU/RAM.  
> **Regla de oro:** Toda la infraestructura, dominio, base de datos, modelo de identidad (`source` + `user_key`), endpoints y migraciones de ERP y Reloj **permanecen intactos respecto a la Versión 1** ([PLAN_IMPLEMENTACION_V1.md](./PLAN_IMPLEMENTACION_V1.md)). Únicamente se reemplaza el motor de transcripción (Sección 6) y se añade la gestión/rotación de tokens de Groq.

---

## Resumen de cambios V1 → V2

| Componente | Versión 1 (Antes) | Versión 2 (Ahora) | Qué pasa / Beneficio |
|---|---|---|---|
| **Transcripción** | `faster-whisper large-v3-turbo`, int8, CPU | **Groq `whisper-large-v3-turbo` (API)** | Es el mismo modelo, pero corre en la nube (segundos en lugar de horas, ~0 MB RAM) |
| **Alineación por palabra** | `whisperx ≥ 3.8.0` (wav2vec2 en CPU) | **Tiempos por palabra de Groq** (`verbose_json` con `timestamp_granularities=["word","segment"]`) | Ya no hay etapa de alineación con `wav2vec2` |
| **Diarización** | `whisperx` (PyTorch) | **`sherpa-onnx`** | Diarización en ONNX, sin PyTorch ni CUDA |
| **Modelo de diarización** | `pyannote/speaker-diarization-community-1` | **Modelo de segmentación `pyannote 3.0` en ONNX (versión `int8`) + un modelo de embeddings de voz** | Mismo tipo de modelo, mucho más liviano (~150-300 MB en disco/RAM) |
| **Token de Hugging Face** | Requerido (`HF_TOKEN`) | **Ya no hace falta en principio** | Los modelos de `sherpa-onnx` se descargan de sus propios repositorios; confirmar al instalar |
| **Límites de API externa** | N/A | **Tabla `groq_tokens` + rotación 1 por sesión/día + UI Admin** | Evita agotar la cuota gratuita diaria/por minuto de una sola cuenta Groq |

---

## 1. El gran cambio conceptual

### Antes
```
[Página web / Reloj] 
  → ERP crea registro en su BD 
  → genera token 
  → VPS capta audio 
  → VPS llama a Gemini 
  → VPS guarda en BD del ERP
```

### Después (V2)
```
[Página web / Reloj / App futura]  ← con API Key propia
        ↓
  ┌──────────────────────────────────────────────────────────────────┐
  │   VPS — ResumenReunionesIA (murmullo.gotealoayza.com)           │
  │   - gestiona sesiones, usuarios y tokens Groq en SQLite local    │
  │   - capta chunks de audio                                        │
  │   - concatena con ffmpeg                                         │
  │   - transcribe con Groq whisper-large-v3-turbo (rotando tokens)  │
  │   - diariza hablantes en local con sherpa-onnx (ONNX int8)       │
  │   - expone JSON + MD para consulta                               │
  └──────────────────────────────────────────────────────────────────┘
        ↓  GET /api/sessions  (filtrado por API Key)
  ┌──────────────────────┐    ┌────────────────────────────┐
  │   ERP Pitaya         │    │  App personal / externa    │
  │   ve SUS sesiones    │    │  ve SUS sesiones           │
  │   asigna a su BD     │    │  lee el .md directo        │
  │   llama a Gemini     │    │  su propio flujo           │
  │   genera resultado   │    │                            │
  └──────────────────────┘    └────────────────────────────┘
```

> [!NOTE]
> El VPS **no tiene acceso a la BD del ERP**. El ERP **no tiene acceso a la BD del VPS**. Se comunican únicamente por HTTP con una API Key.

---

## 2. Dominio nuevo: `murmullo.gotealoayza.com`

El dominio está en **Spacechip**. Pasos de configuración:

### 2.1 En Spacechip (panel de DNS)
```
Tipo: A
Nombre: murmullo
Valor: 198.211.97.243   ← IP del VPS DigitalOcean
TTL: 3600 (o el mínimo que permita Spacechip)
```

### 2.2 En el VPS — Nuevo vhost Nginx
Crear `/etc/nginx/sites-available/murmullo.gotealoayza.com.conf`:
```nginx
server {
    listen 80;
    server_name murmullo.gotealoayza.com;
    location /.well-known/acme-challenge/ { root /var/www/html; }
    location / { return 301 https://$host$request_uri; }
}

server {
    listen 443 ssl;
    server_name murmullo.gotealoayza.com;

    ssl_certificate     /etc/letsencrypt/live/murmullo.gotealoayza.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/murmullo.gotealoayza.com/privkey.pem;
    include             /etc/letsencrypt/options-ssl-nginx.conf;
    ssl_dhparam         /etc/letsencrypt/ssl-dhparams.pem;

    client_max_body_size 200M;
    proxy_read_timeout   300s;
    proxy_send_timeout   300s;

    location / {
        proxy_pass         http://127.0.0.1:8888;
        proxy_http_version 1.1;
        proxy_set_header   Host              $host;
        proxy_set_header   X-Real-IP         $remote_addr;
        proxy_set_header   X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header   X-Forwarded-Proto $scheme;
    }
}
```

### 2.3 SSL con certbot
```bash
certbot --nginx -d murmullo.gotealoayza.com
```

### 2.4 Mantener `reuniones.batidospitaya.com` activo
El dominio anterior sigue funcionando durante la transición. Se da de baja sólo cuando ERP y el Reloj estén completamente migrados y validados.

---

## 3. Modelo de identidad: Source + Usuario + UI Admin

### Dos dimensiones separadas

| Dimensión | Qué representa | Ejemplos |
|-----------|---------------|---------|
| **`source`** | La herramienta/aplicación que capta el audio | `ERP_PITAYA`, `RELOJ_PITAYA`, `ANDROID_CLIENTE1` |
| **`user_key`** | La persona que inicia la sesión | una clave única por persona generada en el VPS |

```
Una sesión tiene: source="RELOJ_PITAYA" + user_key="uk_abc123"
Otra sesión tiene: source="ERP_PITAYA" + user_key="uk_abc123"

→ Ambas sesiones pertenecen al mismo usuario.
→ La app de lectura filtrando por user_key ve las dos,
  sin importar desde qué herramienta se grabaron.
```

### 3.1 Tabla `users` en SQLite del VPS
```sql
CREATE TABLE users (
    id          TEXT PRIMARY KEY,            -- UUID interno
    user_key    TEXT UNIQUE NOT NULL,        -- ej: "uk_a8f3c2e9d1b7..."
    description TEXT,                        -- "Miguel Loayza - Admin ERP"
    active      INTEGER DEFAULT 1,
    created_at  TEXT DEFAULT (datetime('now'))
);
```

### 3.2 Tabla `api_keys` — por herramienta/aplicación
```sql
CREATE TABLE api_keys (
    id          TEXT PRIMARY KEY,            -- 'erp_pitaya', 'reloj_pitaya', 'cliente1'
    api_key     TEXT UNIQUE NOT NULL,        -- clave de 64 chars para la herramienta
    source      TEXT NOT NULL,               -- valor que se guarda en sessions.source
    description TEXT,
    active      INTEGER DEFAULT 1,
    created_at  TEXT DEFAULT (datetime('now'))
);
```

> [!IMPORTANT]
> **`user_key` es la ÚNICA frontera de propiedad y aislamiento:**
> - `api_key` → identifica qué herramienta realiza la petición (`source`: `ERP_PITAYA`, `RELOJ_PITAYA`, `ANDROID_CLIENTE1`).
> - `user_key` → **obligatorio** en creación y consultas de sesiones (`X-Murmullo-User` o `user_key`). Un usuario ve **todas sus sesiones** sin importar desde qué `source` las creó (p. ej. graba en el Reloj y lo ve en el Reloj y en el ERP).
> - **Prohibido** listar o consultar sesiones únicamente por `source` sin `user_key`: así varios usuarios usando la misma app (`RELOJ_PITAYA`) nunca pueden ver las sesiones de otro usuario.

### 3.3 Tabla `groq_tokens` — pool de tokens Groq con rotación equitativa diaria (NUEVO en V2)
```sql
CREATE TABLE groq_tokens (
    id                  TEXT PRIMARY KEY,    -- UUID interno
    name                TEXT NOT NULL,       -- Nombre descriptivo (ej: "Groq Principal")
    email               TEXT NOT NULL,       -- Correo referente de la cuenta Groq
    api_key             TEXT UNIQUE NOT NULL,-- gsk_...
    active              INTEGER DEFAULT 1,   -- 1=disponible, 0=deshabilitado
    last_used_date      TEXT,                -- 'YYYY-MM-DD' último día usado
    uses_today          INTEGER DEFAULT 0,   -- cantidad de usos/fragmentos en el día actual
    total_uses          INTEGER DEFAULT 0,   -- histórico acumulado
    last_used_at        TEXT,                -- timestamp ISO del último uso
    cooldown_until      TEXT,                -- si recibió 429 rate-limit, pausa temporal
    last_error          TEXT,                -- último mensaje de error si falló
    created_at          TEXT DEFAULT (datetime('now'))
);
```

#### Regla de rotación equitativa (por ronda + orden alfabético)
1. Al iniciar la selección para cada fragmento, si `last_used_date != date('now')`, se reinicia `uses_today = 0` para ese token.
2. Se obtiene el siguiente token activo (y sin cooldown vigente `cooldown_until > datetime('now')`) con la consulta determinística:
   ```sql
   SELECT * FROM groq_tokens
   WHERE active = 1
     AND (cooldown_until IS NULL OR cooldown_until <= datetime('now'))
   ORDER BY
     (CASE WHEN last_used_date = date('now') THEN uses_today ELSE 0 END) ASC,
     LOWER(name) ASC,
     LOWER(email) ASC,
     id ASC
   LIMIT 1;
   ```
3. **Efecto ronda perfecta (round-robin):**
   - Todos los tokens activos con `0` usos hoy se van consumiendo en **orden alfabético** antes de que cualquiera pase a `2` usos.
   - Una vez que toda la lista completó `1` uso en el día, la siguiente asignación vuelve al **inicio de la lista ordenada alfabéticamente** (todos con `1` uso) para iniciar la ronda de `2` usos, y así sucesivamente.
   - Si una sesión genera varios fragmentos FLAC (< 25 MB), **cada fragmento toma un token distinto siguiendo este orden**, permitiendo enviar los fragmentos en paralelo sin saturar un solo token.
4. Al asignarse un fragmento a un token, se registra inmediatamente `last_used_date = date('now')`, `uses_today += 1`, `total_uses += 1`, `last_used_at = datetime('now')` (y en `sessions` se guarda el listado de `groq_tokens_used` para trazabilidad).
5. Si Groq responde `429` (rate limit) o `401` (key inválida), se guarda `last_error` (`cooldown_until` temporal en `429` o `active = 0` en `401`) y el fragmento reintenta automáticamente con el siguiente token disponible.

### 3.4 UI de Administración Interna (`/admin`)
Página web protegida por clave de administrador (`ADMIN_PANEL_KEY` en `.env`) servida desde el mismo FastAPI para operar sin entrar por SSH:
1. **Pestaña / Sección Usuarios (`users`)**:
   - Crear usuario con descripción → genera `user_key` (`uk_...`)
   - Copiar `user_key` en 1 clic para pegarlo en `Operarios.murmullo_user_key` del ERP
   - Activar / desactivar usuario
2. **Pestaña / Sección Tokens de Groq (`groq_tokens`)**:
   - Formulario para agregar nuevo token: **`name` (nombre)** + **`email` (correo referente de cuenta)** + **`api_key` (`gsk_...`)**
   - Tabla ordenada alfabéticamente con todos los tokens cargados: nombre, correo, clave enmascarada (`gsk_...a1b2`), estado (`Activo`, `En cooldown`, `Inactivo`), `usos hoy`, `total usos`, `último uso`, `último error`
   - Botones para activar/desactivar, limpiar cooldown o eliminar token

---

## 4. Base de datos local (`/opt/resumen-reuniones-ia/data/murmullo.db`)

### Tabla `sessions` — el registro central
```sql
CREATE TABLE sessions (
    id            TEXT PRIMARY KEY,       -- UUID v4 generado por el VPS
    token         TEXT UNIQUE NOT NULL,   -- token público (URL de grabación)
    source        TEXT NOT NULL,          -- 'ERP_PITAYA', 'RELOJ_PITAYA', etc.
    api_key_id    TEXT NOT NULL,          -- qué api_key creó la sesión
    user_key      TEXT,                   -- llave del usuario dueño de la sesión
    titulo        TEXT,                   -- título libre, sin procesamiento de IA
    descripcion   TEXT,                   -- descripción libre
    -- NOTA: tipo_reunion NO existe aquí.

    -- Estado del ciclo de vida
    status        TEXT DEFAULT 'created',
    -- created → recording → paused → finalizing → transcribing → done → error

    -- Audio
    audio_dir     TEXT,
    audio_path    TEXT,
    audio_deleted INTEGER DEFAULT 0,

    -- Transcripción
    result_json   TEXT,                   -- ruta a /opt/.../jobs/<id>/result.json
    result_md     TEXT,                   -- ruta a /opt/.../jobs/<id>/result.md
    transcription_error TEXT,

    -- Metadatos de proceso
    duration_s        REAL,
    speakers          TEXT,                   -- JSON array: ["SPEAKER_00", "SPEAKER_01"]
    model_used        TEXT DEFAULT 'groq:whisper-large-v3-turbo+sherpa-onnx',
    groq_tokens_used  TEXT,                   -- JSON array con los IDs/correos de tokens Groq usados en los fragmentos
    audio_chunks_flac INTEGER DEFAULT 0,      -- cantidad de fragmentos FLAC procesados

    -- Timestamps
    created_at    TEXT DEFAULT (datetime('now')),
    recording_started_at TEXT,
    finalized_at  TEXT,
    transcribed_at TEXT,

    -- Control
    client_retrieved INTEGER DEFAULT 0,
    client_retrieved_at TEXT,

    FOREIGN KEY (api_key_id) REFERENCES api_keys(id),
    FOREIGN KEY (user_key)   REFERENCES users(user_key)
);
```

---

## 5. API completa del servicio

Idéntica a la Versión 1 (se mantienen intactos todos los endpoints públicos y de cliente).

### Autenticación
```
X-Murmullo-Key: <api_key_de_la_herramienta>
X-Murmullo-User: <user_key_del_usuario>   ← opcional según el caso
```

### 5.1 Gestión de sesiones
- `POST /api/sessions` — Crear sesión nueva (`user_key`, `titulo`, `descripcion`)
- `GET /api/sessions` — Listar (filtradas por API Key, `?status=done`, `?user_key=uk_...`, `?limit`, `?offset`, `?since`)
- `GET /api/sessions/{id}` — Detalle de una sesión
- `GET /api/sessions/{id}/result?format=json|md` — Resultado en JSON estructurado o Markdown
- `DELETE /api/sessions/{id}/audio` — Borrar audio físico

### 5.2 Endpoints de captación (sin cambios de firma HTTP)
- `POST /api/fragmento/{token}`
- `POST /api/estado/{token}`
- `POST /api/finalizar/{token}`
- `POST /api/reprocesar/{token}`
- `GET /api/info/{token}`
- `GET /api/audio_descarga/{token}`
- `DELETE /api/audio/{session_id}`

### 5.3 Endpoints internos de Administración (`/admin` y `/api/admin/*`)
Protegidos con `X-Admin-Key` / sesión de panel admin:
- `GET /admin` — Interfaz web de administración (Usuarios + Tokens Groq)
- `GET /api/admin/users` | `POST /api/admin/users` | `PATCH /api/admin/users/{id}`
- `GET /api/admin/groq-tokens` | `POST /api/admin/groq-tokens` | `PATCH /api/admin/groq-tokens/{id}` | `DELETE /api/admin/groq-tokens/{id}`

---

## 6. Motor de transcripción (`app/transcriber.py`) — Versión 2

### 6.1 Stack V2
- **Transcripción + Palabras:** API de **Groq** (`whisper-large-v3-turbo`) con `response_format="verbose_json"` y `timestamp_granularities=["word", "segment"]`.
- **Diarización:** **`sherpa-onnx`** (runtime ONNX en CPU, **sin PyTorch**):
  - Modelo de segmentación: **pyannote 3.0 en ONNX (`int8`)** (`sherpa-onnx-pyannote-segmentation-3-0`)
  - Modelo de embeddings de voz en ONNX (p. ej. `3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx` o `nemo_en_titanet_small.onnx` según disponibilidad en releases de `sherpa-onnx`)
  - **Sin `HF_TOKEN` en principio:** los modelos se descargan directo de los repositorios/releases oficiales de `sherpa-onnx` (confirmar durante la instalación en Fase 2).

### 6.2 Flujo de procesamiento paso a paso en `transcriber.py`

```
Cola global de sesiones (asyncio.Semaphore(1) / worker secuencial):
  Si llegan 10 sesiones juntas → quedan en `queued` y avanzan 1 por 1.

Para la sesión activa:
  chunks originales (webm/m4a)
   │
   ├─► Paso 1: Audio maestro lossless + fragmentos FLAC (< 25 MB)
   │      └─► Convertir audio concatenado a WAV PCM 16-bit, 16 kHz, mono (final.wav)
   │      └─► Dividir en fragmentos FLAC (16 kHz, mono, 16-bit, máx ~22 MB cada uno;
   │          ~12-15 min por fragmento según compresión FLAC, siempre < 25 MB)
   │      └─► Formato FLAC 16 kHz mono / WAV PCM 16-bit recomendado por documentación de Groq
   │
   ├─► Paso 2: Transcripción en paralelo en Groq (1 token distinto por fragmento)
   │      └─► Asignar a cada fragmento FLAC el siguiente token disponible de `groq_tokens`
   │          ordenado por: (uses_today ASC, LOWER(name) ASC, LOWER(email) ASC)
   │      └─► Enviar los fragmentos simultáneamente (asyncio.gather / ThreadPoolExecutor)
   │          a Groq `whisper-large-v3-turbo`:
   │             language = "es"
   │             prompt = "Reunión empresarial en español."
   │             response_format = "verbose_json"
   │             timestamp_granularities = ["word", "segment"]
   │      └─► Sumar el offset temporal exacto (según duración real medida con ffprobe)
   │          a cada word/segment de cada fragmento
   │      └─► Registrar uso (+1 en uses_today, fecha de hoy) por cada token consumido
   │
   ├─► Paso 3: Diarización local con sherpa-onnx (ONNX int8, CPU)
   │      └─► Usar directamente `final.wav` (WAV PCM 16-bit, 16 kHz, mono) continuo
   │      └─► Ejecutar sherpa_onnx.OfflineSpeakerDiarization
   │             - segmentation: pyannote 3.0 int8 ONNX
   │             - speaker embedding: ONNX
   │             - clustering: num_clusters=-1 (automático) o threshold ajustado (2-6 hablantes)
   │      └─► Obtiene lista de intervalos [(start, end, speaker_id), ...]
   │      └─► Eliminar archivos temporales (final.wav y fragmentos FLAC) y liberar RAM + gc.collect()
   │
   └─► Paso 4: Cruce de timestamps (Fusión palabras/segmentos + hablantes)
          └─► Para cada palabra/segmento de Groq, asignar el `SPEAKER_XX` con mayor solapamiento temporal
          └─► Agrupar palabras consecutivas del mismo hablante en segmentos limpios
          └─► Generar `result.json` + `result.md` (con bloques de 10 minutos)
```

### 6.3 Pseudocódigo de referencia (`app/transcriber.py`)

```python
from concurrent.futures import ThreadPoolExecutor, as_completed
from groq import Groq
import sherpa_onnx
import subprocess, gc

# 1) Convertir audio a WAV PCM 16-bit 16kHz mono y dividir en fragmentos FLAC < 25 MB
#    ffmpeg -y -i <input> -ac 1 -ar 16000 -sample_fmt s16 final.wav
#    Luego segmentar en partes FLAC (~12-15 min o tamaño controlado < 24 MB):
#    ffmpeg -y -i final.wav -ss <start> -t <dur> -ac 1 -ar 16000 -sample_fmt s16 -c:a flac part_NNN.flac

# 2) Transcripción simultánea vía Groq API (asignando 1 token distinto por fragmento en ronda alfabética)
def transcribe_part(part_path, offset_s, groq_token_row):
    client = Groq(api_key=groq_token_row["api_key"])
    with open(part_path, "rb") as f:
        resp = client.audio.transcriptions.create(
            file=(part_path.name, f.read()),
            model="whisper-large-v3-turbo",
            language="es",
            prompt="Reunión empresarial en español.",
            response_format="verbose_json",
            timestamp_granularities=["word", "segment"],
            temperature=0.0,
        )
    # Ajustar start/end de cada word y segment sumando offset_s
    return resp, offset_s

# 3) Diarización local con sherpa-onnx usando final.wav completo (WAV PCM 16-bit 16kHz mono)
config = sherpa_onnx.OfflineSpeakerDiarizationConfig(
    segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
        pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
            model="/opt/resumen-reuniones-ia/models/sherpa-onnx-pyannote-segmentation-3-0/model.int8.onnx"
        )
    ),
    embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(
        model="/opt/resumen-reuniones-ia/models/speaker-embedding.onnx"
    ),
    clustering=sherpa_onnx.FastClusteringConfig(
        num_clusters=-1,
        threshold=0.5,
    ),
    min_duration_on=0.3,
    min_duration_off=0.5,
)
sd = sherpa_onnx.OfflineSpeakerDiarization(config)
diar_segments = sd.process(samples).sort_by_start_time()
del sd; gc.collect()

# 4) Asignar SPEAKER_XX a cada palabra/segmento de Groq y construir result.json + result.md
```

> [!TIP]
> **Por qué este diseño encaja perfecto con el VPS y Groq:**
> - **Calidad lossless (WAV PCM 16-bit / FLAC 16 kHz mono):** recomendado oficialmente por Groq, sin artefactos de compresión MP3 y listo para entrar directo a `sherpa-onnx`.
> - **Paralelismo por fragmentos + cola por sesión:** si llegan 10 sesiones, se encolan ordenadamente; cada sesión divide su audio en fragmentos FLAC `< 25 MB` y los envía en paralelo usando tokens distintos en rotación alfabética por ronda (`0 → 1 → 2` usos), terminando cada sesión en segundos/pocos minutos.
> - **`sherpa-onnx`** usa ~150-300 MB de RAM en lugar de >1.8 GB que requería WhisperX + PyTorch.

### 6.4 Manejo de tamaño de archivo FLAC y cola en Groq
- El endpoint de audio de Groq tiene límite de **25 MB** por archivo en el tier gratuito (100 MB en developer).
- Un FLAC mono a 16 kHz (16-bit) ocupa típicamente entre **5 y 8 MB cada 10 minutos** (según contenido vocal/silencio).
- `transcriber.py` segmenta automáticamente `final.wav` en fragmentos `.flac` garantizando que **ningún fragmento supere los 24 MB** (por ejemplo segmentos base de 12-15 min, re-partiendo si alguno excede 23 MB) y mide con `ffprobe` la duración exacta de cada fragmento para calcular el `offset_s` acumulado sin deriva de tiempos.
- **Cola global de sesiones:** `_transcription_lock = asyncio.Semaphore(1)` + tabla `sessions` con estado `queued` → `transcribing` → `done`/`error`. Si entran 10 sesiones al mismo tiempo, esperan ordenadamente en cola y se procesan una tras otra.

---

## 7. Documentos de salida por sesión

**Sin cambios respecto a V1.** Se generan exactamente los mismos `result.json` y `result.md` (con `blocks_10min`), manteniendo el mismo contrato con ERP y futuras apps.

---

## 8. Archivos que cambian en ResumenReunionesIA

### Se elimina
| Archivo | Por qué |
|---------|---------|
| `app/api_client.py` | Era el puente con `api.batidospitaya.com`. Ya no existe esa dependencia. |
| `app/tokens.py` | Validaba tokens consultando al ERP. Ahora los tokens son sesiones en SQLite local. |
| `app/gemini_client.py` | La IA se mueve al ERP. Este servicio sólo transcribe. |

### Se modifica
| Archivo | Cambio |
|---------|--------|
| `app/main.py` | Endpoints existentes usan DB local. Se agregan endpoints de sesiones, resultados y rutas `/admin`. |
| `app/config.py` | Eliminar vars del ERP. Agregar `DATA_DIR`, `MODELS_DIR`, `JOBS_DIR`, `ADMIN_PANEL_KEY`, paths de modelos ONNX. |
| `requirements.txt` | Agregar `groq`, `sherpa-onnx`, `aiosqlite`, `soundfile` (o `scipy`/`numpy`). **No requiere `torch`, `faster-whisper` ni `whisperx`.** |

### Se agrega
| Archivo | Descripción |
|---------|-------------|
| `app/database.py` | SQLite — CRUD de `sessions`, `users`, `api_keys`, `groq_tokens` |
| `app/transcriber.py` | Cliente Groq (`whisper-large-v3-turbo` `verbose_json`) + diarización `sherpa-onnx` |
| `app/auth.py` | Validación de `X-Murmullo-Key`, `X-Murmullo-User` y `X-Admin-Key` |
| `app/sessions.py` | Lógica de negocio sobre sesiones |
| `app/static/admin.html` | UI de administración para generar `user_key` y administrar lista de `groq_tokens` |
| `install/nginx/murmullo.gotealoayza.com.conf` | Vhost Nginx nuevo |

---

## 9. Migración del ERP (erp.batidospitaya.com)

**Exactamente igual que en Versión 1.** El ERP no se entera de cómo transcribe el VPS internamente:
- Agrega `murmullo_session_id` en `resumen_reuniones_ia` y `murmullo_user_key` en `operarios`.
- Crea sesiones en `POST /api/sessions`, consulta sesiones `done` en `GET /api/sessions`, descarga el `.md` en `GET /api/sessions/{id}/result?format=md` y ejecuta Gemini en el ERP usando `tipo_reunion`.

---

## 10. Migración de la App del Reloj (ReunionesWatch)

**Exactamente igual que en Versión 1.**
- `VpsApiClient.kt` cambia `BASE_URL` a `https://murmullo.gotealoayza.com/` y agrega `X-Murmullo-Key`.
- `ReunionesApiClient.kt` se reemplaza por `MurmulloApiClient.kt` apuntando al VPS.
- `VpsApiService.kt` / `ReunionesApiService.kt` / `ReunionModels.kt` / `ReunionesRepository.kt` apuntan a `/api/sessions`.

---

## 11. Variables de entorno nuevas (`.env`)

```ini
# ── Almacenamiento ────────────────────────────────────────────
AUDIO_DIR=/opt/resumen-reuniones-ia/audio
DATA_DIR=/opt/resumen-reuniones-ia/data
MODELS_DIR=/opt/resumen-reuniones-ia/models
JOBS_DIR=/opt/resumen-reuniones-ia/jobs

# ── Claves de herramientas (se sincronizan con la DB al arrancar) ──
MURMULLO_KEY_ERP=<clave_64_chars>
MURMULLO_KEY_RELOJ=<clave_64_chars>

# ── Panel de Administración (/admin) ──────────────────────────
ADMIN_PANEL_KEY=<clave_admin_segura>

# ── Modelos sherpa-onnx (diarización local) ───────────────────
SHERPA_SEGMENTATION_MODEL=/opt/resumen-reuniones-ia/models/sherpa-onnx-pyannote-segmentation-3-0/model.int8.onnx
SHERPA_EMBEDDING_MODEL=/opt/resumen-reuniones-ia/models/speaker-embedding.onnx

# ── Servidor ──────────────────────────────────────────────────
PORT=8888
```

**Se eliminan:**
- `REUNIONES_API_TOKEN`, `REUNIONES_API_BASE_URL`, `RESUMEN_TOKEN_ERP`
- `HF_TOKEN` (no requerido en principio con `sherpa-onnx`; confirmar al instalar)

---

## 12. Plan de implementación por fases (Actualizado V2)

> [!IMPORTANT]
> **Protocolo de ejecución por fases:** Al finalizar cada fase se hace una **parada obligatoria** entregando:
> 1. Lista de **entregables implementados y probados**
> 2. Lista de **tests manuales** para que el usuario corrobore la fase
> 3. Espera de **confirmación explícita** antes de arrancar la siguiente fase.

### Fase 1 — DNS y dominio
- [x] Spacechip: crear registro A `murmullo` → `198.211.97.243`
- [x] Repo + VPS: crear `install/nginx/murmullo.gotealoayza.com.conf` y copiar a `/etc/nginx/sites-available/murmullo.gotealoayza.com`
- [x] VPS: habilitar con `ln -s` y `nginx -t && systemctl reload nginx`
- [x] VPS: `certbot --nginx -d murmullo.gotealoayza.com`
- [x] Verificar: `curl https://murmullo.gotealoayza.com/health` → `{"status":"ok"}`

### Fase 2 — Motor de transcripción V2 en el VPS (Groq + sherpa-onnx + FLAC/WAV)
- [x] Instalar `groq`, `sherpa-onnx`, `aiosqlite`, `numpy` en el venv existente (sin PyTorch)
- [x] Descargar modelos ONNX de `sherpa-onnx` (`pyannote-segmentation-3-0` `int8` + modelo de embeddings de voz) desde sus repositorios y confirmar que no requieren `HF_TOKEN`
- [x] Crear `app/transcriber.py`:
  - conversión lossless a WAV PCM 16-bit 16 kHz mono + fragmentación FLAC 16 kHz mono (< 25 MB)
  - envío en paralelo a Groq `whisper-large-v3-turbo` (`verbose_json`, `["word", "segment"]`) rotando tokens por fragmento
  - diarización local con `sherpa-onnx` sobre `final.wav`
  - cruce de timestamps por palabra/segmento y generación de `result.json` + `result.md`
- [x] Script de prueba: transcribir y diarizar un audio real de `/opt/resumen-reuniones-ia/audio/` y medir tiempo + RAM

### Fase 3 — Base de datos local, Cola, Rotación Groq y Panel Admin
- [x] Crear `app/database.py` con SQLite: tablas `sessions`, `api_keys`, `users`, `groq_tokens` (con `name`, `email`, `api_key`, `uses_today`, `last_used_date`)
- [x] Implementar cola secuencial de sesiones + rotación equitativa por ronda en orden alfabético para `groq_tokens`
- [x] Crear `app/auth.py`: validar `X-Murmullo-Key`, `X-Murmullo-User` y `X-Admin-Key`
- [x] Crear `app/sessions.py`: CRUD de sesiones
- [x] Crear UI Admin (`app/static/admin.html` + `/api/admin/*`) para gestionar `users` (`user_key`) y `groq_tokens` (`name`, `email`, `api_key`)

### Fase 4 — Adaptar los endpoints existentes
- [x] Reescribir `main.py`: endpoints de captación usan SQLite local y encolan en la cola secuencial
- [x] Eliminar llamadas a `api_client`, `tokens`, `gemini_client`
- [x] Agregar los nuevos endpoints: `POST /api/sessions`, `GET /api/sessions`, `GET /api/sessions/{id}`, `GET /api/sessions/{id}/result`
- [x] Eliminar archivos obsoletos: `api_client.py`, `tokens.py`, `gemini_client.py`

### Fase 5 — Validación end-to-end (con dominio nuevo)
- [x] Cargar tokens Groq (nombre, correo, token) y crear `user_key` de prueba desde `/admin`
- [x] Crear sesiones vía API → probar cola y rotación alfabética de tokens por ronda (`0 → 1 → 2` usos)
- [x] Verificar formato FLAC/WAV, paralelismo de fragmentos y salida `result.json` + `result.md` con hablantes separados

### Fase 6 — Migrar el Reloj (ReunionesWatch)
- [x] Actualizar `VpsApiClient.kt`, `MurmulloApiClient.kt`, `ReunionesApiService.kt`, `ReunionModels.kt`, `ReunionesRepository.kt`
- [x] Hardcodear `user_key` del usuario actual
- [x] Probar flujo completo, build y deploy al reloj

### Fase 7 — Migrar el ERP
- [x] Agregar `murmullo_session_id` en `resumen_reuniones_ia` y `murmullo_user_key` en `operarios`
- [x] Migrar creación y consulta de resultados al VPS, mover lógica Gemini al ERP
- [x] Generar `user_key` para operarios en `/admin` y registrar en ERP
- [x] Probar flujo completo y eliminar endpoints PHP obsoletos

### Fase 8 — Dar de baja `reuniones.batidospitaya.com`
- [x] Confirmar migración completa de ERP y Reloj (incluyendo las 19 sesiones históricas V1)
- [x] Limpiar configuración obsoleta del repositorio (`install/setup.sh`, `reuniones.batidospitaya.com.conf`, `deploy.yml`, `README.md`)
- [x] Eliminar vhost Nginx, certificado SSL y registro DNS anterior en el VPS / proveedor DNS

---

## 13. Estructura de archivos final en el VPS

```
/opt/resumen-reuniones-ia/
├── docs/
│   ├── PLAN_IMPLEMENTACION_V1.md   ← respaldo histórico (faster-whisper + WhisperX)
│   └── PLAN_IMPLEMENTACION_V2.md   ← plan activo (Groq + sherpa-onnx)
├── app/
│   ├── __init__.py
│   ├── main.py           ← adaptado (sin api_client, sin gemini)
│   ├── audio.py          ← SIN CAMBIOS
│   ├── auth.py           ← NUEVO: valida X-Murmullo-Key y X-Admin-Key
│   ├── database.py       ← NUEVO: SQLite sessions, api_keys, users, groq_tokens
│   ├── sessions.py       ← NUEVO: lógica de negocio
│   ├── transcriber.py    ← NUEVO (V2): Groq API + sherpa-onnx diarization
│   ├── config.py         ← adaptado
│   ├── logger.py         ← SIN CAMBIOS
│   └── static/
│       ├── index.html    ← SIN CAMBIOS
│       ├── grabacion.js  ← SIN CAMBIOS
│       ├── estilos.css   ← SIN CAMBIOS
│       └── admin.html    ← NUEVO: UI para user_keys y groq_tokens
│
├── data/
│   └── murmullo.db       ← SQLite (sessions, api_keys, users, groq_tokens)
│
├── audio/
│   └── <session_id>/
│       ├── chunk_0001.m4a / chunk_0001.webm
│       └── final.mp3
│
├── jobs/
│   └── <session_id>/
│       ├── result.json
│       └── result.md
│
├── models/               ← modelos ONNX (~150-300 MB en total)
│   ├── sherpa-onnx-pyannote-segmentation-3-0/model.int8.onnx
│   └── speaker-embedding.onnx
│
├── venv/
├── requirements.txt
├── .env
└── install/
    ├── nginx/
    │   └── murmullo.gotealoayza.com.conf
    └── systemd/
        └── resumen-reuniones-ia.service
```

---

## 14. Consideraciones críticas (V2)

| Punto | Decisión |
|-------|----------|
| **RAM y CPU** | Transcripción corre en Groq (0 carga en VPS). Diarización `sherpa-onnx` usa ~150-300 MB RAM sin PyTorch. Cola de 1 sesión a la vez para seguridad. |
| **Cola + Paralelismo** | Si llegan 10 sesiones al tiempo se ponen en cola (1 sesión a la vez). Dentro de la sesión activa, los fragmentos FLAC `< 25 MB` se envían en paralelo usando 1 token distinto por fragmento. |
| **Formato de Audio** | Audio maestro lossless **WAV (PCM 16-bit, 16 kHz, mono)** para `sherpa-onnx` y fragmentos lossless **FLAC (16 kHz, mono, 16-bit)** `< 25 MB` para Groq (formato recomendado por Groq). |
| **Cuotas y Rotación Groq** | Tabla `groq_tokens` con `name`, `email`, `api_key`. Rotación por ronda en orden alfabético (`uses_today ASC, LOWER(name) ASC`): todos completan 1 uso antes de que cualquiera pase a 2 usos. |
| **Tiempo de proceso** | 1 h de audio se transcribe en paralelo en segundos y se diariza en ~1-2 minutos totales (frente a 2-4 h en V1). |
| **Disco** | Los modelos ONNX ocupan ~150-300 MB (en lugar de >2 GB de Whisper + PyTorch). WAV/FLAC temporales se borran al terminar la sesión. |
| **tipo_reunion** | No existe en el VPS. ERP lo guarda en su propia BD y lo usa para elegir el prompt de Gemini. |
| **user_key & Groq tokens** | Ambos se administran desde la UI `/admin` del VPS sin tocar base de datos manualmente por SSH. |
| **Seguridad** | HTTPS + API Key por herramienta + `user_key` + `ADMIN_PANEL_KEY` para `/admin`. |
