from __future__ import annotations

import argparse
import json
import subprocess
from collections import defaultdict
from pathlib import Path

from common import TEST_IMAGES_DIR, ensure_artifact_dirs, sha256_file, write_json
from PIL import Image


def run_aws(*args: str) -> dict:
    result = subprocess.run(
        ["aws", *args, "--output", "json"],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


def spread(rows: list[dict], count: int) -> list[dict]:
    if count == 1:
        return [rows[0]]
    return [rows[round(i * (len(rows) - 1) / (count - 1))] for i in range(count)]


def select(rows: list[dict], per_category: int = 8) -> tuple[list[dict], dict[str, list[str]]]:
    rows = sorted(rows, key=lambda row: row["id"])
    categories = {
        "smallest_original_area": sorted(rows, key=lambda row: (row["w"] * row["h"], row["id"])),
        "largest_original_area": sorted(rows, key=lambda row: (-(row["w"] * row["h"]), row["id"])),
        "nearest_square": sorted(
            rows, key=lambda row: (abs(row["w"] - row["h"]) / max(row["w"], row["h"]), row["id"])
        ),
        "most_portrait": sorted(rows, key=lambda row: (-(row["h"] / row["w"]), row["id"])),
        "most_landscape": sorted(rows, key=lambda row: (-(row["w"] / row["h"]), row["id"])),
        "lexical_spread": spread(rows, per_category * 4),
    }

    chosen: dict[str, dict] = {}
    labels: dict[str, list[str]] = defaultdict(list)
    for category, candidates in categories.items():
        added = 0
        for row in candidates:
            photo_id = row["id"]
            if category not in labels[photo_id]:
                labels[photo_id].append(category)
            if photo_id in chosen:
                continue
            chosen[photo_id] = row
            added += 1
            if added == per_category:
                break

    target = per_category * len(categories)
    if len(chosen) < target:
        for row in spread(rows, target * 4):
            if row["id"] not in chosen:
                chosen[row["id"]] = row
                labels[row["id"]].append("deterministic_fill")
            if len(chosen) == target:
                break

    selected = [chosen[photo_id] for photo_id in sorted(chosen)]
    return selected, {photo_id: labels[photo_id] for photo_id in sorted(chosen)}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--index", type=Path, default=Path("/tmp/catapp-index.json"))
    parser.add_argument("--bucket", default="catapp-441931764302-us-east-1-an")
    args = parser.parse_args()

    ensure_artifact_dirs()
    rows = json.loads(args.index.read_text())
    selected, labels = select(rows)
    records = []

    for number, row in enumerate(selected, start=1):
        photo_id = row["id"]
        key = row["thumb"]
        destination = TEST_IMAGES_DIR / f"{photo_id}.webp"
        part = destination.with_suffix(".webp.part")
        head = run_aws("s3api", "head-object", "--bucket", args.bucket, "--key", key)
        if not destination.exists() or destination.stat().st_size != head["ContentLength"]:
            part.unlink(missing_ok=True)
            run_aws(
                "s3api",
                "get-object",
                "--bucket",
                args.bucket,
                "--key",
                key,
                str(part),
            )
            if part.stat().st_size != head["ContentLength"]:
                raise RuntimeError(f"short download for {key}")
            part.replace(destination)

        with Image.open(destination) as image:
            image.load()
            decoded_mode = image.mode
            decoded_size = list(image.size)

        records.append(
            {
                "sequence": number - 1,
                "id": photo_id,
                "key": key,
                "selection_categories": labels[photo_id],
                "original_width": row["w"],
                "original_height": row["h"],
                "derivative_bytes": destination.stat().st_size,
                "etag": head["ETag"].strip('"'),
                "content_type": head.get("ContentType"),
                "decoded_mode": decoded_mode,
                "decoded_size": decoded_size,
                "sha256": sha256_file(destination),
                "source_ancestry": "not present in index.json",
            }
        )
        print(f"[{number:02d}/{len(selected)}] {photo_id} {destination.stat().st_size} bytes")

    write_json(TEST_IMAGES_DIR.parent / "test-set.json", records)
    print(f"wrote {len(records)} deterministic records")


if __name__ == "__main__":
    main()
