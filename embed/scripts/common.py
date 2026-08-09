from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

MODEL_ID = "openai/clip-vit-base-patch32"
MODEL_REVISION = "3d74acf9a28c67741b2f4f2ea7635f0aaf6f0268"
XENOVA_MODEL_ID = "Xenova/clip-vit-base-patch32"
XENOVA_REVISION = "d15189d7028b43f1d3e65039190477f6af591c2a"
PROMPTS = ["cat", "black cat", "orange cat", "cat sleeping", "dog"]
DIMENSION = 512

ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = ROOT / "artifacts"
MODEL_DIR = ARTIFACTS / "model"
TEST_IMAGES_DIR = ARTIFACTS / "test-images"
RESULTS_DIR = ARTIFACTS / "results"
LOGS_DIR = ARTIFACTS / "logs"
ONNX_PATH = ARTIFACTS / "clip_vision.onnx"
ENGINE_PATH = ARTIFACTS / "clip_vision_fp16.engine"
TIMING_CACHE_PATH = ARTIFACTS / "clip_vision.timing.cache"


def ensure_artifact_dirs() -> None:
    for path in (ARTIFACTS, MODEL_DIR, TEST_IMAGES_DIR, RESULTS_DIR, LOGS_DIR):
        path.mkdir(parents=True, exist_ok=True)


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def file_manifest(root: Path) -> list[dict[str, Any]]:
    return [
        {
            "path": str(path.relative_to(root)),
            "bytes": path.stat().st_size,
            "sha256": sha256_file(path),
        }
        for path in sorted(root.rglob("*"))
        if path.is_file()
    ]
