"""
Script de prueba manual para validar Fase 2 (Groq + sherpa-onnx + FLAC/WAV)
sobre un audio real del VPS sin afectar al servicio en producción.

Uso:
  GROQ_API_KEYS="gsk_1,gsk_2" \
  /opt/resumen-reuniones-ia/venv/bin/python scripts/test_transcriber.py \
    --audio /opt/resumen-reuniones-ia/audio/20/final.mp3
"""

import argparse
from pathlib import Path
import resource
import sys
import time

# Permitir importar app.transcriber ejecutando desde la raíz del proyecto
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.transcriber import StaticTokenPool, transcribe_audio_file


def main() -> None:
    parser = argparse.ArgumentParser(description="Test manual de transcripción V2 (Groq + sherpa-onnx)")
    parser.add_argument("--audio", required=True, help="Ruta al archivo de audio (mp3, webm, mp4, wav)")
    parser.add_argument("--out", default="/tmp/test_murmullo_out", help="Carpeta de salida para result.json y result.md")
    parser.add_argument("--keys", default="", help="API keys de Groq separadas por coma (o usar env GROQ_API_KEYS)")
    parser.add_argument(
        "--seg-model",
        default="/opt/resumen-reuniones-ia/models/sherpa-onnx-pyannote-segmentation-3-0/model.int8.onnx",
        help="Ruta al modelo ONNX de segmentación pyannote",
    )
    parser.add_argument(
        "--emb-model",
        default="/opt/resumen-reuniones-ia/models/nemo_en_titanet_small.onnx",
        help="Ruta al modelo ONNX de embeddings de voz",
    )
    parser.add_argument("--speakers", type=int, default=-1, help="Número fijo de hablantes (-1 = automático)")
    parser.add_argument("--threshold", type=float, default=0.90, help="Umbral de clustering FastClustering (default 0.90)")
    parser.add_argument("--max-speakers", type=int, default=6, help="Máximo de hablantes permitidos en modo automático")
    args = parser.parse_args()

    import os
    raw_keys = args.keys or os.getenv("GROQ_API_KEYS") or os.getenv("GROQ_API_KEY") or ""
    keys = [k.strip() for k in raw_keys.split(",") if k.strip()]
    if not keys:
        raise SystemExit("❌ Debes pasar --keys 'gsk_...' o definir GROQ_API_KEYS en el entorno.")

    seg_path = Path(args.seg_model)
    if not seg_path.exists():
        alt = seg_path.with_name("model.onnx")
        if alt.exists():
            seg_path = alt

    pool = StaticTokenPool(keys)
    t0 = time.perf_counter()

    summary = transcribe_audio_file(
        input_audio_path=Path(args.audio),
        output_dir=Path(args.out),
        segmentation_model=seg_path,
        embedding_model=Path(args.emb_model),
        acquire_token=pool.acquire,
        report_token_error=pool.report_error,
        session_meta={"session_id": "test_fase2", "source": "CLI_TEST", "titulo": Path(args.audio).stem},
        num_clusters=args.speakers,
        diarize_threshold=args.threshold,
        max_speakers=args.max_speakers,
    )

    elapsed = time.perf_counter() - t0
    peak_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0

    print("\n=== RESULTADO TEST FASE 2 ===")
    print(f"Tiempo total      : {elapsed:.2f}s")
    print(f"Pico RAM (RSS)    : {peak_mb:.1f} MB")
    print(f"Duración audio    : {summary['duration_s']:.1f}s")
    print(f"Fragmentos FLAC   : {summary['chunks_count']}")
    print(f"Hablantes         : {summary['speakers']}")
    print(f"Segmentos         : {summary['segments_count']}")
    print(f"JSON generado     : {summary['json_path']}")
    print(f"MD generado       : {summary['md_path']}")


if __name__ == "__main__":
    main()
