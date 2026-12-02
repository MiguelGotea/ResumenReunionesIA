"""
transcriber.py — Motor de transcripción V2 (Groq API + diarización local sherpa-onnx)

Flujo por sesión:
  1. Convierte el audio de entrada a WAV PCM 16-bit, 16 kHz, mono (lossless).
  2. Segmenta el WAV en fragmentos FLAC (16 kHz, mono, 16-bit) estrictamente < 25 MB.
  3. Envía los fragmentos en paralelo a Groq `whisper-large-v3-turbo` (`verbose_json`,
     `timestamp_granularities=["word", "segment"]`), rotando tokens por fragmento.
  4. Ejecuta diarización local sobre el WAV continuo con `sherpa-onnx`
     (pyannote 3.0 ONNX int8 + embeddings NeMo TitaNet ONNX, sin PyTorch).
  5. Fusiona palabras/segmentos con hablantes y escribe `result.json` y `result.md`.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from typing import Callable, Optional

from groq import Groq
import sherpa_onnx

from .logger import get_logger

log = get_logger("transcriber")

DEFAULT_GROQ_MODEL = "whisper-large-v3-turbo"
DEFAULT_LANGUAGE = "es"
DEFAULT_PROMPT = ""
DEFAULT_DIARIZE_THRESHOLD = 0.90
DEFAULT_MAX_SPEAKERS = 6
MAX_FLAC_BYTES = 23 * 1024 * 1024  # Margen seguro bajo el límite de 25 MB de Groq
BASE_CHUNK_SECONDS = 720           # 12 minutos base por fragmento FLAC
BLOCK_SECONDS = 600                # Bloques de 10 minutos en salida JSON / MD


@dataclass
class FlacChunk:
    """Representa un fragmento FLAC listo para enviar a Groq."""
    index: int
    path: Path
    offset_s: float
    duration_s: float
    size_bytes: int


@dataclass
class GroqTokenCandidate:
    """Representa un token de Groq disponible para un fragmento."""
    id: str
    name: str
    email: str
    api_key: str


class StaticTokenPool:
    """Pool simple thread-safe para pruebas CLI sin base de datos."""

    def __init__(self, api_keys: list[str]):
        if not api_keys:
            raise ValueError("Se requiere al menos una API key de Groq.")
        self._lock = threading.Lock()
        self._tokens = [
            GroqTokenCandidate(
                id=f"cli_{i}",
                name=f"CLI_{i:02d}",
                email=f"cli_{i}@local",
                api_key=k.strip(),
            )
            for i, k in enumerate(api_keys)
            if k.strip()
        ]
        self._uses = {t.id: 0 for t in self._tokens}
        self._disabled: set[str] = set()

    def acquire(self, exclude_ids: Optional[set[str]] = None) -> GroqTokenCandidate:
        excluded = exclude_ids or set()
        with self._lock:
            avail = [t for t in self._tokens if t.id not in self._disabled and t.id not in excluded]
            if not avail:
                avail = [t for t in self._tokens if t.id not in self._disabled]
            if not avail:
                raise RuntimeError("No quedan tokens de Groq disponibles.")
            avail.sort(key=lambda t: (self._uses[t.id], t.name.lower(), t.email.lower(), t.id))
            chosen = avail[0]
            self._uses[chosen.id] += 1
            return chosen

    def report_error(self, token_id: str, status_code: Optional[int], message: str) -> None:
        with self._lock:
            if status_code in (401, 403):
                self._disabled.add(token_id)


def _attr(obj, key: str, default=None):
    """Lee un campo tanto de dict como de objeto Pydantic del SDK de Groq."""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _format_hms(seconds: float) -> str:
    """Formatea segundos a HH:MM:SS."""
    total = max(0, int(round(seconds)))
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def _format_hm(seconds: float) -> str:
    """Formatea segundos a HH:MM."""
    total = max(0, int(round(seconds)))
    h = total // 3600
    m = (total % 3600) // 60
    return f"{h:02d}:{m:02d}"


def probe_duration_s(media_path: Path) -> float:
    """Obtiene la duración exacta de un archivo de audio con ffprobe."""
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(media_path),
        ],
        text=True,
    ).strip()
    return float(out)


def convert_to_wav_16k_mono(input_path: Path, wav_path: Path) -> float:
    """Convierte audio a WAV PCM 16-bit, 16 kHz, mono (lossless) y devuelve duración."""
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-i", str(input_path),
            "-ac", "1",
            "-ar", "16000",
            "-sample_fmt", "s16",
            str(wav_path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    dur = probe_duration_s(wav_path)
    log.info(f"WAV 16kHz mono generado: {wav_path.name} ({dur:.1f}s, {wav_path.stat().st_size / (1024*1024):.1f} MB)")
    return dur


def _encode_flac_slice(wav_path: Path, out_flac: Path, start_s: float, duration_s: float) -> None:
    """Extrae un tramo del WAV maestro y lo codifica en FLAC 16 kHz mono 16-bit."""
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-ss", f"{start_s:.3f}",
            "-t", f"{duration_s:.3f}",
            "-i", str(wav_path),
            "-ac", "1",
            "-ar", "16000",
            "-sample_fmt", "s16",
            "-c:a", "flac",
            str(out_flac),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _split_slice_if_needed(
    wav_path: Path,
    chunks_dir: Path,
    start_s: float,
    span_s: float,
    max_bytes: int,
    counter: list[int],
) -> list[Path]:
    """Codifica un tramo a FLAC y, si supera max_bytes, lo subdivide en mitades."""
    idx = counter[0]
    counter[0] += 1
    candidate = chunks_dir / f"part_{idx:04d}.flac"
    _encode_flac_slice(wav_path, candidate, start_s, span_s)

    if candidate.stat().st_size <= max_bytes or span_s <= 30.0:
        return [candidate]

    candidate.unlink(missing_ok=True)
    half = span_s / 2.0
    left = _split_slice_if_needed(wav_path, chunks_dir, start_s, half, max_bytes, counter)
    right = _split_slice_if_needed(wav_path, chunks_dir, start_s + half, span_s - half, max_bytes, counter)
    return left + right


def split_wav_to_flac_chunks(
    wav_path: Path,
    chunks_dir: Path,
    total_duration_s: float,
    base_segment_s: int = BASE_CHUNK_SECONDS,
    max_bytes: int = MAX_FLAC_BYTES,
) -> list[FlacChunk]:
    """Divide `wav_path` en fragmentos FLAC < max_bytes con offsets exactos por ffprobe."""
    chunks_dir.mkdir(parents=True, exist_ok=True)
    raw_paths: list[Path] = []
    counter = [0]

    cursor = 0.0
    while cursor < total_duration_s - 0.05:
        span = min(float(base_segment_s), total_duration_s - cursor)
        raw_paths.extend(
            _split_slice_if_needed(wav_path, chunks_dir, cursor, span, max_bytes, counter)
        )
        cursor += span

    chunks: list[FlacChunk] = []
    offset_acc = 0.0
    for idx, p in enumerate(raw_paths):
        final_p = chunks_dir / f"chunk_{idx:04d}.flac"
        if p != final_p:
            p.rename(final_p)
        dur = probe_duration_s(final_p)
        size_b = final_p.stat().st_size
        chunks.append(
            FlacChunk(
                index=idx,
                path=final_p,
                offset_s=offset_acc,
                duration_s=dur,
                size_bytes=size_b,
            )
        )
        offset_acc += dur

    log.info(
        f"Generados {len(chunks)} fragmentos FLAC 16kHz mono "
        f"(total {sum(c.size_bytes for c in chunks) / (1024*1024):.1f} MB)"
    )
    return chunks


def _extract_status_code(exc: Exception) -> Optional[int]:
    """Extrae código HTTP de excepciones del SDK de Groq si está disponible."""
    return getattr(exc, "status_code", None)


def _transcribe_single_chunk(
    chunk: FlacChunk,
    acquire_token: Callable[[Optional[set[str]]], GroqTokenCandidate],
    report_token_error: Callable[[str, Optional[int], str], None],
    model: str,
    language: str,
    prompt: str,
    max_attempts: int = 4,
) -> dict:
    """Envía un fragmento FLAC a Groq reintentando con otro token si hay error 429/401."""
    excluded: set[str] = set()
    last_exc: Optional[Exception] = None

    for attempt in range(1, max_attempts + 1):
        token = acquire_token(excluded)
        try:
            client = Groq(api_key=token.api_key)
            with open(chunk.path, "rb") as f:
                kwargs = {
                    "file": (chunk.path.name, f.read()),
                    "model": model,
                    "language": language,
                    "response_format": "verbose_json",
                    "timestamp_granularities": ["word", "segment"],
                    "temperature": 0.0,
                }
                if prompt:
                    kwargs["prompt"] = prompt
                resp = client.audio.transcriptions.create(**kwargs)

            words_out = []
            for w in (_attr(resp, "words") or []):
                words_out.append({
                    "word": str(_attr(w, "word", "")),
                    "start": round(float(_attr(w, "start", 0.0)) + chunk.offset_s, 3),
                    "end": round(float(_attr(w, "end", 0.0)) + chunk.offset_s, 3),
                })

            segs_out = []
            for s in (_attr(resp, "segments") or []):
                segs_out.append({
                    "start": round(float(_attr(s, "start", 0.0)) + chunk.offset_s, 3),
                    "end": round(float(_attr(s, "end", 0.0)) + chunk.offset_s, 3),
                    "text": str(_attr(s, "text", "")).strip(),
                    "avg_logprob": _attr(s, "avg_logprob"),
                    "no_speech_prob": _attr(s, "no_speech_prob"),
                })

            log.info(
                f"Fragmento {chunk.index:02d} transcrito ({chunk.size_bytes / (1024*1024):.1f} MB) "
                f"con token '{token.name}' <{token.email}>: {len(words_out)} palabras"
            )
            return {
                "chunk_index": chunk.index,
                "token_id": token.id,
                "token_name": token.name,
                "token_email": token.email,
                "words": words_out,
                "segments": segs_out,
                "text": str(_attr(resp, "text", "")).strip(),
            }
        except Exception as exc:
            status_code = _extract_status_code(exc)
            report_token_error(token.id, status_code, str(exc))
            excluded.add(token.id)
            last_exc = exc
            log.warning(
                f"Fallo fragmento {chunk.index:02d} (intento {attempt}/{max_attempts}, "
                f"token '{token.name}', status={status_code}): {exc}"
            )

    raise RuntimeError(f"Fragmento {chunk.index} falló tras {max_attempts} intentos: {last_exc}")


def transcribe_chunks_parallel(
    chunks: list[FlacChunk],
    acquire_token: Callable[[Optional[set[str]]], GroqTokenCandidate],
    report_token_error: Callable[[str, Optional[int], str], None],
    model: str = DEFAULT_GROQ_MODEL,
    language: str = DEFAULT_LANGUAGE,
    prompt: str = DEFAULT_PROMPT,
    max_workers: int = 6,
) -> tuple[list[dict], list[dict], list[dict]]:
    """Transcribe todos los fragmentos FLAC en paralelo y consolida palabras/segmentos."""
    if not chunks:
        return [], [], []

    workers = max(1, min(len(chunks), max_workers))
    results_by_idx: dict[int, dict] = {}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(
                _transcribe_single_chunk,
                c,
                acquire_token,
                report_token_error,
                model,
                language,
                prompt,
            ): c.index
            for c in chunks
        }
        for fut in as_completed(futures):
            res = fut.result()
            results_by_idx[res["chunk_index"]] = res

    all_words: list[dict] = []
    all_segments: list[dict] = []
    tokens_used: list[dict] = []

    for idx in sorted(results_by_idx):
        item = results_by_idx[idx]
        all_words.extend(item["words"])
        all_segments.extend(item["segments"])
        tokens_used.append({
            "chunk_index": idx,
            "token_id": item["token_id"],
            "name": item["token_name"],
            "email": item["token_email"],
        })

    all_words.sort(key=lambda w: w["start"])
    all_segments.sort(key=lambda s: s["start"])
    return all_words, all_segments, tokens_used


def diarize_wav(
    wav_path: Path,
    segmentation_model: Path,
    embedding_model: Path,
    num_clusters: int = -1,
    threshold: float = DEFAULT_DIARIZE_THRESHOLD,
    max_speakers: int = DEFAULT_MAX_SPEAKERS,
    num_threads: int = 1,
) -> list[dict]:
    """
    Ejecuta diarización offline con sherpa-onnx sobre WAV 16 kHz mono.
    Usa un subproceso con `nice -n 10` cuando está disponible en Linux para no
    bloquear ni competir por CPU/GIL contra el servidor FastAPI.
    """
    if not segmentation_model.exists():
        raise FileNotFoundError(f"Modelo de segmentación no encontrado: {segmentation_model}")
    if not embedding_model.exists():
        raise FileNotFoundError(f"Modelo de embeddings no encontrado: {embedding_model}")

    dur_s = probe_duration_s(wav_path)
    log.info(
        f"Ejecutando diarización sherpa-onnx en subproceso ({dur_s:.1f}s, "
        f"num_clusters={num_clusters}, threshold={threshold})..."
    )

    out_json = wav_path.with_suffix(".diar.json")
    cmd = [
        sys.executable, "-m", "app.diarize_worker",
        "--wav", str(wav_path),
        "--seg-model", str(segmentation_model),
        "--emb-model", str(embedding_model),
        "--out", str(out_json),
        "--num-clusters", str(num_clusters),
        "--threshold", str(threshold),
        "--max-speakers", str(max_speakers),
        "--num-threads", str(num_threads),
    ]
    if shutil.which("nice"):
        cmd = ["nice", "-n", "10", *cmd]

    project_root = Path(__file__).resolve().parent.parent
    sub_env = os.environ.copy()
    sub_env.update({
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
    })
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(project_root),
            env=sub_env,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            err_msg = proc.stderr.strip() or proc.stdout.strip()
            if proc.returncode in (-9, 137):
                log.warning(
                    f"Diarización excedió la RAM disponible del VPS (exit={proc.returncode}, {dur_s:.1f}s); "
                    "se continuará la transcripción completa con SPEAKER_00."
                )
                return []
            raise RuntimeError(
                f"diarize_worker falló (exit={proc.returncode}): {err_msg}"
            )
        payload = json.loads(out_json.read_text(encoding="utf-8"))
        diar_out = payload["segments"]
        num_speakers = payload["num_speakers"]
        log.info(
            f"Diarización completada: {num_speakers} hablantes, {len(diar_out)} intervalos"
        )
        return diar_out
    finally:
        out_json.unlink(missing_ok=True)


def _pick_speaker_for_span(start: float, end: float, diar_segments: list[dict]) -> str:
    """Asigna el SPEAKER_XX con mayor solapamiento temporal o el más cercano."""
    if not diar_segments:
        return "SPEAKER_00"

    overlaps: dict[str, float] = {}
    for d in diar_segments:
        ov = min(end, d["end"]) - max(start, d["start"])
        if ov > 0:
            overlaps[d["speaker"]] = overlaps.get(d["speaker"], 0.0) + ov

    if overlaps:
        return max(overlaps.items(), key=lambda kv: kv[1])[0]

    mid = (start + end) / 2.0
    nearest = min(
        diar_segments,
        key=lambda d: 0.0 if d["start"] <= mid <= d["end"] else min(abs(mid - d["start"]), abs(mid - d["end"])),
    )
    return nearest["speaker"]


def _attach_confidence_metrics(merged_segments: list[dict], groq_segments: list[dict]) -> None:
    """Asocia avg_logprob y no_speech_prob promedio desde los segmentos de Groq."""
    for seg in merged_segments:
        overlapping = [
            g for g in groq_segments
            if min(seg["end"], g["end"]) > max(seg["start"], g["start"])
        ]
        logprobs = [g["avg_logprob"] for g in overlapping if g.get("avg_logprob") is not None]
        nospeech = [g["no_speech_prob"] for g in overlapping if g.get("no_speech_prob") is not None]
        seg["avg_logprob"] = round(sum(logprobs) / len(logprobs), 4) if logprobs else None
        seg["no_speech_prob"] = round(sum(nospeech) / len(nospeech), 4) if nospeech else None


def merge_words_and_diarization(
    words: list[dict],
    groq_segments: list[dict],
    diar_segments: list[dict],
) -> tuple[list[dict], list[dict]]:
    """Cruza palabras/segmentos de Groq con los intervalos de hablantes de sherpa-onnx."""
    if not words:
        merged = []
        for g in groq_segments:
            spk = _pick_speaker_for_span(g["start"], g["end"], diar_segments)
            merged.append({
                "start": g["start"],
                "end": g["end"],
                "speaker": spk,
                "text": g["text"],
                "avg_logprob": g.get("avg_logprob"),
                "no_speech_prob": g.get("no_speech_prob"),
                "words": [],
            })
        return merged, []

    tagged_words: list[dict] = []
    for w in words:
        spk = _pick_speaker_for_span(w["start"], w["end"], diar_segments)
        tagged_words.append({**w, "speaker": spk})

    merged: list[dict] = []
    cur: Optional[dict] = None

    for w in tagged_words:
        word_text = w["word"].strip()
        if not word_text:
            continue

        same_speaker = cur is not None and cur["speaker"] == w["speaker"]
        small_pause = cur is not None and (w["start"] - cur["end"]) <= 1.5
        reasonable_len = cur is not None and (w["end"] - cur["start"]) <= 45.0

        if same_speaker and small_pause and reasonable_len:
            cur["end"] = max(cur["end"], w["end"])
            cur["text"] = f"{cur['text']} {word_text}".strip()
            cur["words"].append({"word": word_text, "start": w["start"], "end": w["end"]})
        else:
            if cur is not None:
                merged.append(cur)
            cur = {
                "start": w["start"],
                "end": w["end"],
                "speaker": w["speaker"],
                "text": word_text,
                "words": [{"word": word_text, "start": w["start"], "end": w["end"]}],
            }

    if cur is not None:
        merged.append(cur)

    _attach_confidence_metrics(merged, groq_segments)
    return merged, tagged_words


def build_outputs(
    session_meta: dict,
    merged_segments: list[dict],
    duration_s: float,
    tokens_used: list[dict],
    chunks_count: int,
    model_name: str = DEFAULT_GROQ_MODEL,
) -> tuple[dict, str]:
    """Construye la estructura JSON principal y el documento Markdown con bloques de 10 min."""
    speakers = sorted({s["speaker"] for s in merged_segments}) or ["SPEAKER_00"]

    blocks_map: dict[int, dict] = {}
    for seg in merged_segments:
        b_idx = int(seg["start"] // BLOCK_SECONDS)
        if b_idx not in blocks_map:
            b_start = b_idx * BLOCK_SECONDS
            b_end = min((b_idx + 1) * BLOCK_SECONDS, duration_s)
            blocks_map[b_idx] = {
                "block": b_idx + 1,
                "range": f"{_format_hms(b_start)} - {_format_hms(b_end)}",
                "range_short": f"{_format_hm(b_start)} a {_format_hm(b_end)}",
                "speakers": set(),
                "lines": [],
            }
        blocks_map[b_idx]["speakers"].add(seg["speaker"])
        blocks_map[b_idx]["lines"].append(f"[{_format_hms(seg['start'])}] {seg['speaker']}: {seg['text']}")

    blocks_10min = [
        {
            "block": b["block"],
            "range": b["range"],
            "speakers_active": sorted(b["speakers"]),
            "text": "\n".join(b["lines"]),
        }
        for _, b in sorted(blocks_map.items())
    ]

    full_lines = [f"[{_format_hms(s['start'])}] {s['speaker']}: {s['text']}" for s in merged_segments]
    full_text = "\n".join(full_lines)

    def _to_md_turns(lines: list[str]) -> str:
        formatted: list[str] = []
        for ln in lines:
            # Formato Markdown con negrita y doble salto para que cada turno sea un párrafo/línea aparte
            if ln.startswith("[") and "] " in ln and ": " in ln:
                head, body = ln.split(": ", 1)
                formatted.append(f"**{head}:** {body}")
            else:
                formatted.append(ln)
        return "\n\n".join(formatted)

    md_full_text = _to_md_turns(full_lines)

    fecha_iso = session_meta.get("created_at") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    titulo = session_meta.get("titulo") or session_meta.get("session_id") or "Reunión"

    result_json = {
        "session_id": session_meta.get("session_id", ""),
        "source": session_meta.get("source", ""),
        "user_key": session_meta.get("user_key"),
        "titulo": titulo,
        "metadata": {
            "fecha": fecha_iso,
            "duration_s": round(duration_s, 2),
            "language": DEFAULT_LANGUAGE,
            "model": model_name,
            "diarization": "sherpa-onnx:pyannote-3.0-int8+nemo-titanet-small",
            "sherpa_onnx_version": getattr(sherpa_onnx, "__version__", "unknown"),
            "audio_chunks_flac": chunks_count,
            "groq_tokens_used": tokens_used,
        },
        "transcription": {
            "language": DEFAULT_LANGUAGE,
            "duration_s": round(duration_s, 2),
            "model": model_name,
            "speakers": speakers,
            "segments": merged_segments,
            "full_text": full_text,
            "blocks_10min": blocks_10min,
        },
    }

    md_parts = [
        f"# Transcripción — {titulo}",
        (
            f"**Duración:** {_format_hms(duration_s)} | "
            f"**Hablantes:** {len(speakers)} | "
            f"**Fecha:** {fecha_iso[:10]}"
        ),
        "",
        "---",
        "",
        md_full_text if md_full_text else "_[Sin contenido de voz detectado]_",
    ]

    if blocks_10min:
        md_parts.extend(["", "---", ""])
        for b_idx, block in enumerate(blocks_10min):
            b_meta = blocks_map[b_idx]
            spk_str = ", ".join(block["speakers_active"])
            md_parts.append(f"## Bloque {block['block']} — {b_meta['range_short']} ({spk_str})")
            md_parts.append(_to_md_turns(b_meta["lines"]))
            md_parts.append("")

    return result_json, "\n".join(md_parts).strip() + "\n"


def transcribe_audio_file(
    input_audio_path: Path,
    output_dir: Path,
    segmentation_model: Path,
    embedding_model: Path,
    acquire_token: Callable[[Optional[set[str]]], GroqTokenCandidate],
    report_token_error: Callable[[str, Optional[int], str], None],
    session_meta: Optional[dict] = None,
    groq_model: str = DEFAULT_GROQ_MODEL,
    language: str = DEFAULT_LANGUAGE,
    prompt: str = DEFAULT_PROMPT,
    num_clusters: int = -1,
    diarize_threshold: float = DEFAULT_DIARIZE_THRESHOLD,
    max_speakers: int = DEFAULT_MAX_SPEAKERS,
) -> dict:
    """
    Ejecuta el pipeline completo V2 sobre un archivo de audio y guarda
    `result.json` y `result.md` en `output_dir`.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    work_dir = output_dir / "_tmp_work"
    work_dir.mkdir(parents=True, exist_ok=True)

    wav_path = work_dir / "final.wav"
    chunks_dir = work_dir / "flac_chunks"
    groq_cache_path = output_dir / "groq_cache.json"

    try:
        duration_s = convert_to_wav_16k_mono(input_audio_path, wav_path)

        cached = None
        if groq_cache_path.exists():
            try:
                cand = json.loads(groq_cache_path.read_text(encoding="utf-8"))
                if abs(float(cand.get("duration_s", -1)) - duration_s) < 2.0:
                    cached = cand
                    log.info(f"Reutilizando caché de Groq ({groq_cache_path.name}) para evitar re-consumir tokens.")
            except Exception:
                cached = None

        if cached is not None:
            all_words = cached["all_words"]
            groq_segments = cached["groq_segments"]
            tokens_used = cached["tokens_used"]
            chunks_count = int(cached["chunks_count"])
        else:
            chunks = split_wav_to_flac_chunks(wav_path, chunks_dir, duration_s)
            chunks_count = len(chunks)
            all_words, groq_segments, tokens_used = transcribe_chunks_parallel(
                chunks=chunks,
                acquire_token=acquire_token,
                report_token_error=report_token_error,
                model=groq_model,
                language=language,
                prompt=prompt,
            )
            groq_cache_path.write_text(
                json.dumps(
                    {
                        "duration_s": duration_s,
                        "chunks_count": chunks_count,
                        "all_words": all_words,
                        "groq_segments": groq_segments,
                        "tokens_used": tokens_used,
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            # Liberar los FLAC temporales antes de correr diarización en RAM limitada
            shutil.rmtree(chunks_dir, ignore_errors=True)

        diar_segments = diarize_wav(
            wav_path=wav_path,
            segmentation_model=segmentation_model,
            embedding_model=embedding_model,
            num_clusters=num_clusters,
            threshold=diarize_threshold,
            max_speakers=max_speakers,
            num_threads=1,
        )

        merged_segments, _ = merge_words_and_diarization(all_words, groq_segments, diar_segments)
        result_json, result_md = build_outputs(
            session_meta=session_meta or {},
            merged_segments=merged_segments,
            duration_s=duration_s,
            tokens_used=tokens_used,
            chunks_count=chunks_count,
            model_name=groq_model,
        )

        json_path = output_dir / "result.json"
        md_path = output_dir / "result.md"
        json_path.write_text(json.dumps(result_json, ensure_ascii=False, indent=2), encoding="utf-8")
        md_path.write_text(result_md, encoding="utf-8")
        groq_cache_path.unlink(missing_ok=True)

        return {
            "json_path": json_path,
            "md_path": md_path,
            "duration_s": duration_s,
            "speakers": result_json["transcription"]["speakers"],
            "segments_count": len(merged_segments),
            "chunks_count": chunks_count,
            "tokens_used": tokens_used,
        }
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
