# Plan de Implementación — Versión 1 (CPU Local: faster-whisper + WhisperX)

> [!NOTE]
> Esta es la **Versión 1** del plan de implementación, conservada como respaldo histórico y referencia en caso de migrar en el futuro a un servidor con mayor capacidad de CPU/RAM.  
> **Versión activa para el VPS actual:** ver [PLAN_IMPLEMENTACION_V2.md](./PLAN_IMPLEMENTACION_V2.md) (Groq API + diarización ligera con `sherpa-onnx`).

---

> [!IMPORTANT]
> El VPS se convierte en un servicio de plataforma puro: **capta audio → transcribe → entrega JSON + MD**. No sabe de ERP, no llama a Gemini, no tiene acceso a ninguna BD externa. Cada cliente (ERP, Reloj, apps futuras) tiene su propia llave, ve sólo sus sesiones, y hace el procesamiento posterior en su propio contexto.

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

### Después
```
[Página web / Reloj / App futura]  ← con API Key propia
        ↓
  ┌─────────────────────────────────────────────────────────┐
  │   VPS — ResumenReunionesIA (murmullo.gotealoayza.com)  │
  │   - gestiona sesiones en SQLite local                   │
  │   - capta chunks de audio                               │
  │   - concatena con ffmpeg                                │
  │   - transcribe con faster-whisper + WhisperX            │
  │   - expone JSON + MD para consulta                      │
  └─────────────────────────────────────────────────────────┘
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

## 3. Modelo de identidad: Source + Usuario

### El problema de antes
El Reloj usaba `creado_por=5` como identificador fijo (hardcodeado). ERP usaba el `codoperario` de la sesión PHP. No había forma de cruzar sesiones entre herramientas del mismo usuario.

### La solución: dos dimensiones separadas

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

La generación de `user_key` se hace desde una **UI de administración interna** del VPS (sólo accesible por el operador). El flujo:
1. En VPS: crear usuario → el sistema genera `user_key`
2. Copiar `user_key` manualmente
3. En tabla `Operarios` del ERP: pegar la `user_key` en un nuevo campo (ej: `murmullo_user_key`)
4. Para un cliente externo: igual, en su propia BD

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

> [!TIP]
> `api_key` → identifica la herramienta (quién puede escribir/leer).  
> `user_key` → identifica la persona (dueño de las sesiones).  
> Se pueden combinar para filtrar: "Dame las sesiones del ERP del usuario X".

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
    -- Es responsabilidad del ERP guardar ese dato en su BD
    -- y aplicar el prompt correspondiente cuando llame a Gemini.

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
    duration_s    REAL,
    speakers      TEXT,                   -- JSON array: ["SPEAKER_00", "SPEAKER_01"]
    model_used    TEXT DEFAULT 'large-v3-turbo',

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

> [!NOTE]
> `tipo_reunion` **no vive en el VPS**. El VPS no sabe si una reunión es "nivel10" o "brainstorming" — eso es información del ERP que determina qué prompt usar con Gemini. El VPS sólo sabe transcribir.

---

## 5. API completa del servicio

### Autenticación
```
X-Murmullo-Key: <api_key_de_la_herramienta>
X-Murmullo-User: <user_key_del_usuario>   ← opcional según el caso
```

---

### 5.1 Gestión de sesiones

#### `POST /api/sessions` — Crear sesión nueva
```json
// Request
{
  "user_key": "uk_a8f3c2e9d1b7...",   // llave del usuario (viene de Operarios.murmullo_user_key)
  "titulo": "Reunión semanal",
  "descripcion": "Revisión de pendientes"
  // tipo_reunion NO se envía al VPS
}

// Response
{
  "session_id": "uuid-v4",
  "token": "hex-48-chars",
  "recording_url": "https://murmullo.gotealoayza.com/?token=abc123",
  "status": "created"
}
```

#### `GET /api/sessions` — Listar (filtradas por API Key)
```
?status=done          → sólo completadas
?user_key=uk_...      → sólo de un usuario específico
?limit=20&offset=0
?since=2026-11-01
```

#### `GET /api/sessions/{id}` — Detalle de una sesión

#### `GET /api/sessions/{id}/result` — **El endpoint clave para ERP y apps**
```
?format=json   → JSON completo estructurado con todos los segmentos
?format=md     → Markdown con timestamps por hablante (para pasar a Gemini)
```
Sin `format`:
```json
{
  "session_id": "...",
  "status": "done",
  "titulo": "Reunión semanal",
  "source": "ERP_PITAYA",
  "user_key": "uk_...",
  "result": {
    "duration_s": 3621,
    "speakers_count": 3,
    "words_count": 28400,
    "blocks_count": 6
  }
}
```

#### `DELETE /api/sessions/{id}/audio` — Borrar audio físico
Llamado por ERP tras confirmar que ya descargó y procesó el resultado.

---

### 5.2 Endpoints de captación (ya existen, se adaptan internamente)
Estos endpoints **no cambian su firma HTTP** — el token en la URL sigue siendo el mismo mecanismo:

| Método | Ruta | Cambio interno |
|--------|------|---------------|
| `POST` | `/api/fragmento/{token}` | Lee sesión de SQLite local (no de ERP) |
| `POST` | `/api/estado/{token}` | Actualiza estado en SQLite local |
| `POST` | `/api/finalizar/{token}` | Inicia transcripción con WhisperX en background |
| `POST` | `/api/reprocesar/{token}` | Re-lanza transcripción si falló |
| `GET` | `/api/info/{token}` | Devuelve info de la sesión para la UI |
| `GET` | `/api/audio_descarga/{token}` | Descarga el audio final |
| `DELETE` | `/api/audio/{session_id}` | Elimina audio físico |

> [!NOTE]
> La firma HTTP es idéntica. Los clientes existentes (browser, Reloj) **no necesitan cambios** para estos endpoints mientras el token siga siendo válido. El cambio es interno: en vez de consultar `api.batidospitaya.com`, el VPS consulta su propia SQLite.

---

## 6. Motor de transcripción (`app/transcriber.py`) — Versión 1

### Stack
- `faster-whisper` large-v3-turbo, int8, cpu
- `whisperx` ≥ 3.8.0 — alineación por palabra + diarización
- `pyannote/speaker-diarization-community-1` (requiere `<HF_TOKEN>` solo para la primera descarga en V1; nunca guardar tokens reales en el repositorio)

### Configuración
```python
model = WhisperModel("large-v3-turbo", device="cpu", compute_type="int8",
                     download_root="/opt/resumen-reuniones-ia/models")
segments, info = model.transcribe(
    audio_path,
    language="es",
    vad_filter=True,                   # VAD Silero: no inventa en silencios
    condition_on_previous_text=False,  # evita bucles
    beam_size=5,
    initial_prompt="Reunión empresarial en español.",
)
# → alineación wav2vec2 + diarización pyannote (min=2, max=6 speakers)
# → liberar cada modelo de RAM antes de cargar el siguiente
```

### Cola: 1 trabajo a la vez (semáforo global)
```python
_transcription_lock = asyncio.Semaphore(1)

async def _transcribir_background(session_id):
    async with _transcription_lock:
        await asyncio.to_thread(transcriber.run, session_id)
```

---

## 7. Documentos de salida por sesión

### `result.json`
```json
{
  "session_id": "uuid", "source": "ERP_PITAYA", "user_key": "uk_...",
  "titulo": "Reunión semanal",
  "transcription": {
    "language": "es", "duration_s": 3621, "model": "large-v3-turbo",
    "speakers": ["SPEAKER_00", "SPEAKER_01", "SPEAKER_02"],
    "segments": [{"start": 0.0, "end": 4.3, "speaker": "SPEAKER_00",
                  "text": "Buenos días.", "avg_logprob": -0.21,
                  "words": [...]}],
    "full_text": "SPEAKER_00: Buenos días...",
    "blocks_10min": [{"block": 1, "range": "00:00-00:10",
                      "speakers_active": ["SPEAKER_00"], "text": "..."}]
  }
}
```

### `result.md` — Para pasar directo a Gemini en ERP
```markdown
# Transcripción — Reunión semanal
**Duración:** 1h 00m | **Hablantes:** 3 | **Fecha:** 2026-11-30

[00:00:00] SPEAKER_00: Buenos días a todos.
[00:00:04] SPEAKER_01: Empezamos con el marcador...

---
## Bloque 1 — 00:00 a 00:10 (SPEAKER_00, SPEAKER_01)
...
## Bloque 2 — 00:10 a 00:20
...
```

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
| `app/main.py` | Endpoints existentes usan DB local. Se agregan endpoints nuevos de sesiones y resultados. |
| `app/config.py` | Eliminar vars del ERP. Agregar `DATA_DIR`, `MODELS_DIR`, `HF_TOKEN`, `WHISPER_MODEL`. |
| `requirements.txt` | Agregar `faster-whisper`, `whisperx`, `aiosqlite`. |

### Se agrega
| Archivo | Descripción |
|---------|-------------|
| `app/database.py` | SQLite — CRUD de sessions, users, api_keys |
| `app/transcriber.py` | Motor faster-whisper + WhisperX |
| `app/auth.py` | Validación de `X-Murmullo-Key` y `X-Murmullo-User` |
| `app/sessions.py` | Lógica de negocio sobre sesiones |
| `install/nginx/murmullo.gotealoayza.com.conf` | Vhost Nginx nuevo |

---

## 9. Migración del ERP (erp.batidospitaya.com)

### Situación actual en ERP
El ERP tiene un módulo en `modulos/sistemas/resumen_reuniones.php` que:
1. Crea registros en su propia BD (`resumen_reuniones_ia`)
2. Genera tokens y los envía al VPS vía `api/resumen_reuniones_ia/crear.php`
3. Llama a `api/resumen_reuniones_ia/guardar_resultado.php` para recibir el resumen

### Qué cambia en ERP

#### A. Crear sesión (en vez de crear en su propia BD primero)
```
ANTES: ERP crea registro en su BD → llama al VPS con el token que ya tiene
DESPUÉS: ERP llama POST /api/sessions al VPS → recibe session_id + token
         → ERP guarda esos datos en su BD (session_id del VPS como referencia)
```

Nuevo campo en la tabla del ERP:
```sql
ALTER TABLE resumen_reuniones_ia 
ADD COLUMN murmullo_session_id VARCHAR(36) NULL;  -- UUID del VPS
```

#### B. Consultar sesiones disponibles
```
GET https://murmullo.gotealoayza.com/api/sessions
Headers: X-Murmullo-Key: <erp_key>
Params: ?status=done&user_key=uk_...
```
El ERP toma las sesiones `done` que aún no tiene en su BD, y las importa.

#### C. Descargar resultado y llamar a Gemini
```
1. GET /api/sessions/{id}/result?format=md
   → texto de la transcripción (~30,000 palabras para 1h)

2. ERP llama a Gemini con el .md y el prompt elegido según tipo_reunion:
   "nivel10" → prompt nivel10
   "general" → prompt general
   etc.
   (esta lógica ya existe en gemini_client.py y se mueve al ERP)

3. ERP guarda resultado_final + resumen en su BD local
```

#### D. Campo `murmullo_user_key` en tabla Operarios del ERP
```sql
ALTER TABLE operarios 
ADD COLUMN murmullo_user_key VARCHAR(64) NULL;
```
Este campo se llena manualmente: el admin genera una `user_key` en el VPS y la pega aquí.

Cuando ERP crea una sesión, envía:
```json
{
  "user_key": operario.murmullo_user_key,  // si existe
  "titulo": "...",
  "descripcion": "..."
}
```

#### E. Eliminar del ERP
- Los endpoints PHP en `api/resumen_reuniones_ia/` que eran el puente con el VPS: `crear.php`, `obtener_por_token.php`, `actualizar_estado.php`, `guardar_resultado.php`, `obtener_key_gemini.php`
- Se reemplazan por llamadas directas al nuevo servicio del VPS

---

## 10. Migración de la App del Reloj (ReunionesWatch)

### Situación actual
El Reloj tiene **dos clientes HTTP separados**:

| Cliente | URL | Para qué |
|---------|-----|---------|
| `ReunionesApiClient` | `proxy.batidospitaya.com` → ERP | Crear reunión, listar, ver detalle |
| `VpsApiClient` | `reuniones.batidospitaya.com` | Subir chunks, estado, finalizar |

### Qué cambia

#### A. `VpsApiClient.kt` — sólo cambia la URL base y se agrega header
```kotlin
// ANTES
private const val BASE_URL = "https://reuniones.batidospitaya.com/"

// DESPUÉS
private const val BASE_URL     = "https://murmullo.gotealoayza.com/"
private const val MURMULLO_KEY = "reloj_pitaya_key_64chars..."  // llave de la herramienta

private val authInterceptor = Interceptor { chain ->
    chain.proceed(chain.request().newBuilder()
        .addHeader("X-Murmullo-Key", MURMULLO_KEY)
        .build())
}
```

Los endpoints de captación (`/api/fragmento/{token}`, `/api/estado/{token}`, `/api/finalizar/{token}`) **no cambian** — misma firma, nuevo dominio.

#### B. `ReunionesApiClient.kt` — se elimina o se redirige al VPS
El Reloj actualmente crea reuniones en el ERP vía `proxy.batidospitaya.com`. Con la nueva arquitectura, crea la sesión directamente en el VPS:

```kotlin
// NUEVO: MurmulloApiClient.kt  (reemplaza a ReunionesApiClient)
private const val BASE_URL     = "https://murmullo.gotealoayza.com/"
private const val MURMULLO_KEY = "reloj_pitaya_key_64chars..."

// Interceptor agrega X-Murmullo-Key + X-Murmullo-User
```

#### C. `VpsApiService.kt` — se agrega crear sesión
```kotlin
// NUEVO endpoint en VpsApiService (ya no se llama a ERP para crear)
@POST("api/sessions")
suspend fun crearSesion(@Body body: CrearSesionRequest): CrearSesionResponse
```

Nuevo modelo:
```kotlin
data class CrearSesionRequest(
    val titulo: String,
    val descripcion: String = "",
    @SerializedName("user_key") val userKey: String  // hardcodeado o desde preferencias
)

data class CrearSesionResponse(
    val session_id: String,
    val token: String,
    val recording_url: String,
    val status: String
)
```

#### D. `ReunionesApiService.kt` — se migra a VPS
```kotlin
// Ya no apunta a proxy.batidospitaya.com sino a murmullo.gotealoayza.com

@GET("api/sessions")
suspend fun listarSesiones(
    @Query("status") status: String? = null,
    @Query("user_key") userKey: String? = null
): ListarSesionesResponse

@GET("api/sessions/{id}")
suspend fun obtenerSesion(@Path("id") id: String): SesionDetalleResponse
```

#### E. `ReunionModels.kt` — se actualiza
```kotlin
// ANTES: ReunionResumen tenía tipo_reunion, creadoPor, etc.
// DESPUÉS: modelo simplificado basado en la respuesta del VPS

data class SesionResumen(
    @SerializedName("session_id") val sessionId: String,
    val token: String,
    val titulo: String,
    val status: String,
    @SerializedName("duration_s") val durationS: Double?,
    val speakers: List<String>?,
    @SerializedName("created_at") val createdAt: String
)

data class SesionDetalle(
    @SerializedName("session_id") val sessionId: String,
    val titulo: String,
    val status: String,
    // No tiene resultado_final ni resumen — esos viven en el ERP
    // El Reloj puede leer el .md de la transcripción directamente:
    @SerializedName("result_md_url") val resultMdUrl: String?,
    @SerializedName("duration_s") val durationS: Double?,
    val speakers: List<String>?
)
```

#### F. `ReunionesRepository.kt` — adaptado
```kotlin
// crearReunion → llama a VPS /api/sessions (no al ERP)
// listarReuniones → llama a VPS /api/sessions (no al ERP)
// obtenerReunion → llama a VPS /api/sessions/{id} (no al ERP)
// actualizarEstado, finalizarReunion → igual que antes (VPS, misma firma)
```

#### G. `user_key` en el Reloj
Por ahora se hardcodea en `VpsApiClient`:
```kotlin
private const val USER_KEY = "uk_a8f3c2e9d1b7..."  // llave de Miguel
```
En el futuro se puede poner en Preferencias compartidas o pantalla de configuración.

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

# ── Hugging Face (descarga única de modelos; definir solo en .env del VPS) ──
HF_TOKEN=<HF_TOKEN>

# ── Servidor ──────────────────────────────────────────────────
PORT=8888

# ── Whisper ───────────────────────────────────────────────────
WHISPER_MODEL=large-v3-turbo
WHISPER_COMPUTE_TYPE=int8
MIN_SPEAKERS=2
MAX_SPEAKERS=6
```

**Se eliminan:**
- `REUNIONES_API_TOKEN`, `REUNIONES_API_BASE_URL`, `RESUMEN_TOKEN_ERP`

---

## 12. Plan de implementación por fases

### Fase 1 — DNS y dominio
- [ ] Spacechip: crear registro A `murmullo` → `198.211.97.243`
- [ ] VPS: crear `/etc/nginx/sites-available/murmullo.gotealoayza.com.conf`
- [ ] VPS: habilitar con `ln -s` y `nginx -t && nginx -s reload`
- [ ] VPS: `certbot --nginx -d murmullo.gotealoayza.com`
- [ ] Verificar: `curl https://murmullo.gotealoayza.com/health` → `{"status":"ok"}`

### Fase 2 — Motor de transcripción en el VPS
- [ ] Instalar faster-whisper, whisperx y dependencias en el venv existente
- [ ] Descargar modelos: `HF_TOKEN=... python -c "import whisperx; ..."`
- [ ] Crear `app/transcriber.py` con gestión de memoria por etapas
- [ ] Script de prueba: transcribir audio de `/opt/resumen-reuniones-ia/audio/` y medir tiempo + RAM

### Fase 3 — Base de datos local
- [ ] Crear `app/database.py` con SQLite: tablas `sessions`, `api_keys`, `users`
- [ ] Función de inicialización con API keys predefinidas
- [ ] Crear `app/auth.py`: validar `X-Murmullo-Key` → obtener source
- [ ] Crear `app/sessions.py`: CRUD de sesiones

### Fase 4 — Adaptar los endpoints existentes
- [ ] Reescribir `main.py`: endpoints de captación usan SQLite local
- [ ] Eliminar llamadas a `api_client`, `tokens`, `gemini_client`
- [ ] Agregar los nuevos endpoints: `POST /api/sessions`, `GET /api/sessions`, `GET /api/sessions/{id}`, `GET /api/sessions/{id}/result`
- [ ] Eliminar archivos obsoletos: `api_client.py`, `tokens.py`, `gemini_client.py`

### Fase 5 — Validación end-to-end (con dominio nuevo)
- [ ] Crear sesión vía API → abrir URL de grabación → grabar 5 min → finalizar
- [ ] Esperar transcripción → verificar `GET /api/sessions/{id}/result?format=md`
- [ ] Validar contenido del JSON y MD

### Fase 6 — Migrar el Reloj (ReunionesWatch)
- [ ] Actualizar `VpsApiClient.kt`: nueva URL + header `X-Murmullo-Key`
- [ ] Actualizar `ReunionesApiClient.kt` → renombrar a `MurmulloApiClient.kt`
- [ ] Actualizar `ReunionesApiService.kt`: endpoints del VPS
- [ ] Actualizar modelos en `ReunionModels.kt`
- [ ] Actualizar `ReunionesRepository.kt`
- [ ] Hardcodear `user_key` del usuario actual
- [ ] Probar flujo completo desde el reloj
- [ ] Build y deploy al reloj

### Fase 7 — Migrar el ERP
- [ ] Agregar campo `murmullo_session_id` en tabla `resumen_reuniones_ia`
- [ ] Agregar campo `murmullo_user_key` en tabla `operarios`
- [ ] Reescribir el módulo PHP de creación de reuniones: llama al VPS en vez de crear localmente
- [ ] Reescribir el módulo PHP de consulta de resultados: descarga MD del VPS
- [ ] Mover la lógica de Gemini del VPS al ERP (básicamente mover `gemini_client.py` a PHP)
- [ ] Generar `user_key` para los operarios en el VPS y registrar en ERP
- [ ] Probar flujo completo desde ERP
- [ ] Eliminar los endpoints PHP obsoletos en `api/resumen_reuniones_ia/`

### Fase 8 — Dar de baja `reuniones.batidospitaya.com`
- [ ] Confirmar que ERP y Reloj están 100% en el nuevo dominio
- [ ] Eliminar el vhost de Nginx para `reuniones.batidospitaya.com`
- [ ] Eliminar el certificado SSL del dominio anterior (o dejarlo expirar)
- [ ] Eliminar el registro DNS en batidospitaya.com

---

## 13. Estructura de archivos final en el VPS

```
/opt/resumen-reuniones-ia/
├── app/
│   ├── __init__.py
│   ├── main.py           ← adaptado (sin api_client, sin gemini)
│   ├── audio.py          ← SIN CAMBIOS
│   ├── auth.py           ← NUEVO: valida X-Murmullo-Key
│   ├── database.py       ← NUEVO: SQLite sessions + api_keys + users
│   ├── sessions.py       ← NUEVO: lógica de negocio
│   ├── transcriber.py    ← NUEVO: faster-whisper + whisperx
│   ├── config.py         ← adaptado
│   ├── logger.py         ← SIN CAMBIOS
│   └── static/           ← SIN CAMBIOS (index.html, grabacion.js, estilos.css)
│
├── data/
│   └── murmullo.db       ← SQLite (sessions, api_keys, users)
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
├── models/
│   ├── large-v3-turbo/
│   └── ...
│
├── venv/
├── requirements.txt
├── .env
└── install/
    ├── nginx/
    │   ├── reuniones.batidospitaya.com.conf   ← existente (se mantiene en transición)
    │   └── murmullo.gotealoayza.com.conf      ← NUEVO
    └── systemd/
        └── resumen-reuniones-ia.service       ← SIN CAMBIOS
```

---

## 14. Consideraciones críticas

| Punto | Decisión |
|-------|----------|
| **RAM** | 1 job a la vez. Semáforo global. Liberar modelo entre etapas. Pico máximo ~1.8 GB. |
| **Tiempo de proceso** | 1 h de audio → ~2-4 h CPU. El cliente hace polling a `GET /api/sessions/{id}`. |
| **Disco** | Modelos ~2 GB. Limpiar `jobs/<id>/` cuando el cliente confirme que ya descargó. |
| **tipo_reunion** | No existe en el VPS. ERP lo guarda en su propia BD y lo usa para elegir el prompt de Gemini. |
| **user_key** | Generada en el VPS. Copiada manualmente a la tabla Operarios del ERP. Para el Reloj: hardcodeada temporalmente. |
| **Transición** | `reuniones.batidospitaya.com` sigue activo hasta que Fase 7 esté validada. |
| **Sin Gemini en el VPS** | El VPS no tiene keys de Gemini. Es audio → texto puro. |
| **Seguridad** | HTTPS + API Key por herramienta + user_key opcional. Tokens de grabación son públicos (sólo sirven para subir audio). Resultados sólo se leen con API Key. |
