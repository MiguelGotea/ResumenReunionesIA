"""
diarize_worker.py — Subproceso aislado (nice +10) para ejecutar diarización sherpa-onnx
sin bloquear el event loop ni el GIL de Uvicorn en VPS de 1 vCPU, liberando toda la
memoria ONNX al finalizar el proceso.
"""

from __future__ import annotations

import argparse
import gc
import json
from pathlib import Path
from typing import Optional
import wave

import numpy as np
import sherpa_onnx


WINDOW_THRESHOLD_S = 2400.0   # <= 40 min usa diarización directa; > 40 min usa ventanas
WINDOW_SIZE_S = 1200.0        # Ventanas de 20 min (~76.8 MB float32 c/u)
CENTROID_MERGE_SIM = 0.45     # Similitud coseno mínima entre ventanas para mismo hablante


def _set_high_oom_score() -> None:
    """
    Aumenta `oom_score_adj` de este subproceso para que, si la RAM del VPS llega
    al límite, el kernel termine solo el worker y nunca el servicio principal.
    """
    try:
        Path("/proc/self/oom_score_adj").write_text("500", encoding="utf-8")
    except OSError:
        pass


def _read_wav_frames_float32(
    wf: wave.Wave_read,
    target_frames: int,
    channels: int,
    sample_rate: int,
) -> np.ndarray:
    """Lee hasta `target_frames` de un WAV PCM 16-bit hacia un único arreglo float32."""
    samples = np.empty(target_frames, dtype=np.float32)
    chunk_frames = max(16000, min(target_frames, sample_rate * 10))
    scale = np.float32(1.0 / 32768.0)
    offset = 0

    while offset < target_frames:
        to_read = min(chunk_frames, target_frames - offset)
        raw = wf.readframes(to_read)
        if not raw:
            break
        arr = np.frombuffer(raw, dtype=np.int16)
        if channels > 1:
            arr = arr.reshape(-1, channels)[:, 0]
        count = len(arr)
        target = samples[offset:offset + count]
        np.copyto(target, arr, casting="unsafe")
        target *= scale
        offset += count

    if offset < target_frames:
        return samples[:offset]
    return samples


def _read_wav_float32(wav_path: Path) -> tuple[np.ndarray, int]:
    """Lee un WAV PCM 16-bit completo en bloques pequeños hacia float32."""
    with wave.open(str(wav_path), "rb") as wf:
        channels = wf.getnchannels()
        sample_width = wf.getsampwidth()
        sample_rate = wf.getframerate()
        nframes = wf.getnframes()

        if sample_width != 2:
            raise ValueError(f"Se esperaba PCM 16-bit (sampwidth=2), recibido {sample_width}")

        samples = _read_wav_frames_float32(wf, nframes, channels, sample_rate)
    return samples, sample_rate


def _build_diarizer(
    segmentation_model: Path,
    embedding_model: Path,
    num_clusters: int,
    threshold: float,
    num_threads: int,
) -> sherpa_onnx.OfflineSpeakerDiarization:
    config = sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                model=str(segmentation_model)
            ),
            num_threads=num_threads,
            debug=False,
            provider="cpu",
        ),
        embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=str(embedding_model),
            num_threads=num_threads,
            debug=False,
            provider="cpu",
        ),
        clustering=sherpa_onnx.FastClusteringConfig(
            num_clusters=num_clusters,
            threshold=threshold,
        ),
        min_duration_on=0.6,
        min_duration_off=0.5,
    )
    return sherpa_onnx.OfflineSpeakerDiarization(config)


def _diarize_array(
    samples: np.ndarray,
    sample_rate: int,
    segmentation_model: Path,
    embedding_model: Path,
    num_clusters: int,
    threshold: float,
    max_speakers: int,
    num_threads: int,
) -> tuple[list[tuple[float, float, int]], int]:
    """Ejecuta diarización sobre un arreglo float32 y retorna [(start, end, spk_int)]."""
    diarizer = None
    try:
        diarizer = _build_diarizer(segmentation_model, embedding_model, num_clusters, threshold, num_threads)
        if sample_rate != diarizer.sample_rate:
            raise ValueError(
                f"Sample rate inválido {sample_rate} Hz (sherpa-onnx espera {diarizer.sample_rate} Hz)"
            )

        result = diarizer.process(samples)
        if num_clusters <= 0 and max_speakers > 0 and result.num_speakers > max_speakers:
            del diarizer
            gc.collect()
            diarizer = _build_diarizer(segmentation_model, embedding_model, max_speakers, threshold, num_threads)
            result = diarizer.process(samples)

        segs = [
            (float(seg.start), float(seg.end), int(seg.speaker))
            for seg in result.sort_by_start_time()
        ]
        return segs, int(result.num_speakers)
    finally:
        if diarizer is not None:
            del diarizer
        gc.collect()


def _extract_local_centroids(
    samples: np.ndarray,
    sample_rate: int,
    local_segs: list[tuple[float, float, int]],
    embedding_model: Path,
    num_threads: int,
) -> dict[int, Optional[np.ndarray]]:
    """Calcula el vector embedding L2-normalizado promedio de cada hablante local."""
    by_spk: dict[int, list[tuple[float, float]]] = {}
    for start_s, end_s, spk in local_segs:
        by_spk.setdefault(spk, []).append((start_s, end_s))

    cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
        model=str(embedding_model),
        num_threads=num_threads,
        debug=False,
        provider="cpu",
    )
    extractor = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
    centroids: dict[int, Optional[np.ndarray]] = {}
    max_slice_samples = int(8.0 * sample_rate)

    try:
        for spk, intervals in by_spk.items():
            # Priorizar los 5 segmentos más largos >= 1.0s para un centroid estable
            ranked = sorted(intervals, key=lambda it: it[1] - it[0], reverse=True)
            chosen = [it for it in ranked if (it[1] - it[0]) >= 1.0][:5]
            if not chosen:
                chosen = [it for it in ranked if (it[1] - it[0]) >= 0.4][:2]

            vecs: list[np.ndarray] = []
            for start_s, end_s in chosen:
                i0 = max(0, int(start_s * sample_rate))
                i1 = min(len(samples), int(end_s * sample_rate), i0 + max_slice_samples)
                if i1 - i0 < int(0.4 * sample_rate):
                    continue
                stream = extractor.create_stream()
                stream.accept_waveform(sample_rate, samples[i0:i1])
                stream.input_finished()
                if extractor.is_ready(stream):
                    vec = np.asarray(extractor.compute(stream), dtype=np.float32)
                    norm = float(np.linalg.norm(vec))
                    if norm > 1e-6:
                        vecs.append(vec / norm)

            if vecs:
                mean_vec = np.mean(vecs, axis=0)
                norm = float(np.linalg.norm(mean_vec))
                centroids[spk] = (mean_vec / norm) if norm > 1e-6 else None
            else:
                centroids[spk] = None
    finally:
        del extractor
        gc.collect()

    return centroids


def _cluster_window_speakers(
    window_entries: list[dict],
    raw_segments: list[tuple[int, int, float, float]],
    num_clusters: int,
    max_speakers: int,
    sim_threshold: float = CENTROID_MERGE_SIM,
) -> tuple[list[dict], int]:
    """
    Agrupa hablantes locales de múltiples ventanas usando similitud coseno de
    sus centroides para mantener SPEAKER_XX consistente en audios largos.
    """
    if not raw_segments:
        return [], 0

    clusters: list[dict] = []
    no_vec_keys: list[tuple[int, int]] = []
    for entry in window_entries:
        if entry["vec"] is None:
            no_vec_keys.append((entry["win_idx"], entry["local_spk"]))
        else:
            clusters.append({
                "members": {(entry["win_idx"], entry["local_spk"])},
                "windows": {entry["win_idx"]},
                "vec": entry["vec"],
                "weight": max(0.5, float(entry["speech_s"])),
                "first_t": float(entry["first_t"]),
            })

    target_max = num_clusters if num_clusters > 0 else (max_speakers if max_speakers > 0 else 0)

    while len(clusters) > 1:
        best_sim = -2.0
        best_pair = None
        allow_same_win = target_max > 0 and len(clusters) > target_max

        for i in range(len(clusters)):
            for j in range(i + 1, len(clusters)):
                if not allow_same_win and not clusters[i]["windows"].isdisjoint(clusters[j]["windows"]):
                    continue
                sim = float(np.dot(clusters[i]["vec"], clusters[j]["vec"]))
                if sim > best_sim:
                    best_sim = sim
                    best_pair = (i, j)

        # Fallback por si solo quedan pares de la misma ventana cuando hay que respetar target_max
        if best_pair is None and target_max > 0 and len(clusters) > target_max:
            for i in range(len(clusters)):
                for j in range(i + 1, len(clusters)):
                    sim = float(np.dot(clusters[i]["vec"], clusters[j]["vec"]))
                    if sim > best_sim:
                        best_sim = sim
                        best_pair = (i, j)

        if best_pair is None:
            break

        must_merge = target_max > 0 and len(clusters) > target_max
        if not must_merge and best_sim < sim_threshold:
            break

        i, j = best_pair
        ci, cj = clusters[i], clusters[j]
        w_tot = ci["weight"] + cj["weight"]
        merged_vec = ci["vec"] * ci["weight"] + cj["vec"] * cj["weight"]
        norm = float(np.linalg.norm(merged_vec))
        if norm > 1e-6:
            merged_vec = merged_vec / norm

        clusters[i] = {
            "members": ci["members"] | cj["members"],
            "windows": ci["windows"] | cj["windows"],
            "vec": merged_vec,
            "weight": w_tot,
            "first_t": min(ci["first_t"], cj["first_t"]),
        }
        clusters.pop(j)

    # Orden cronológico por primera aparición -> SPEAKER_00, SPEAKER_01, ...
    clusters.sort(key=lambda c: c["first_t"])
    key_to_global: dict[tuple[int, int], str] = {}
    for idx, cl in enumerate(clusters):
        label = f"SPEAKER_{idx:02d}"
        for member in cl["members"]:
            key_to_global[member] = label

    fallback_label = "SPEAKER_00"
    for k in no_vec_keys:
        key_to_global[k] = fallback_label

    diar_out: list[dict] = []
    for win_idx, local_spk, start_s, end_s in raw_segments:
        label = key_to_global.get((win_idx, local_spk), fallback_label)
        if diar_out and diar_out[-1]["speaker"] == label and (start_s - diar_out[-1]["end"]) <= 0.6:
            diar_out[-1]["end"] = round(max(diar_out[-1]["end"], end_s), 3)
        else:
            diar_out.append({
                "start": round(start_s, 3),
                "end": round(end_s, 3),
                "speaker": label,
            })

    distinct_speakers = len({seg["speaker"] for seg in diar_out})
    return diar_out, distinct_speakers


def _run_windowed_diarization(
    wav_path: Path,
    segmentation_model: Path,
    embedding_model: Path,
    num_clusters: int,
    threshold: float,
    max_speakers: int,
    num_threads: int,
) -> tuple[list[dict], int]:
    """Diariza audios largos por ventanas de 20 min (~77 MB RAM) y unifica hablantes."""
    window_entries: list[dict] = []
    raw_segments: list[tuple[int, int, float, float]] = []

    with wave.open(str(wav_path), "rb") as wf:
        channels = wf.getnchannels()
        sample_width = wf.getsampwidth()
        sample_rate = wf.getframerate()
        nframes = wf.getnframes()

        if sample_width != 2:
            raise ValueError(f"Se esperaba PCM 16-bit (sampwidth=2), recibido {sample_width}")

        win_frames = int(WINDOW_SIZE_S * sample_rate)
        offset_frames = 0
        win_idx = 0

        while offset_frames < nframes:
            take = min(win_frames, nframes - offset_frames)
            t_offset = offset_frames / float(sample_rate)
            samples = _read_wav_frames_float32(wf, take, channels, sample_rate)
            if len(samples) < int(sample_rate * 0.5):
                del samples
                break

            local_segs, _ = _diarize_array(
                samples=samples,
                sample_rate=sample_rate,
                segmentation_model=segmentation_model,
                embedding_model=embedding_model,
                num_clusters=num_clusters,
                threshold=threshold,
                max_speakers=max_speakers,
                num_threads=num_threads,
            )

            if local_segs:
                centroids = _extract_local_centroids(
                    samples=samples,
                    sample_rate=sample_rate,
                    local_segs=local_segs,
                    embedding_model=embedding_model,
                    num_threads=num_threads,
                )
                spk_stats: dict[int, dict] = {}
                for st, en, spk in local_segs:
                    raw_segments.append((win_idx, spk, t_offset + st, t_offset + en))
                    info = spk_stats.setdefault(spk, {"speech_s": 0.0, "first_t": t_offset + st})
                    info["speech_s"] += max(0.0, en - st)
                    info["first_t"] = min(info["first_t"], t_offset + st)

                for spk, info in spk_stats.items():
                    window_entries.append({
                        "win_idx": win_idx,
                        "local_spk": spk,
                        "vec": centroids.get(spk),
                        "speech_s": info["speech_s"],
                        "first_t": info["first_t"],
                    })

            del samples
            gc.collect()
            offset_frames += take
            win_idx += 1

    return _cluster_window_speakers(
        window_entries=window_entries,
        raw_segments=raw_segments,
        num_clusters=num_clusters,
        max_speakers=max_speakers,
    )


def run_diarization(
    wav_path: Path,
    segmentation_model: Path,
    embedding_model: Path,
    num_clusters: int = -1,
    threshold: float = 0.90,
    max_speakers: int = 6,
    num_threads: int = 1,
) -> tuple[list[dict], int]:
    if not segmentation_model.exists():
        raise FileNotFoundError(f"Modelo de segmentación no encontrado: {segmentation_model}")
    if not embedding_model.exists():
        raise FileNotFoundError(f"Modelo de embeddings no encontrado: {embedding_model}")

    _set_high_oom_score()

    with wave.open(str(wav_path), "rb") as wf:
        dur_s = wf.getnframes() / float(max(1, wf.getframerate()))

    if dur_s > WINDOW_THRESHOLD_S:
        return _run_windowed_diarization(
            wav_path=wav_path,
            segmentation_model=segmentation_model,
            embedding_model=embedding_model,
            num_clusters=num_clusters,
            threshold=threshold,
            max_speakers=max_speakers,
            num_threads=num_threads,
        )

    samples, sample_rate = _read_wav_float32(wav_path)
    try:
        local_segs, num_spk = _diarize_array(
            samples=samples,
            sample_rate=sample_rate,
            segmentation_model=segmentation_model,
            embedding_model=embedding_model,
            num_clusters=num_clusters,
            threshold=threshold,
            max_speakers=max_speakers,
            num_threads=num_threads,
        )
        diar_out = [
            {
                "start": round(st, 3),
                "end": round(en, 3),
                "speaker": f"SPEAKER_{spk:02d}",
            }
            for st, en, spk in local_segs
        ]
        return diar_out, num_spk
    finally:
        del samples
        gc.collect()


def main() -> None:
    parser = argparse.ArgumentParser(description="Subproceso aislado de diarización sherpa-onnx")
    parser.add_argument("--wav", required=True)
    parser.add_argument("--seg-model", required=True)
    parser.add_argument("--emb-model", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--num-clusters", type=int, default=-1)
    parser.add_argument("--threshold", type=float, default=0.90)
    parser.add_argument("--max-speakers", type=int, default=6)
    parser.add_argument("--num-threads", type=int, default=1)
    args = parser.parse_args()

    segments, num_speakers = run_diarization(
        wav_path=Path(args.wav),
        segmentation_model=Path(args.seg_model),
        embedding_model=Path(args.emb_model),
        num_clusters=args.num_clusters,
        threshold=args.threshold,
        max_speakers=args.max_speakers,
        num_threads=args.num_threads,
    )
    Path(args.out).write_text(
        json.dumps({"num_speakers": num_speakers, "segments": segments}, ensure_ascii=False),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
