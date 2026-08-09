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
