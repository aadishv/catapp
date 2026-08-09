from __future__ import annotations

import subprocess
import time

import numpy as np
import torch
from common import ARTIFACTS, RESULTS_DIR, write_json
from trt_runner import TensorRTRunner


def tegrastats_snapshot() -> str:
    result = subprocess.run(
        ["timeout", "2", "tegrastats", "--interval", "1000"],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip()


def preprocessing_benchmark(inputs: np.ndarray, batch: int, iterations: int) -> float:
    import json

    from PIL import Image
    from transformers import CLIPImageProcessor

    records = json.loads((ARTIFACTS / "test-set.json").read_text())
    processor = CLIPImageProcessor.from_pretrained(ARTIFACTS / "model", local_files_only=True)
    images = []
    for record in records[:batch]:
        with Image.open(ARTIFACTS / "test-images" / f"{record['id']}.webp") as image:
            images.append(image.convert("RGB"))
    started = time.perf_counter()
    for _ in range(iterations):
        processor(images=images, return_tensors="pt")
    return batch * iterations / (time.perf_counter() - started)


def main() -> None:
    inputs = np.load(ARTIFACTS / "test_pixel_values.npy")
    runner = TensorRTRunner(ARTIFACTS / "clip_vision_fp16.engine")
    results = []
    for batch in (1, 4, 8, 16, 32):
        if batch > 16:
            results.append({"batch": batch, "skipped": "outside engine maximum profile"})
            continue
        sample = np.ascontiguousarray(inputs[np.arange(batch) % len(inputs)])
        inference = runner.benchmark(sample, iterations=300)
        preprocessing = preprocessing_benchmark(inputs, batch, iterations=25)
        results.append(
            {
                **inference,
                "preprocessing_images_per_second": preprocessing,
                "complete_local_pipeline_upper_bound_images_per_second": min(
                    inference["images_per_second"], preprocessing
                ),
            }
        )
    write_json(
        RESULTS_DIR / "benchmark.json",
        {
            "power_mode": subprocess.run(
                ["nvpmodel", "-q"], capture_output=True, text=True, check=False
            ).stdout.strip(),
            "jetson_clocks": subprocess.run(
                ["sudo", "-n", "jetson_clocks", "--show"],
                capture_output=True,
                text=True,
                check=False,
            ).stdout,
            "torch": torch.__version__,
            "cuda": torch.version.cuda,
            "gpu": torch.cuda.get_device_name(0),
            "memory_allocated_bytes_after_benchmark": torch.cuda.memory_allocated(),
            "memory_reserved_bytes_after_benchmark": torch.cuda.memory_reserved(),
            "tegrastats_after_benchmark": tegrastats_snapshot(),
            "results": results,
        },
    )


if __name__ == "__main__":
    main()
