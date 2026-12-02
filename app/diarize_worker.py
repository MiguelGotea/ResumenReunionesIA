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
import wave

import numpy as np
import sherpa_onnx


def _set_high_oom_score() -> None:
    """
    Aumenta `oom_score_adj` de este subproceso para que, si la RAM del VPS llega
    al límite, el kernel termine solo el worker y nunca el servicio principal.
    """
    try:
        Path("/proc/self/oom_score_adj").write_text("500", encoding="utf-8")
    except OSError:
        pass


def _read_wav_float32(wav_path: Path) -> tuple[np.ndarray, int]:
    """Lee un WAV PCM 16-bit en bloques pequeños hacia un único arreglo float32."""
    with wave.open(str(wav_path), "rb") as wf:
        channels = wf.getnchannels()
        sample_width = wf.getsampwidth()
        sample_rate = wf.getframerate()
        nframes = wf.getnframes()

        if sample_width != 2:
            raise ValueError(f"Se esperaba PCM 16-bit (sampwidth=2), recibido {sample_width}")

        samples = np.empty(nframes, dtype=np.float32)
        chunk_frames = max(16000, min(nframes, sample_rate * 10))
        scale = np.float32(1.0 / 32768.0)
        offset = 0

        while offset < nframes:
            raw = wf.readframes(chunk_frames)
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

    if offset < nframes:
        samples = samples[:offset]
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
    samples, sample_rate = _read_wav_float32(wav_path)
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

        sorted_segs = result.sort_by_start_time()
        diar_out = [
            {
                "start": round(float(seg.start), 3),
                "end": round(float(seg.end), 3),
                "speaker": f"SPEAKER_{int(seg.speaker):02d}",
            }
            for seg in sorted_segs
        ]
        return diar_out, int(result.num_speakers)
    finally:
        del samples
        if diarizer is not None:
            del diarizer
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
