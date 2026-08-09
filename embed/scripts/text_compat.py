from __future__ import annotations

import numpy as np
import torch
from common import ARTIFACTS, MODEL_DIR, PROMPTS, RESULTS_DIR, write_json
from transformers import CLIPModel, CLIPTokenizer


def main() -> None:
    tokenizer = CLIPTokenizer.from_pretrained(MODEL_DIR, local_files_only=True)
    model = CLIPModel.from_pretrained(MODEL_DIR, local_files_only=True).eval()
    with torch.inference_mode():
        vectors = model.get_text_features(**tokenizer(PROMPTS, padding=True, return_tensors="pt")).float()
    raw = vectors.numpy()
    normalized = raw / np.linalg.norm(raw, axis=1, keepdims=True)
    np.save(ARTIFACTS / "hf_text_raw.npy", raw.astype("<f4"))
    np.save(ARTIFACTS / "hf_text_normalized.npy", normalized.astype("<f4"))
    write_json(
        RESULTS_DIR / "hf-text.json",
        {
            "prompts": PROMPTS,
            "shape": list(raw.shape),
            "raw_norms": np.linalg.norm(raw, axis=1).tolist(),
            "normalized_norms": np.linalg.norm(normalized, axis=1).tolist(),
            "raw_dot_products": (raw @ raw.T).tolist(),
            "normalized_dot_products": (normalized @ normalized.T).tolist(),
        },
    )


if __name__ == "__main__":
    main()
