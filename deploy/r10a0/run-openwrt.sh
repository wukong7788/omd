#!/bin/sh
set -eu

job_dir="${1:-/mnt/data/us-sync-tool}"
case "$job_dir" in
    /*) ;;
    *) echo "Use an absolute job directory" >&2; exit 2 ;;
esac
[ -f "$job_dir/.env" ] && [ -d "$job_dir/state" ] || {
    echo "Missing .env or state directory in $job_dir" >&2
    exit 2
}

exec docker run --rm --name us-sync-tool --read-only \
    --cap-drop ALL --security-opt no-new-privileges \
    --tmpfs /tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777 \
    --env-file "$job_dir/.env" \
    --mount "type=bind,source=$job_dir/state,target=/state" \
    us-sync-tool:local
