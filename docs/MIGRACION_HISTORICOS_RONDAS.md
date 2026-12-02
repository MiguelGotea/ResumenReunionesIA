# Migración por Rondas de Grabaciones Históricas (V1 → Murmullo V2)

Guía paso a paso para migrar las **16 carpetas numéricas restantes** en `/opt/resumen-reuniones-ia/audio/` sin saturar la cuota diaria de Groq ni ejecutar Gemini IA innecesariamente.

> **Estado actual (19 carpetas totales):**
> - **Completadas (3):** `18` (~27.0 MB), `20` (~1.4 MB), `31` (~50.3 MB)
> - **Pendientes (16):** `9, 12, 13, 14, 15, 16, 17, 21, 22, 25, 27, 28, 29, 30, 32, 33`

---

## Paso 0 — Prerrequisito antes de iniciar la Ronda 1

1. **Despliega ambos repositorios** si aún no lo hiciste tras los últimos ajustes:
   - `ResumenReunionesIA` (para que `result.md` ya incluya doble salto `\n\n` por turno).
   - `erp.batidospitaya.com` (para que la pestaña **Transcripción** renderice estilo chat).
2. **Conéctate al VPS por SSH** y prepara la carpeta de trabajo y tu `user_key` (`Operarios.murmullo_user_key` o desde `https://murmullo.gotealoayza.com/admin`):
   ```bash
   cd /opt/resumen-reuniones-ia
   USER_KEY="uk_TU_USER_KEY_AQUI"
   ./venv/bin/python scripts/migrar_audios_v1.py --list
   ```
   *(Verifica en `https://murmullo.gotealoayza.com/admin` que tengas tokens Groq activos disponibles antes de lanzar cada ronda).*

---

## Reglas para cada ronda

1. **Ejecuta 1 ronda a la vez** (aprox. `75–111 MB` / 2–3 sesiones por ronda para cuidar la cuota diaria de Groq).
2. **Espera a que la cola termine** viendo `journalctl -u resumen-reuniones-ia -f` hasta leer `Transcripción completada (...)` para todos los IDs de esa ronda (sal con `Ctrl+C` cuando terminen).
3. **Obtén los `UPDATE` SQL generados** con `cat /tmp/ronda_X.sql` y ejecútalos en **phpMyAdmin del ERP**.
   - **No presiones `Registrar e Importar IA`** en el ERP: al correr el `UPDATE`, los registros desaparecen del panel externo y quedan vinculados a su fila histórica conservando su resumen Gemini original (**0 tokens de Gemini**).
4. Para guardar el texto diarizado en MySQL cuando necesites verlo en una fila histórica, ábrela (<kbd>👁️</kbd>) → pestaña **Transcripción** → **`Solicitar Transcripción Exacta`** (descarga `.md` al instante sin llamar a Gemini).

---

## Ronda 1 — ~78.6 MB (3 sesiones: 2 cortas + 1 muy larga)

Incluye: `21` (`0.46 MB`), `27` (`5.03 MB`), `32` (`73.13 MB`).

```bash
cd /opt/resumen-reuniones-ia
./venv/bin/python scripts/migrar_audios_v1.py --ids 21,27,32 --user-key "$USER_KEY" --sql-out /tmp/ronda_1.sql
journalctl -u resumen-reuniones-ia -f
```

Cuando terminen las 3 transcripciones en el log, imprime los `UPDATE` para el ERP:

```bash
cat /tmp/ronda_1.sql
```

Ejecuta en **phpMyAdmin** las 3 sentencias impresas (`WHERE id IN (21, 27, 32)`):

```sql
-- Plantilla generada automáticamente en /tmp/ronda_1.sql:
UPDATE resumen_reuniones_ia SET murmullo_session_id = '<SESSION_ID_21>', token = '<TOKEN_21>', murmullo_source = COALESCE(murmullo_source, 'ERP_PITAYA') WHERE id = 21;
UPDATE resumen_reuniones_ia SET murmullo_session_id = '<SESSION_ID_27>', token = '<TOKEN_27>', murmullo_source = COALESCE(murmullo_source, 'ERP_PITAYA') WHERE id = 27;
UPDATE resumen_reuniones_ia SET murmullo_session_id = '<SESSION_ID_32>', token = '<TOKEN_32>', murmullo_source = COALESCE(murmullo_source, 'ERP_PITAYA') WHERE id = 32;
```

---

## Ronda 2 — ~78.4 MB (2 sesiones)

Incluye: `16` (`29.57 MB`), `22` (`48.82 MB`).

```bash
cd /opt/resumen-reuniones-ia
./venv/bin/python scripts/migrar_audios_v1.py --ids 16,22 --user-key "$USER_KEY" --sql-out /tmp/ronda_2.sql
journalctl -u resumen-reuniones-ia -f
```

Al terminar en el log:

```bash
cat /tmp/ronda_2.sql
```

Ejecuta en **phpMyAdmin** los `UPDATE` devueltos para `id = 16` e `id = 22`.

---

## Ronda 3 — ~84.6 MB (2 sesiones)

Incluye: `13` (`32.99 MB`), `29` (`51.65 MB`).

```bash
cd /opt/resumen-reuniones-ia
./venv/bin/python scripts/migrar_audios_v1.py --ids 13,29 --user-key "$USER_KEY" --sql-out /tmp/ronda_3.sql
journalctl -u resumen-reuniones-ia -f
```

Al terminar en el log:

```bash
cat /tmp/ronda_3.sql
```

Ejecuta en **phpMyAdmin** los `UPDATE` devueltos para `id = 13` e `id = 29`.

---

## Ronda 4 — ~85.5 MB (2 sesiones)

Incluye: `30` (`40.68 MB`), `25` (`44.80 MB`).

```bash
cd /opt/resumen-reuniones-ia
./venv/bin/python scripts/migrar_audios_v1.py --ids 30,25 --user-key "$USER_KEY" --sql-out /tmp/ronda_4.sql
journalctl -u resumen-reuniones-ia -f
```

Al terminar en el log:

```bash
cat /tmp/ronda_4.sql
```

Ejecuta en **phpMyAdmin** los `UPDATE` devueltos para `id = 30` e `id = 25`.

---

## Ronda 5 — ~91.1 MB (2 sesiones)

Incluye: `28` (`44.34 MB`), `12` (`46.72 MB`).

```bash
cd /opt/resumen-reuniones-ia
./venv/bin/python scripts/migrar_audios_v1.py --ids 28,12 --user-key "$USER_KEY" --sql-out /tmp/ronda_5.sql
journalctl -u resumen-reuniones-ia -f
```

Al terminar en el log:

```bash
cat /tmp/ronda_5.sql
```

Ejecuta en **phpMyAdmin** los `UPDATE` devueltos para `id = 28` e `id = 12`.

---

## Ronda 6 — ~103.4 MB (2 sesiones)

Incluye: `14` (`50.85 MB`), `33` (`52.53 MB`).

```bash
cd /opt/resumen-reuniones-ia
./venv/bin/python scripts/migrar_audios_v1.py --ids 14,33 --user-key "$USER_KEY" --sql-out /tmp/ronda_6.sql
journalctl -u resumen-reuniones-ia -f
```

Al terminar en el log:

```bash
cat /tmp/ronda_6.sql
```

Ejecuta en **phpMyAdmin** los `UPDATE` devueltos para `id = 14` e `id = 33`.

---

## Ronda 7 — ~110.9 MB (2 sesiones)

Incluye: `15` (`53.60 MB`), `17` (`57.26 MB`).

```bash
cd /opt/resumen-reuniones-ia
./venv/bin/python scripts/migrar_audios_v1.py --ids 15,17 --user-key "$USER_KEY" --sql-out /tmp/ronda_7.sql
journalctl -u resumen-reuniones-ia -f
```

Al terminar en el log:

```bash
cat /tmp/ronda_7.sql
```

Ejecuta en **phpMyAdmin** los `UPDATE` devueltos para `id = 15` e `id = 17`.

---

## Ronda 8 — ~63.2 MB (1 sesión final)

Incluye: `9` (`final.mp3` de `63.20 MB`; la carpeta también contiene `final.webm`, el script toma `final.mp3` por prioridad).

```bash
cd /opt/resumen-reuniones-ia
./venv/bin/python scripts/migrar_audios_v1.py --ids 9 --user-key "$USER_KEY" --sql-out /tmp/ronda_8.sql
journalctl -u resumen-reuniones-ia -f
```

Al terminar en el log:

```bash
cat /tmp/ronda_8.sql
```

Ejecuta en **phpMyAdmin** el `UPDATE` devuelto para `id = 9`.

---

## Verificación final tras completar las 8 rondas

1. Confirma en el VPS que las 19 carpetas numéricas tienen `.migrated_v2.json`:
   ```bash
   ./venv/bin/python scripts/migrar_audios_v1.py --list
   ```
   Todas deben mostrar `[YA MIGRADA]`.
2. Si deseas comprobar en phpMyAdmin qué filas históricas aún no tienen vínculo V2:
   ```sql
   SELECT id, titulo, estado, audio_borrado, murmullo_session_id
   FROM resumen_reuniones_ia
   WHERE murmullo_session_id IS NULL
   ORDER BY id;
   ```
3. **Limpieza opcional de disco (solo cuando ya hayas verificado todas en el ERP):** como `migrar_audios_v1.py` usó hardlinks, borrar una carpeta numérica vieja no afecta al nuevo `<session_id>` (y si ya aprobaste y borraste audio en el ERP, el archivo original no se libera del disco hasta eliminar la carpeta numérica legacy correspondiente).
