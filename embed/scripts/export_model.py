from __future__ import annotations

import json
import platform

import numpy as np
import torch
from common import (
    ARTIFACTS,
    MODEL_DIR,
    MODEL_ID,
    MODEL_REVISION,
    ONNX_PATH,
    RESULTS_DIR,
    TEST_IMAGES_DIR,
    ensure_artifact_dirs,
    file_manifest,
    sha256_file,
    write_json,
)
from huggingface_hub import snapshot_download
from PIL import Image
from torch import nn
from transformers import CLIPImageProcessor, CLIPVisionModelWithProjection


class VisionProjection(nn.Module):
    def __init__(self, model: CLIPVisionModelWithProjection) -> None:
        super().__init__()
        self.model = model

    def forward(self, pixel_values: torch.Tensor) -> torch.Tensor:
        return self.model(pixel_values=pixel_values).image_embeds


def main() -> None:
    ensure_artifact_dirs()
    test_set = json.loads((ARTIFACTS / "test-set.json").read_text())
    if not test_set:
        raise RuntimeError("test set is empty")

    snapshot_download(
        repo_id=MODEL_ID,
        revision=MODEL_REVISION,
        local_dir=MODEL_DIR,
        allow_patterns=[
            "config.json",
            "preprocessor_config.json",
            "pytorch_model.bin",
            "merges.txt",
            "vocab.json",
            "tokenizer.json",
            "tokenizer_config.json",
            "special_tokens_map.json",
        ],
    )

    processor = CLIPImageProcessor.from_pretrained(MODEL_DIR, local_files_only=True)
    model = CLIPVisionModelWithProjection.from_pretrained(MODEL_DIR, local_files_only=True)
    model.eval()

    images = []
    for record in test_set:
        with Image.open(TEST_IMAGES_DIR / f"{record['id']}.webp") as image:
            images.append(image.convert("RGB"))
    pixel_values = processor(images=images, return_tensors="pt").pixel_values.float()
    if tuple(pixel_values.shape[1:]) != (3, 224, 224):
        raise RuntimeError(f"unexpected preprocessing shape: {tuple(pixel_values.shape)}")

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    model.to(device=device, dtype=torch.float32)
    with torch.inference_mode():
        raw = model(pixel_values=pixel_values.to(device)).image_embeds.float().cpu()
        normalized = torch.nn.functional.normalize(raw, p=2, dim=1).float()

    np.save(ARTIFACTS / "test_pixel_values.npy", pixel_values.numpy().astype("<f4"))
    np.save(ARTIFACTS / "pytorch_raw.npy", raw.numpy().astype("<f4"))
    np.save(ARTIFACTS / "pytorch_normalized.npy", normalized.numpy().astype("<f4"))

    model.to(device="cpu", dtype=torch.float32)
    wrapper = VisionProjection(model).eval()
    with torch.inference_mode():
        torch.onnx.export(
            wrapper,
            (pixel_values[:1],),
            ONNX_PATH,
            input_names=["pixel_values"],
            output_names=["image_embeds"],
            dynamic_axes={
                "pixel_values": {0: "batch"},
                "image_embeds": {0: "batch"},
            },
            opset_version=17,
            do_constant_folding=True,
            dynamo=False,
        )

    preprocessing = processor.to_dict()
    preprocessing["observed_output_dtype"] = "float32"
    preprocessing["observed_output_shape"] = ["batch", 3, 224, 224]
    preprocessing["decode_mode"] = "RGB"
    write_json(ARTIFACTS / "preprocessing.json", preprocessing)

    before = torch.linalg.vector_norm(raw, dim=1).numpy()
    after = torch.linalg.vector_norm(normalized, dim=1).numpy()
    write_json(
        RESULTS_DIR / "pytorch-reference.json",
        {
            "model_id": MODEL_ID,
            "model_revision": MODEL_REVISION,
            "device": str(device),
            "python": platform.python_version(),
            "torch": torch.__version__,
            "torch_cuda": torch.version.cuda,
            "cuda_available": torch.cuda.is_available(),
            "image_count": len(images),
            "output_shape": list(raw.shape),
            "raw_norm": {
                "minimum": float(before.min()),
                "mean": float(before.mean()),
                "maximum": float(before.max()),
            },
            "normalized_norm": {
                "minimum": float(after.min()),
                "mean": float(after.mean()),
                "maximum": float(after.max()),
            },
            "onnx": {
                "path": str(ONNX_PATH.relative_to(ARTIFACTS.parent)),
                "bytes": ONNX_PATH.stat().st_size,
                "sha256": sha256_file(ONNX_PATH),
            },
            "model_files": file_manifest(MODEL_DIR),
        },
    )
    print(f"exported {ONNX_PATH} ({ONNX_PATH.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
