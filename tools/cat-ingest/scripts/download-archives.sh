#!/usr/bin/env bash
set -uo pipefail

base=${CATAPP_INGEST_BASE:-/home/ec2-user/cat-download}
urls=${CATAPP_URL_FILE:-$base/urls.txt}
out=${CATAPP_ARCHIVE_DIR:-$base/archives}
parallel=${CATAPP_DOWNLOAD_JOBS:-32}
mkdir -p "$out"
log() { printf '[%(%FT%TZ)T] %s\n' -1 "$*"; }
download_one() {
  local url=$1 path name part attempt
  path=${url%%\?*}; name=${path##*/}; part=$out/$name.part
  if [[ -s "$out/$name" ]]; then log "skip $name (already complete)"; return 0; fi
  for attempt in $(seq 1 12); do
    log "start $name attempt=$attempt"
    if curl --fail --location --continue-at - --connect-timeout 20 \
      --speed-limit 1048576 --speed-time 60 --retry 5 --retry-all-errors \
      --retry-delay 2 --silent --show-error --output "$part" "$url"; then
      mv "$part" "$out/$name"
      log "done $name bytes=$(stat -c %s "$out/$name")"
      return 0
    fi
    log "retry $name attempt=$attempt"; sleep 2
  done
  log "FAILED $name"; return 1
}
export -f download_one log
export out
[[ -f $urls ]] || { echo "URL file not found: $urls" >&2; exit 2; }
log "downloader starting urls=$(grep -c '^https://' "$urls") parallel=$parallel"
grep '^https://' "$urls" | tr '\n' '\0' | xargs -0 -r -P "$parallel" -n 1 bash -c 'download_one "$1"' _
status=$?
complete=$(find "$out" -maxdepth 1 -type f -name 'Cats.*.7z' | wc -l)
partials=$(find "$out" -maxdepth 1 -type f -name '*.part' | wc -l)
bytes=$(du -sb "$out" | awk '{print $1}')
log "downloader finished status=$status complete=$complete partials=$partials bytes=$bytes"
exit "$status"
