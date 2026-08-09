#!/usr/bin/env bash
set -euo pipefail
base=${CATAPP_INGEST_BASE:-/home/ec2-user/cat-download}
db=${CATAPP_INGEST_DB:-$base/ingest.sqlite}
total_images=${CATAPP_TOTAL_IMAGES:-109940}
total_archives=${CATAPP_TOTAL_ARCHIVES:-66}
tmux_session=${CATAPP_TMUX_SESSION:-cat-ingest}
read -ra a < /proc/stat; sleep 1; read -ra b < /proc/stat
total_a=0; total_b=0
for ((i=1;i<${#a[@]};i++)); do total_a=$((total_a+a[i])); done
for ((i=1;i<${#b[@]};i++)); do total_b=$((total_b+b[i])); done
idle_a=$((a[4]+a[5])); idle_b=$((b[4]+b[5])); delta=$((total_b-total_a)); idle_delta=$((idle_b-idle_a))
cpu=$(awk -v d="$delta" -v i="$idle_delta" 'BEGIN{if(d>0)printf "%.1f",100*(d-i)/d;else print "0.0"}')
mem_total=$(awk '/^MemTotal:/{print $2}' /proc/meminfo); mem_avail=$(awk '/^MemAvailable:/{print $2}' /proc/meminfo); mem_used=$((mem_total-mem_avail))
read -r photos errors archives < <(python3 - "$db" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1], timeout=5)
print(c.execute('select count(*) from photos').fetchone()[0], c.execute('select count(*) from errors').fetchone()[0], c.execute("select count(*) from archives where status='done'").fetchone()[0])
PY
)
start=$(cat "$base/full-run.started"); baseline=$(cat "$base/full-run.baseline"); now=$(date +%s); elapsed=$((now-start)); new=$((photos-baseline))
if tmux has-session -t "$tmux_session" 2>/dev/null; then state=running; elif [[ -f "$base/full-run.exit" ]]; then state="exited($(cat "$base/full-run.exit"))"; else state=stopped; fi
read -r rate eta < <(python3 - "$new" "$elapsed" "$photos" "$total_images" <<'PY'
import sys
new, elapsed, done, total = map(int, sys.argv[1:])
if new <= 0 or elapsed <= 0: print('0.00', 'calculating')
else:
    rate = new / elapsed; sec = max(0, int((total-done)/rate)); h, rem = divmod(sec,3600); m,s=divmod(rem,60)
    print(f'{rate:.2f}', f'{h}h{m:02d}m{s:02d}s')
PY
)
printf 'state=%s | cpu=%s%% | ram=%.1f/%.1fGiB (%.1f%%) | images=%s/%s | rate=%s img/s | eta=%s | errors=%s | archives=%s/%s\n' \
 "$state" "$cpu" "$(awk -v x="$mem_used" 'BEGIN{print x/1048576}')" "$(awk -v x="$mem_total" 'BEGIN{print x/1048576}')" "$(awk -v u="$mem_used" -v t="$mem_total" 'BEGIN{print 100*u/t}')" "$photos" "$total_images" "$rate" "$eta" "$errors" "$archives" "$total_archives"
