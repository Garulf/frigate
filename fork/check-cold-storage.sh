#!/usr/bin/env bash
# Check cold storage in a running container against a real network share.
# usage: fork/check-cold-storage.sh <image> <docker volume> <command that stops the server>
set -euo pipefail

image=$1
volume=$2
stop_server=$3
name=frigate-check-$volume
config=$(mktemp -d)

cat > "$config/config.yml" <<'YAML'
mqtt:
  enabled: false
record:
  enabled: true
  expire_interval: 1
  continuous:
    days: 30
  cold_storage:
    enabled: true
    after_days: 7
cameras:
  yard:
    enabled: false
    ffmpeg:
      inputs:
        - path: rtsp://127.0.0.1:8554/none
          roles: [detect, record]
    detect:
      width: 640
      height: 360
YAML

in_container() { docker exec -i "$name" "$@"; }

cleanup() {
    status=$?
    [[ $status -eq 0 ]] || docker logs "$name" 2>&1 | tail -n 80
    docker rm --force "$name" >/dev/null 2>&1 || true
}
trap cleanup EXIT

# usage: add_recording <id> <age in days>, prints its start time
add_recording() {
    in_container python3 - "$1" "$2" <<'PY'
import datetime, os, sqlite3, subprocess, sys

id, age = sys.argv[1], float(sys.argv[2])
start = int(datetime.datetime.now().timestamp() - age * 86400)
when = datetime.datetime.fromtimestamp(start, datetime.UTC)
path = when.strftime("/media/frigate/recordings/%Y-%m-%d/%H/yard/%M.%S.mp4")
os.makedirs(os.path.dirname(path), exist_ok=True)
subprocess.run(
    ["/usr/lib/ffmpeg/7.0/bin/ffmpeg", "-v", "error", "-y", "-f", "lavfi"]
    + ["-i", "testsrc=size=640x360:rate=10:duration=10"]
    + ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "10", path],
    check=True,
)
db = sqlite3.connect("/config/frigate.db", timeout=30)
db.execute(
    "INSERT INTO recordings (id, camera, path, start_time, end_time, duration,"
    " motion, objects, dBFS, segment_size) VALUES (?, 'yard', ?, ?, ?, 10, 0, 0, 0, 1)",
    (id, path, start, start + 10),
)
db.commit()
print(start)
PY
}

recording_path() {
    in_container python3 -c "
import sqlite3
row = sqlite3.connect('/config/frigate.db', timeout=30).execute(
    'SELECT path FROM recordings WHERE id = ?', ('$1',)).fetchone()
print(row[0] if row else 'deleted')"
}

# usage: wait_for <seconds> <description> <command...>
wait_for() {
    local deadline=$((SECONDS + $1)) description=$2
    shift 2
    until "$@"; do
        if ((SECONDS > deadline)); then
            echo "FAILED: $description" >&2
            return 1
        fi
        sleep 2
    done
    echo "ok: $description"
}

# shellcheck disable=SC2053 # the second argument is a glob
path_matches() { [[ $(recording_path "$1") == $2 ]]; }
api_responds() { in_container curl -sf -m 5 http://127.0.0.1:5000/api/version >/dev/null 2>&1; }
logged() { docker logs "$name" 2>&1 | grep -q "$1"; }

docker run --detach --name "$name" --shm-size 128m \
    --volume "$config:/config" --volume "$volume:/media/frigate_cold" \
    "$image" >/dev/null

wait_for 120 "Frigate starts" api_responds
start=$(add_recording archived 10)
hot_path=$(recording_path archived)
wait_for 150 "recording moves to the share" path_matches archived "/media/frigate_cold/*"
in_container test ! -e "$hot_path"
echo "ok: original is deleted"

frames=$(in_container /usr/lib/ffmpeg/7.0/bin/ffprobe -v error -count_frames \
    -select_streams v -show_entries stream=nb_read_frames -of csv=p=0 \
    "http://127.0.0.1:5000/vod/yard/start/$start/end/$((start + 10))/index.m3u8" |
    grep -oE '[0-9]+' | sort -n | tail -n 1)
if ((frames < 90)); then
    echo "FAILED: playback from the share returned $frames of 100 frames" >&2
    exit 1
fi
echo "ok: recording plays from the share ($frames of 100 frames)"

eval "$stop_server"
add_recording waiting 10 >/dev/null
add_recording expired 40 >/dev/null
wait_for 200 "outage is noticed" logged "does not respond\|is offline\|Failed to move"
wait_for 200 "normal cleanup continues during the outage" path_matches expired deleted
path_matches waiting "/media/frigate/recordings/*"
echo "ok: recording that could not move is still there"
path_matches archived "/media/frigate_cold/*"
echo "ok: archived recording is still known"
api_responds
echo "ok: Frigate still responds"
