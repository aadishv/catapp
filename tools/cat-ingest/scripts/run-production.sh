#!/usr/bin/env bash
set -uo pipefail
base=${CATAPP_INGEST_BASE:-/home/ec2-user/cat-download}
ingest_dir=${CATAPP_INGEST_DIR:-/home/ec2-user/catapp-tools/cat-ingest}
bucket=${CATAPP_BUCKET:?Set CATAPP_BUCKET}
region=${AWS_REGION:-us-east-1}
prefix=${CATAPP_PHOTO_PREFIX:-photos}
manifest_key=${CATAPP_MANIFEST_KEY:-index.json}
image_jobs=${CATAPP_IMAGE_JOBS:-64}
upload_jobs=${CATAPP_UPLOAD_JOBS:-128}
mkdir -p "$base" "$base/archives" "$base/work"
rm -f "$base/full-run.exit"
date +%s > "$base/full-run.started"
python3 - "$base/ingest.sqlite" > "$base/full-run.baseline" <<'PY'
import sqlite3, sys
try:
    db = sqlite3.connect(sys.argv[1])
    print(db.execute("select count(*) from photos").fetchone()[0])
except sqlite3.Error:
    print(0)
PY
cd "$ingest_dir"
./target/release/cat-ingest \
  --archive-dir "$base/archives" \
  --work-dir "$base/work" \
  --db "$base/ingest.sqlite" \
  --bucket "$bucket" --region "$region" --prefix "$prefix" \
  --manifest-key "$manifest_key" --image-jobs "$image_jobs" \
  --upload-jobs "$upload_jobs" 2>&1 | tee -a "$base/full-run.log"
status=${PIPESTATUS[0]}
printf '%s\n' "$status" > "$base/full-run.exit"
exit "$status"
