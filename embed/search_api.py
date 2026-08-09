"""GPU CLIP text embedding and CPU vector search API for the Jetson Orin."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import subprocess
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

# Keep CPU search from competing with the GPU model or spawning hidden parallel workers.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")

import numpy as np
import torch
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from huggingface_hub import snapshot_download
from transformers import AutoTokenizer, CLIPTextModelWithProjection

BUCKET = "catapp-441931764302-us-east-1-an"
MODEL_ID = "openai/clip-vit-base-patch32"
MODEL_REVISION = "3d74acf9a28c67741b2f4f2ea7635f0aaf6f0268"
DIMENSION = 512

ROOT = Path(__file__).resolve().parent
RUNTIME = ROOT / "runtime" / "search-api"
LOG_PATH = RUNTIME / "search-api.log"


def configure_logging() -> logging.Logger:
    RUNTIME.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("catapp.search")
    logger.setLevel(logging.INFO)
    handler = logging.FileHandler(LOG_PATH, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    logger.handlers.clear()
    logger.addHandler(handler)
    return logger


LOG = configure_logging()


def download_s3(key: str, destination: Path) -> None:
    if destination.is_file() and destination.stat().st_size > 0:
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_suffix(destination.suffix + ".part")
    partial.unlink(missing_ok=True)
    subprocess.run(
        ["aws", "s3", "cp", f"s3://{BUCKET}/{key}", str(partial), "--no-progress"],
        check=True,
    )
    partial.replace(destination)


class SearchEngine:
    def __init__(self) -> None:
        self.vectors: np.memmap[Any, np.dtype[np.float32]]
        self.photo_ids: list[str]
        self.tokenizer: Any
        self.model: CLIPTextModelWithProjection

    def load(self) -> None:
        if not torch.cuda.is_available():
            raise RuntimeError("CUDA is unavailable; refusing to start a CPU-only search API")
        torch.set_num_threads(1)
        torch.set_num_interop_threads(1)

        vectors_path = RUNTIME / "vectors.bin"
        ids_path = RUNTIME / "photo_ids.json"
        download_s3("search-index/vectors.bin", vectors_path)
        download_s3("search-index/photo_ids.json", ids_path)
        self.photo_ids = json.loads(ids_path.read_text())
        expected_bytes = len(self.photo_ids) * DIMENSION * np.dtype("<f4").itemsize
        if vectors_path.stat().st_size != expected_bytes:
            raise RuntimeError(
                f"vector index size mismatch: got {vectors_path.stat().st_size}, expected {expected_bytes}"
            )
        self.vectors = np.memmap(
            vectors_path,
            dtype="<f4",
            mode="r",
            shape=(len(self.photo_ids), DIMENSION),
        )

        model_dir = RUNTIME / "model"
        snapshot_download(
            repo_id=MODEL_ID,
            revision=MODEL_REVISION,
            local_dir=model_dir,
            allow_patterns=[
                "config.json",
                "merges.txt",
                "pytorch_model.bin",
                "special_tokens_map.json",
                "tokenizer.json",
                "tokenizer_config.json",
                "vocab.json",
            ],
        )
        self.tokenizer = AutoTokenizer.from_pretrained(model_dir, local_files_only=True)
        self.model = CLIPTextModelWithProjection.from_pretrained(model_dir, local_files_only=True)
        self.model.eval().to(device="cuda", dtype=torch.float32)
        LOG.info(
            "ready %s",
            json.dumps({"photos": len(self.photo_ids), "gpu": torch.cuda.get_device_name(0)}),
        )

    def search(self, query: str, limit: int) -> tuple[list[dict[str, float | str]], dict[str, float]]:
        started = time.perf_counter()
        inputs = self.tokenizer([query], padding=True, truncation=True, return_tensors="pt")
        inputs = {name: value.to("cuda") for name, value in inputs.items()}
        with torch.inference_mode():
            embedding = self.model(**inputs).text_embeds.float().cpu().numpy()[0]
        norm = np.linalg.norm(embedding)
        if not np.isfinite(norm) or norm == 0:
            raise RuntimeError("CLIP produced an invalid text embedding")
        embedding /= norm
        embedded = time.perf_counter()

        scores = self.vectors @ embedding
        indexes = np.argpartition(scores, -limit)[-limit:]
        indexes = indexes[np.argsort(scores[indexes])[::-1]]
        searched = time.perf_counter()
        return (
            [
                {"photo_id": self.photo_ids[int(index)], "score": float(scores[index])}
                for index in indexes
            ],
            {"embed_ms": (embedded - started) * 1000, "search_ms": (searched - embedded) * 1000},
        )


engine = SearchEngine()
request_lock = asyncio.Lock()


@asynccontextmanager
async def lifespan(_: FastAPI):
    engine.load()
    yield


app = FastAPI(title="catapp search", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Cloudflare rate limiting is the public access boundary.
    allow_methods=["GET"],
    allow_headers=["*"],
)


@app.get("/health")
async def health() -> dict[str, int | str]:
    return {"status": "ok", "photos": len(engine.photo_ids), "queue_depth": 0}


@app.get("/search")
async def search(
    request: Request,
    q: str = Query(min_length=1, max_length=512),
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, object]:
    queued = time.perf_counter()
    async with request_lock:
        try:
            results, timing = engine.search(q, limit)
        except Exception as error:
            LOG.exception("search_failed %s", json.dumps({"query": q}))
            raise HTTPException(status_code=500, detail="search failed") from error
    record = {
        "event": "search",
        "query": q,
        "limit": limit,
        "client": request.client.host if request.client else None,
        "queue_ms": (time.perf_counter() - queued) * 1000 - timing["embed_ms"] - timing["search_ms"],
        **timing,
        "results": len(results),
    }
    LOG.info("%s", json.dumps(record, separators=(",", ":")))
    return {"results": results, "timing": timing}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8787, type=int)
    args = parser.parse_args()
    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port, workers=1, access_log=False)


if __name__ == "__main__":
    main()
