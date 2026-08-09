#!/usr/bin/env python3
"""Resumable host-TensorRT CLIP embedding CLI. No command writes S3 except publish."""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import shutil
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import tensorrt as trt
from cuda import cudart
from PIL import Image
from transformers import CLIPImageProcessor

BUCKET = "catapp-441931764302-us-east-1-an"
MODEL_ID = "openai/clip-vit-base-patch32"
MODEL_REVISION = "3d74acf9a28c67741b2f4f2ea7635f0aaf6f0268"
DIMENSION = 512


def require_cuda(result: tuple[Any, ...], operation: str) -> tuple[Any, ...]:
    if result[0] != cudart.cudaError_t.cudaSuccess:
        raise RuntimeError(f"{operation}: {result[0]}")
    return result[1:]


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


@dataclass(frozen=True)
class Workspace:
    root: Path

    @property
    def plan_path(self) -> Path: return self.root / "plan.json"
    @property
    def cache(self) -> Path: return self.root / "cache"
    @property
    def shards(self) -> Path: return self.root / "shards"
    @property
    def database(self) -> Path: return self.root / "progress.sqlite3"
    @property
    def output(self) -> Path: return self.root / "output"

    def prepare(self) -> None:
        for path in (self.root, self.cache, self.shards, self.output): path.mkdir(parents=True, exist_ok=True)


def load_plan(workspace: Workspace) -> list[dict[str, Any]]:
    plan = json.loads(workspace.plan_path.read_text())
    records = plan["records"]
    ids = [record["id"] for record in records]
    if ids != sorted(ids) or len(ids) != len(set(ids)):
        raise ValueError("plan is not unique lexical ID order")
    return records


def cmd_plan(args: argparse.Namespace) -> None:
    workspace = Workspace(Path(args.workdir))
    workspace.prepare()
    source = Path(args.index) if args.index else workspace.root / "index.json"
    if not args.index:
        subprocess.run(["aws", "s3", "cp", f"s3://{args.bucket}/index.json", str(source), "--no-progress"], check=True)
    rows = json.loads(source.read_text())
    if isinstance(rows, dict) and "records" in rows:
        rows = rows["records"]
    records = sorted(
        ({"id": row["id"], "key": row.get("thumb", row.get("key"))} for row in rows),
        key=lambda row: row["id"],
    )
    if len({record["id"] for record in records}) != len(records): raise ValueError("duplicate photo IDs")
    if any(not record["key"].endswith("/320.webp") for record in records): raise ValueError("non-320w thumb key")
    if args.limit is not None: records = records[:args.limit]
    write_json(workspace.plan_path, {"ordering": "lexical ID", "source_index_sha256": sha256(source), "records": records})
    print(f"planned {len(records)} IDs -> {workspace.plan_path}")


def download_one(workspace: Workspace, bucket: str, record: dict[str, Any]) -> tuple[str, str | None]:
    destination = workspace.cache / record["id"][:2] / f"{record['id']}.webp"
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() and destination.stat().st_size > 0: return record["id"], None
    partial = destination.with_suffix(".webp.part")
    for attempt in range(4):
        try:
            partial.unlink(missing_ok=True)
            subprocess.run(["aws", "s3", "cp", f"s3://{bucket}/{record['key']}", str(partial), "--no-progress"], check=True, capture_output=True, text=True)
            if partial.stat().st_size == 0: raise RuntimeError("empty download")
            with Image.open(partial) as image: image.verify()
            partial.replace(destination)
            return record["id"], None
        except Exception as error:  # noqa: BLE001 - preserve every download failure for retry/reporting
            partial.unlink(missing_ok=True)
            if attempt == 3: return record["id"], str(error)
            time.sleep(2**attempt)
    raise AssertionError("unreachable")


def cmd_download(args: argparse.Namespace) -> None:
    workspace = Workspace(Path(args.workdir)); workspace.prepare(); records = load_plan(workspace)
    if len(records) > 10_000:
        # One AWS CLI transfer-manager invocation avoids spawning 110k Python/AWS processes.
        subprocess.run(
            ["aws", "s3", "cp", f"s3://{args.bucket}/", str(workspace.cache), "--recursive",
             "--exclude", "*", "--include", "photos/*/320.webp", "--no-progress"],
            check=True,
        )
        missing = [record["id"] for record in records if not (workspace.cache / record["key"]).is_file()]
        write_json(workspace.root / "download-failures.json", [{"id": photo_id, "error": "missing after bulk transfer"} for photo_id in missing])
        if missing: raise SystemExit(f"{len(missing)} bulk-download failures")
        print(f"bulk downloaded/checked {len(records)}/{len(records)}")
        return
    failures = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        for count, (photo_id, error) in enumerate(pool.map(lambda record: download_one(workspace, args.bucket, record), records), 1):
            if error: failures.append({"id": photo_id, "error": error})
            if count % 100 == 0 or count == len(records): print(f"downloaded/checked {count}/{len(records)}")
    write_json(workspace.root / "download-failures.json", failures)
    if failures: raise SystemExit(f"{len(failures)} download failures")


class Engine:
    def __init__(self, engine_path: Path) -> None:
        self.runtime = trt.Runtime(trt.Logger(trt.Logger.WARNING))
        self.engine = self.runtime.deserialize_cuda_engine(engine_path.read_bytes())
        if self.engine is None: raise RuntimeError("failed to load TensorRT engine")
        self.context = self.engine.create_execution_context()
        (self.stream,) = require_cuda(cudart.cudaStreamCreate(), "cudaStreamCreate")

    def embed(self, pixels: np.ndarray) -> np.ndarray:
        pixels = np.ascontiguousarray(pixels, dtype=np.float32)
        self.context.set_input_shape("pixel_values", pixels.shape)
        output_shape = tuple(self.context.get_tensor_shape("image_embeds"))
        (input_ptr,) = require_cuda(cudart.cudaMalloc(pixels.nbytes), "cudaMalloc input")
        output_bytes = int(np.prod(output_shape)) * 4
        (output_ptr,) = require_cuda(cudart.cudaMalloc(output_bytes), "cudaMalloc output")
        try:
            require_cuda(cudart.cudaMemcpyAsync(input_ptr, pixels.ctypes.data, pixels.nbytes, cudart.cudaMemcpyKind.cudaMemcpyHostToDevice, self.stream), "H2D")
            self.context.set_tensor_address("pixel_values", input_ptr)
            self.context.set_tensor_address("image_embeds", output_ptr)
            if not self.context.execute_async_v3(self.stream): raise RuntimeError("TensorRT execution failed")
            output = np.empty(output_shape, dtype=np.float32)
            require_cuda(cudart.cudaMemcpyAsync(output.ctypes.data, output_ptr, output_bytes, cudart.cudaMemcpyKind.cudaMemcpyDeviceToHost, self.stream), "D2H")
            require_cuda(cudart.cudaStreamSynchronize(self.stream), "cudaStreamSynchronize")
            return output
        finally:
            cudart.cudaFree(input_ptr); cudart.cudaFree(output_ptr)


def connection(workspace: Workspace) -> sqlite3.Connection:
    db = sqlite3.connect(workspace.database)
    db.execute("CREATE TABLE IF NOT EXISTS completed (row_index INTEGER PRIMARY KEY, shard TEXT NOT NULL, sha256 TEXT NOT NULL)")
    return db


def cmd_run(args: argparse.Namespace) -> None:
    workspace = Workspace(Path(args.workdir)); workspace.prepare(); records = load_plan(workspace)
    processor = CLIPImageProcessor.from_pretrained(args.processor, local_files_only=True)
    engine = Engine(Path(args.engine)); db = connection(workspace)
    done = {row[0] for row in db.execute("SELECT row_index FROM completed")}
    for start in range(0, len(records), args.batch):
        indexes = [index for index in range(start, min(start + args.batch, len(records))) if index not in done]
        if not indexes: continue
        images = []
        for index in indexes:
            path = workspace.cache / records[index]["key"]
            if not path.exists():
                path = workspace.cache / records[index]["id"][:2] / f"{records[index]['id']}.webp"
            with Image.open(path) as image: images.append(image.convert("RGB"))
        pixels = processor(images=images, return_tensors="np")["pixel_values"].astype(np.float32)
        vectors = engine.embed(pixels)
        vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
        if not np.isfinite(vectors).all(): raise RuntimeError("non-finite vector")
        for index, vector in zip(indexes, vectors, strict=True):
            shard = workspace.shards / f"{index:09d}.bin"; partial = shard.with_suffix(".bin.part")
            vector.astype("<f4").tofile(partial); partial.replace(shard)
            db.execute("INSERT INTO completed VALUES (?, ?, ?)", (index, shard.name, sha256(shard)))
        db.commit(); print(f"embedded {min(start + args.batch, len(records))}/{len(records)}")


def cmd_verify(args: argparse.Namespace) -> None:
    workspace = Workspace(Path(args.workdir)); records = load_plan(workspace); db = connection(workspace)
    completed = dict(db.execute("SELECT row_index, shard FROM completed"))
    missing = [index for index in range(len(records)) if index not in completed]
    bad = [index for index, shard in completed.items() if (workspace.shards / shard).stat().st_size != DIMENSION * 4]
    if missing or bad: raise SystemExit(f"missing={len(missing)} bad_shards={len(bad)}")
    ids = [record["id"] for record in records]
    vectors = workspace.output / "vectors.bin"; partial = vectors.with_suffix(".bin.part")
    with partial.open("wb") as destination:
        for index in range(len(records)): shutil.copyfileobj((workspace.shards / completed[index]).open("rb"), destination)
    partial.replace(vectors); write_json(workspace.output / "photo_ids.json", ids)
    values = np.memmap(vectors, dtype="<f4", mode="r").reshape(len(ids), DIMENSION)
    norms = np.linalg.norm(values, axis=1)
    report = {"count": len(ids), "bytes": vectors.stat().st_size, "expected_bytes": len(ids) * DIMENSION * 4, "finite": bool(np.isfinite(values).all()), "norm_min": float(norms.min()), "norm_max": float(norms.max()), "vectors_sha256": sha256(vectors), "photo_ids_sha256": sha256(workspace.output / "photo_ids.json")}
    write_json(workspace.output / "embedding-manifest.json", report)
    if report["bytes"] != report["expected_bytes"] or not report["finite"]: raise SystemExit("verification failed")
    print(json.dumps(report, indent=2))


def cmd_publish(_: argparse.Namespace) -> None:
    raise SystemExit("publish is intentionally disabled until the Phase 4 promotion gate")


def main() -> None:
    parser = argparse.ArgumentParser(prog="catembed")
    parser.add_argument("--workdir", type=Path, default=Path("work")); parser.add_argument("--bucket", default=BUCKET)
    commands = parser.add_subparsers(required=True)
    plan = commands.add_parser("plan"); plan.add_argument("--index", type=Path); plan.add_argument("--limit", type=int); plan.set_defaults(func=cmd_plan)
    download = commands.add_parser("download"); download.add_argument("--jobs", type=int, default=8); download.set_defaults(func=cmd_download)
    run = commands.add_parser("run"); run.add_argument("--engine", type=Path, required=True); run.add_argument("--processor", type=Path, required=True); run.add_argument("--batch", type=int, default=8); run.set_defaults(func=cmd_run)
    verify = commands.add_parser("verify"); verify.set_defaults(func=cmd_verify)
    publish = commands.add_parser("publish"); publish.set_defaults(func=cmd_publish)
    args = parser.parse_args(); args.func(args)


if __name__ == "__main__": main()
