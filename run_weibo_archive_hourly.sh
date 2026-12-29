#!/bin/zsh
set -uo pipefail

script_path="${0:A}"
script_dir="${script_path:h}"
cd "$script_dir"

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

if [[ -f ".env" ]]; then
  set -a
  source ".env"
  set +a
fi

mkdir -p logs
schedule_config="${WEIBO_ARCHIVE_SCHEDULE_CONFIG:-schedule_config.json}"
lock_dir=".scheduler.lock"
lock_acquired=0

acquire_scheduler_lock() {
  if mkdir "$lock_dir" 2>/dev/null; then
    echo "$$" > "$lock_dir/pid"
    lock_acquired=1
    return 0
  fi
  local existing_pid=""
  existing_pid="$(cat "$lock_dir/pid" 2>/dev/null || true)"
  if [[ -n "$existing_pid" ]] && kill -0 "$existing_pid" 2>/dev/null; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S %z')] archive scheduler already running pid=$existing_pid; exiting"
    return 1
  fi
  if [[ -z "$existing_pid" && -d "$lock_dir" ]]; then
    local now_epoch lock_mtime
    now_epoch="$(date +%s)"
    lock_mtime="$(stat -f %m "$lock_dir" 2>/dev/null || echo "$now_epoch")"
    if (( now_epoch - lock_mtime < 10 )); then
      echo "[$(date '+%Y-%m-%d %H:%M:%S %z')] archive scheduler lock contention; exiting"
      return 1
    fi
  fi
  local stale_dir="${lock_dir}.stale.$$"
  if mv "$lock_dir" "$stale_dir" 2>/dev/null; then
    rm -rf "$stale_dir"
    if mkdir "$lock_dir" 2>/dev/null; then
      echo "$$" > "$lock_dir/pid"
      lock_acquired=1
      return 0
    fi
  fi
  echo "[$(date '+%Y-%m-%d %H:%M:%S %z')] archive scheduler already running (lock held); exiting"
  return 1
}

read_schedule() {
  python3 - "$schedule_config" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
default = {"interval_minutes": 60, "jitter_seconds": 300}
allowed = {5, 10, 20, 30, 60}

if not path.exists():
    path.write_text(json.dumps(default, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

try:
    data = json.loads(path.read_text(encoding="utf-8"))
except Exception:
    data = default

interval = int(data.get("interval_minutes", default["interval_minutes"]))
jitter = int(data.get("jitter_seconds", default["jitter_seconds"]))
if interval not in allowed:
    interval = default["interval_minutes"]
if jitter < 0:
    jitter = default["jitter_seconds"]
if jitter > 300:
    jitter = 300

print(f"{interval} {jitter}")
PY
}

rotate_service_logs() {
  python3 <<'PY'
import os
from pathlib import Path

from delivery_outbox import atomic_write_bytes

maximum_bytes = 8 * 1024 * 1024
retained_bytes = 1024 * 1024
for path in (Path("logs/launchd.out.log"), Path("logs/launchd.err.log")):
    try:
        size = path.stat().st_size
    except OSError:
        continue
    if size <= maximum_bytes:
        continue
    with path.open("rb") as source:
        source.seek(max(0, size - retained_bytes))
        tail = source.read()
    atomic_write_bytes(path.with_name(path.name + ".1"), tail, mode=0o600)
    with path.open("r+b") as active:
        active.truncate(0)
        active.flush()
        os.fsync(active.fileno())
PY
}

run_platform() {
  weibo_status_file="${WEIBO_ARCHIVE_WEIBO_STATUS_FILE:-weibo_monitor_status.json}"
  xueqiu_status_file="${WEIBO_ARCHIVE_XUEQIU_STATUS_FILE:-xueqiu_monitor_status.json}"

  if [[ "$1" == "weibo" ]]; then
    exec python3 weibo_archive.py \
    --accounts "${WEIBO_ACCOUNTS_CONFIG:-weibo_accounts.json}" \
    --output-dir "${WEIBO_ARCHIVE_OUTPUT_DIR:-accounts}" \
    --status-file "$weibo_status_file" \
    --deepseek-config "${WEIBO_ARCHIVE_DEEPSEEK_CONFIG:-deepseek_config.json}" \
    --feishu-config "${WEIBO_ARCHIVE_FEISHU_CONFIG:-feishu_config.json}" \
    --delay "${WEIBO_ARCHIVE_DELAY:-1.5}" \
    --max-pages "${WEIBO_ARCHIVE_MAX_PAGES:-3}" \
    --stop-after-pages-without-new "${WEIBO_ARCHIVE_STOP_AFTER_OLD_PAGES:-2}" \
    --account-delay "${WEIBO_ARCHIVE_ACCOUNT_DELAY:-4.0}"
  elif [[ -f "${XUEQIU_ACCOUNTS_CONFIG:-xueqiu_accounts.json}" ]]; then
    exec python3 xueqiu_archive.py \
      --accounts "${XUEQIU_ACCOUNTS_CONFIG:-xueqiu_accounts.json}" \
      --output-dir "${WEIBO_ARCHIVE_OUTPUT_DIR:-accounts}" \
      --status-file "$xueqiu_status_file" \
      --deepseek-config "${WEIBO_ARCHIVE_DEEPSEEK_CONFIG:-deepseek_config.json}" \
      --feishu-config "${WEIBO_ARCHIVE_FEISHU_CONFIG:-feishu_config.json}" \
      --delay "${XUEQIU_ARCHIVE_DELAY:-1.5}" \
      --max-pages "${XUEQIU_ARCHIVE_MAX_PAGES:-2}" \
      --account-delay "${XUEQIU_ARCHIVE_ACCOUNT_DELAY:-4.0}"
  fi
  return 1
}

if [[ "${1:-}" == "--platform" && ( "${2:-}" == "weibo" || "${2:-}" == "xueqiu" ) ]]; then
  run_platform "$2"
  exit $?
fi

if ! acquire_scheduler_lock; then
  exit 0
fi
trap 'if (( lock_acquired == 1 )); then rm -rf "$lock_dir"; fi' EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

run_archive_once() {
  export ARCHIVE_RUN_ID="$(/usr/bin/uuidgen)"
  [[ -n "$ARCHIVE_RUN_ID" ]] || return 1
  echo "[$(date '+%Y-%m-%d %H:%M:%S %z')] start weibo archive"
  python3 - "$script_path" "$1" <<'PY'
import os
from pathlib import Path
import sys
from social_common import run_platforms, merge_monitor_status

files = {"weibo": os.getenv("WEIBO_ARCHIVE_WEIBO_STATUS_FILE", "weibo_monitor_status.json"),
         "xueqiu": os.getenv("WEIBO_ARCHIVE_XUEQIU_STATUS_FILE", "xueqiu_monitor_status.json")}
commands = {p: ["/bin/zsh", sys.argv[1], "--platform", p] for p in files}
codes = run_platforms(commands, int(sys.argv[2]), os.getppid(), Path.cwd())
output = Path(os.getenv("WEIBO_ARCHIVE_STATUS_FILE", "monitor_status.json"))
ok = merge_monitor_status(output, os.environ["ARCHIVE_RUN_ID"], [(p, files[p], codes[p]) for p in files])
raise SystemExit(0 if ok and not any(codes.values()) else 1)
PY
  echo "[$(date '+%Y-%m-%d %H:%M:%S %z')] done weibo archive exit_code=$?"
}

echo "[$(date '+%Y-%m-%d %H:%M:%S %z')] archive scheduler started"

while true; do
  if [[ -f ".env" ]]; then
    set -a
    source ".env"
    set +a
  fi

  rotate_service_logs

  schedule=($(read_schedule))
  interval_minutes="${schedule[1]:-60}"
  jitter_seconds="${schedule[2]:-300}"
  base_seconds=$(( interval_minutes * 60 ))
  (( jitter_seconds > base_seconds / 2 )) && jitter_seconds=$(( base_seconds / 2 ))
  jitter_span=$(( jitter_seconds * 2 + 1 ))
  jitter_offset=$(( RANDOM % jitter_span - jitter_seconds ))
  sleep_seconds=$(( base_seconds + jitter_offset ))
  if (( sleep_seconds < 1 )); then
    sleep_seconds=1
  fi

  deadline=$(( $(date +%s) + sleep_seconds ))
  budget=$(( sleep_seconds - 5 ))
  (( budget > 900 )) && budget=900
  run_archive_once "$budget"
  sleep_seconds=$(( deadline - $(date +%s) ))
  (( sleep_seconds < 0 )) && sleep_seconds=0
  next_run="$(date -v+"${sleep_seconds}"S '+%Y-%m-%d %H:%M:%S %z' 2>/dev/null || date '+%Y-%m-%d %H:%M:%S %z')"
  echo "[$(date '+%Y-%m-%d %H:%M:%S %z')] next run in ${sleep_seconds}s (interval=${interval_minutes}m jitter=${jitter_offset}s, range=±${jitter_seconds}s) at ${next_run}"
  # Recheck wall time after wake instead of sleeping the remaining interval.
  while (( (remaining = deadline - $(date +%s)) > 0 )); do
    sleep "$(( remaining < 30 ? remaining : 30 ))"
  done
done
