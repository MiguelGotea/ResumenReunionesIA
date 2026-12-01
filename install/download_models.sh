#!/bin/bash
# =============================================================================
# download_models.sh — Descarga los modelos ONNX para diarización local
# con sherpa-onnx (sin PyTorch y sin token de Hugging Face).
#
# Modelos descargados en /opt/resumen-reuniones-ia/models/:
#   1. sherpa-onnx-pyannote-segmentation-3-0/  (pyannote 3.0 en ONNX, int8)
#   2. nemo_en_titanet_small.onnx              (embeddings de voz NeMo TitaNet)
#
# Uso: bash install/download_models.sh
# =============================================================================
set -euo pipefail

BASE_DIR="$(cd "$(dirname "$0")/.." && pwd)"
MODELS_DIR="${MODELS_DIR:-$BASE_DIR/models}"

SEG_URL="https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-segmentation-models/sherpa-onnx-pyannote-segmentation-3-0.tar.bz2"
EMB_URL="https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/nemo_en_titanet_small.onnx"

SEG_DIR="$MODELS_DIR/sherpa-onnx-pyannote-segmentation-3-0"
EMB_PATH="$MODELS_DIR/nemo_en_titanet_small.onnx"

mkdir -p "$MODELS_DIR"

echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "  Descargando modelos ONNX para sherpa-onnx"
echo "  Destino: $MODELS_DIR"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

if [ ! -f "$SEG_DIR/model.int8.onnx" ] && [ ! -f "$SEG_DIR/model.onnx" ]; then
    echo "[1/2] Descargando pyannote segmentation 3.0 (ONNX)..."
    TMP_TAR="$MODELS_DIR/pyannote-seg.tar.bz2"
    curl -L --fail --progress-bar "$SEG_URL" -o "$TMP_TAR"
    tar -xjf "$TMP_TAR" -C "$MODELS_DIR"
    rm -f "$TMP_TAR"
    echo "      ✓ Extraído en $SEG_DIR"
else
    echo "[1/2] ✓ Modelo de segmentación ya existe en $SEG_DIR"
fi

if [ ! -f "$EMB_PATH" ]; then
    echo "[2/2] Descargando extractor de embeddings (nemo_en_titanet_small.onnx)..."
    curl -L --fail --progress-bar "$EMB_URL" -o "$EMB_PATH"
    echo "      ✓ Guardado en $EMB_PATH"
else
    echo "[2/2] ✓ Modelo de embeddings ya existe en $EMB_PATH"
fi

echo ""
echo "Archivos en $MODELS_DIR:"
ls -lh "$MODELS_DIR" "$SEG_DIR"
