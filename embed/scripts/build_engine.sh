#!/usr/bin/env bash
set -euo pipefail

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
artifacts="$root/artifacts"
trtexec=${TRTEXEC:-/usr/src/tensorrt/bin/trtexec}

"$trtexec" \
  --onnx="$artifacts/clip_vision.onnx" \
  --saveEngine="$artifacts/clip_vision_fp16.engine" \
  --fp16 \
  --minShapes=pixel_values:1x3x224x224 \
  --optShapes=pixel_values:8x3x224x224 \
  --maxShapes=pixel_values:16x3x224x224 \
  --builderOptimizationLevel=5 \
  --timingCacheFile="$artifacts/clip_vision.timing.cache" \
  --skipInference \
  2>&1 | tee "$artifacts/logs/trtexec-build.log"
