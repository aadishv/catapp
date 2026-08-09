#!/usr/bin/env python3
"""List 7z metadata without extracting archive contents."""

import argparse
import collections
import concurrent.futures
import json
import pathlib
import subprocess
import time


def parse_archive(path: pathlib.Path):
    started = time.time()
    result = subprocess.run(
        ["7z", "l", "-slt", str(path)],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    header, entries_text = result.stdout.split("----------", 1)
    metadata = {}
    for line in header.splitlines():
        if " = " in line:
            key, value = line.split(" = ", 1)
            metadata[key.strip()] = value.strip()

    entries = []
    for block in entries_text.strip().split("\n\n"):
        entry = {}
        for line in block.splitlines():
            if " = " in line:
                key, value = line.split(" = ", 1)
                entry[key.strip()] = value.strip()
        if entry.get("Path"):
            entries.append(entry)
    return path, metadata, entries, time.time() - started


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "archive_dir",
        type=pathlib.Path,
        nargs="?",
        default=pathlib.Path("/home/ec2-user/cat-download/archives"),
    )
    parser.add_argument("--output", type=pathlib.Path)
    parser.add_argument("--jobs", type=int, default=8)
    args = parser.parse_args()

    archives = sorted(args.archive_dir.glob("Cats.*.7z"))
    if not archives:
        parser.error(f"no Cats.*.7z files found in {args.archive_dir}")
    output = args.output or args.archive_dir.parent / "inventory.json"

    started = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as executor:
        results = list(executor.map(parse_archive, archives))

    extension_count = collections.Counter()
    extension_bytes = collections.Counter()
    basenames = collections.Counter()
    stems = collections.Counter()
    files = []
    directory_count = encrypted_count = empty_count = suspicious_count = 0
    archive_rows = []

    for archive, metadata, entries, seconds in results:
        archive_files = archive_bytes = 0
        for entry in entries:
            path = entry["Path"]
            attributes = entry.get("Attributes", "")
            size = int(entry.get("Size") or 0)
            if "D" in attributes:
                directory_count += 1
                continue
            archive_files += 1
            archive_bytes += size
            files.append((size, path, archive.name))
            empty_count += size == 0
            encrypted_count += entry.get("Encrypted") == "+"
            pure_path = pathlib.PurePosixPath(path)
            suspicious_count += path.startswith("/") or ".." in pure_path.parts
            basenames[pure_path.name] += 1
            stems[pure_path.stem] += 1
            extension = pure_path.suffix.lower() or "<none>"
            extension_count[extension] += 1
            extension_bytes[extension] += size
        archive_rows.append(
            {
                "archive": archive.name,
                "packed_bytes": archive.stat().st_size,
                "unpacked_bytes": archive_bytes,
                "files": archive_files,
                "solid": metadata.get("Solid"),
                "method": metadata.get("Method"),
                "list_seconds": seconds,
            }
        )

    duplicate_basenames = {name: count for name, count in basenames.items() if count > 1}
    duplicate_stems = {name: count for name, count in stems.items() if count > 1}
    report = {
        "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_seconds": time.time() - started,
        "archives": len(archives),
        "packed_bytes": sum(row["packed_bytes"] for row in archive_rows),
        "unpacked_bytes": sum(row["unpacked_bytes"] for row in archive_rows),
        "files": len(files),
        "directories": directory_count,
        "encrypted_files": encrypted_count,
        "empty_files": empty_count,
        "suspicious_paths": suspicious_count,
        "unique_basenames": len(basenames),
        "duplicate_basenames": len(duplicate_basenames),
        "duplicate_file_copies": sum(count - 1 for count in basenames.values()),
        "unique_content_ids": len(stems),
        "duplicate_content_ids": len(duplicate_stems),
        "extensions": [
            {"extension": ext, "files": count, "bytes": extension_bytes[ext]}
            for ext, count in extension_count.most_common()
        ],
        "largest_files": [
            {"path": path, "archive": archive, "bytes": size}
            for size, path, archive in sorted(files, reverse=True)[:20]
        ],
        "archives_detail": archive_rows,
    }
    output.write_text(json.dumps(report, indent=2) + "\n")

    print(f"archives: {report['archives']}")
    print(f"packed: {report['packed_bytes'] / 1e9:.2f} GB")
    print(f"unpacked: {report['unpacked_bytes'] / 1e9:.2f} GB")
    print(f"files: {report['files']}")
    print(f"unique content IDs: {report['unique_content_ids']}")
    print(f"duplicate file copies: {report['duplicate_file_copies']}")
    print(f"encrypted files: {encrypted_count}")
    print(f"empty files: {empty_count}")
    print(f"suspicious paths: {suspicious_count}")
    print(f"elapsed: {report['elapsed_seconds']:.1f}s")
    print("\nextensions:")
    for item in report["extensions"]:
        print(f"  {item['extension']}: {item['files']} files, {item['bytes'] / 1e9:.2f} GB")


if __name__ == "__main__":
    main()
