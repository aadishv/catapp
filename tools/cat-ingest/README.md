# cat-ingest

Resumable one-shot ingestion pipeline for the cat archive.

- prefetches/extracts one solid 7z archive while processing the previous archive
- deduplicates by the SHA-256 filename used by the source collection
- normalizes EXIF orientation and creates 320w, 768w, and 1600w WebP derivatives
- embeds a 24w WebP placeholder as base64 in `index.json`
- uploads immutable derivatives directly to S3
- checkpoints completed photos and archives in SQLite
- quarantines malformed/unsupported images without aborting the run
- retains source archives; extracted work directories are deleted only after an archive completes

The runner requires `7z`, an EC2 instance role with bucket access, and AWS credentials discoverable by the standard AWS SDK chain.

```bash
cargo run --release -- \
  --archive-dir /home/ec2-user/cat-download/archives \
  --work-dir /home/ec2-user/cat-download/work \
  --db /home/ec2-user/cat-download/ingest.sqlite \
  --bucket catapp-441931764302-us-east-1-an \
  --region us-east-1 \
  --prefix photos \
  --image-jobs 48 \
  --upload-jobs 128
```

Use a separate database with `--dry-run --limit N` for smoke tests. Dry-run still extracts and encodes, but does not call S3.

## EC2 operations

The scripts in [`scripts/`](scripts/) capture the orchestration used for the production migration:

- `download-archives.sh` concurrently downloads and resumes archive files listed in `CATAPP_URL_FILE`.
- `run-production.sh` records a baseline, runs the release binary, logs output, and persists its exit status.
- `status.sh` reports CPU/RAM, SQLite progress, throughput, and ETA.
- `measure-s3-derivatives.sh` totals object counts and bytes by derivative size.

They default to `/home/ec2-user/cat-download` and accept `CATAPP_*` environment overrides. `CATAPP_BUCKET` is required for commands that access S3. For the production settings used in August 2026:

```bash
export CATAPP_BUCKET=catapp-441931764302-us-east-1-an
export CATAPP_IMAGE_JOBS=64
export CATAPP_UPLOAD_JOBS=128

tmux new-session -d -s cat-ingest './scripts/run-production.sh'
./scripts/status.sh
```

Do not commit URL lists, AWS credentials, archives, SQLite checkpoints, logs, or generated manifests.

## CLIP follow-up

See [`../../docs/orin-clip-embeddings-runbook.md`](../../docs/orin-clip-embeddings-runbook.md) for the gated Jetson Orin Nano plan to produce the search embeddings after ingestion.
