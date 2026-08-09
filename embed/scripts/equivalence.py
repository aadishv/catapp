from __future__ import annotations

import numpy as np
import tensorrt as trt
from common import ARTIFACTS, ENGINE_PATH, RESULTS_DIR, sha256_file, write_json
from trt_runner import TensorRTRunner


def norm_stats(array: np.ndarray) -> dict[str, float]:
    norms = np.linalg.norm(array, axis=1)
    return {
        "minimum": float(norms.min()),
        "mean": float(norms.mean()),
        "maximum": float(norms.max()),
    }


def ranking_stats(reference: np.ndarray, candidate: np.ndarray) -> dict[str, float | int]:
    reference_scores = reference @ reference.T
    candidate_scores = candidate @ candidate.T
    np.fill_diagonal(reference_scores, -np.inf)
    np.fill_diagonal(candidate_scores, -np.inf)
    ref_rank = np.argsort(-reference_scores, axis=1)
    cand_rank = np.argsort(-candidate_scores, axis=1)
    top1 = int(np.sum(ref_rank[:, 0] == cand_rank[:, 0]))
    top5_overlap = np.mean(
        [len(set(ref_rank[i, :5]) & set(cand_rank[i, :5])) / 5 for i in range(len(reference))]
    )
    max_shift = 0
    for i in range(len(reference)):
        inverse = np.empty(len(reference), dtype=np.int64)
        inverse[cand_rank[i]] = np.arange(len(reference))
        max_shift = max(max_shift, int(np.max(np.abs(np.arange(len(reference)) - inverse[ref_rank[i]]))))
    return {
        "queries": len(reference),
        "top1_agreement_count": top1,
        "top1_agreement_fraction": top1 / len(reference),
        "mean_top5_overlap_fraction": float(top5_overlap),
        "maximum_rank_shift": max_shift,
    }


def main() -> None:
    inputs = np.load(ARTIFACTS / "test_pixel_values.npy")
    pytorch_raw = np.load(ARTIFACTS / "pytorch_raw.npy")
    pytorch_normalized = np.load(ARTIFACTS / "pytorch_normalized.npy")
    runner = TensorRTRunner(ENGINE_PATH)

    outputs = []
    for start in range(0, len(inputs), 16):
        outputs.append(runner.infer(inputs[start : start + 16]).float().cpu().numpy())
    trt_raw = np.concatenate(outputs).astype(np.float32)
    trt_normalized = trt_raw / np.linalg.norm(trt_raw, axis=1, keepdims=True).astype(np.float32)
    np.save(ARTIFACTS / "tensorrt_raw.npy", trt_raw.astype("<f4"))
    np.save(ARTIFACTS / "tensorrt_normalized.npy", trt_normalized.astype("<f4"))

    finite = bool(np.isfinite(trt_raw).all() and np.isfinite(trt_normalized).all())
    cosine = np.sum(pytorch_normalized * trt_normalized, axis=1)
    absolute = np.abs(pytorch_normalized - trt_normalized)
    post_norms = np.linalg.norm(trt_normalized, axis=1)
    report = {
        "tensorrt_version": trt.__version__,
        "engine": {
            "bytes": ENGINE_PATH.stat().st_size,
            "sha256": sha256_file(ENGINE_PATH),
        },
        "shape": list(trt_raw.shape),
        "all_finite": finite,
        "pytorch_raw_norm": norm_stats(pytorch_raw),
        "tensorrt_raw_norm": norm_stats(trt_raw),
        "pytorch_normalized_norm": norm_stats(pytorch_normalized),
        "tensorrt_normalized_norm": norm_stats(trt_normalized),
        "post_normalization_max_deviation_from_one": float(np.max(np.abs(post_norms - 1.0))),
        "cosine_similarity": {
            "minimum": float(cosine.min()),
            "mean": float(cosine.mean()),
            "maximum": float(cosine.max()),
        },
        "normalized_absolute_element_error": {
            "maximum": float(absolute.max()),
            "mean": float(absolute.mean()),
        },
        "ranking": ranking_stats(pytorch_normalized, trt_normalized),
    }
    report["acceptance"] = {
        "finite": finite,
        "shape_512": trt_raw.shape == (len(inputs), 512),
        "minimum_cosine_at_least_0_999": float(cosine.min()) >= 0.999,
        "mean_cosine_at_least_0_9995": float(cosine.mean()) >= 0.9995,
        "normalized_norm_within_1e_5": float(np.max(np.abs(post_norms - 1.0))) <= 1e-5,
    }
    report["passed"] = all(report["acceptance"].values())
    write_json(RESULTS_DIR / "equivalence.json", report)
    print(report)
    if not report["passed"]:
        raise SystemExit("equivalence acceptance criteria failed")


if __name__ == "__main__":
    main()
