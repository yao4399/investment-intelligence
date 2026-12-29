#!/bin/zsh
set -euo pipefail

export PATH="/opt/anaconda3/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export TZ="Asia/Shanghai"

service_dir="${WEIBO_ARCHIVE_SERVICE_DIR:-$HOME/.investment_intelligence}"
runtime_dir="${INDEX_VALUATION_RUNTIME_DIR:-$service_dir/index_valuation_runtime}"
email_state_path="$service_dir/index_valuation_email_state.json"
email_config_path="$service_dir/index_valuation_email_config.json"
lock_dir="$service_dir/.index_valuation_digest.lock"
stage="update"
lock_acquired=0

mkdir -p "$service_dir/logs"
cd "$service_dir"

if [[ -f ".env" ]]; then
  set -a
  source ".env"
  set +a
fi

acquire_lock() {
  if mkdir "$lock_dir" 2>/dev/null; then
    echo "$$" > "$lock_dir/pid"
    lock_acquired=1
    return 0
  fi
  local existing_pid=""
  existing_pid="$(cat "$lock_dir/pid" 2>/dev/null || true)"
  if [[ -n "$existing_pid" ]] && kill -0 "$existing_pid" 2>/dev/null; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S %z')] index valuation digest already running pid=$existing_pid"
    return 75
  fi
  # If PID file is not written yet, check lock age before reclaiming to avoid TOCTOU race.
  if [[ -z "$existing_pid" && -d "$lock_dir" ]]; then
    local now_epoch lock_mtime
    now_epoch="$(date +%s)"
    lock_mtime="$(stat -f %m "$lock_dir" 2>/dev/null || echo "$now_epoch")"
    if (( now_epoch - lock_mtime < 10 )); then
      echo "[$(date '+%Y-%m-%d %H:%M:%S %z')] index valuation digest lock contention; exiting"
      return 75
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
  echo "[$(date '+%Y-%m-%d %H:%M:%S %z')] index valuation digest already running (lock held)"
  return 75
}

acquire_lock || exit $?

on_exit() {
  exit_code=$?
  if (( lock_acquired == 1 )); then
    rm -rf "$lock_dir"
  fi
  if (( exit_code != 0 && exit_code != 75 )) && [[ "$stage" == "update" ]] \
      && [[ "${INDEX_VALUATION_SKIP_FAILURE_NOTIFY:-0}" != "1" ]] \
      && [[ -f "$runtime_dir/scripts/send_index_valuation_email.py" ]]; then
    set +e
    "${INDEX_VALUATION_PYTHON_BIN:-/usr/bin/python3}" "$runtime_dir/scripts/send_index_valuation_email.py" \
      --action failure \
      --config "$email_config_path" \
      --state "$email_state_path" \
      --calendar-date "$(date '+%Y-%m-%d')" \
      --slot "${delivery_slot:-morning}" \
      --exit-code "$exit_code" \
      --log "$service_dir/logs/index_valuation_digest.err.log"
  fi
  exit "$exit_code"
}
trap on_exit EXIT

current_hour="$(date '+%H')"
current_hour=$((10#$current_hour))
if (( current_hour < 20 )); then
  delivery_slot="morning"
else
  delivery_slot="evening"
fi
if [[ -n "${INDEX_VALUATION_DELIVERY_SLOT_OVERRIDE:-}" ]]; then
  delivery_slot="$INDEX_VALUATION_DELIVERY_SLOT_OVERRIDE"
fi
calendar_date="$(date '+%Y-%m-%d')"

echo "[$(date '+%Y-%m-%d %H:%M:%S %z')] start index valuation slot=$delivery_slot"
if [[ ! -x "$runtime_dir/scripts/update_index_valuation_daily.sh" \
   || ! -f "$runtime_dir/scripts/send_index_valuation_email.py" ]]; then
  echo "index valuation runtime is incomplete: $runtime_dir" >&2
  exit 78
fi
update_exit=0
WEIBO_ARCHIVE_DEEPSEEK_CONFIG="$service_dir/deepseek_config.json" \
INDEX_VALUATION_RUNTIME_DIR="$runtime_dir" \
INDEX_VALUATION_DELIVERY_SLOT="$delivery_slot" \
  /bin/zsh "$runtime_dir/scripts/update_index_valuation_daily.sh" || update_exit=$?
if (( update_exit == 76 )); then
  stage="waiting"
  echo "[$(date '+%Y-%m-%d %H:%M:%S %z')] morning data pending; email deferred to the next collection window"
  exit 0
fi
if (( update_exit != 0 )); then
  exit "$update_exit"
fi
stage="delivery"

if [[ "${INDEX_VALUATION_SKIP_SEND:-0}" == "1" ]]; then
  echo "[$(date '+%Y-%m-%d %H:%M:%S %z')] update verified; delivery skipped by health check"
  exit 0
fi

if [[ "$delivery_slot" == "morning" ]]; then
  digest_path="$runtime_dir/reports/index_valuation/latest_signals_morning.json"
else
  digest_path="$runtime_dir/reports/index_valuation/latest_signals.json"
fi

"${INDEX_VALUATION_PYTHON_BIN:-/usr/bin/python3}" "$runtime_dir/scripts/send_index_valuation_email.py" \
  --action send \
  --digest "$digest_path" \
  --reports "$runtime_dir/reports/index_valuation" \
  --config "$email_config_path" \
  --state "$email_state_path" \
  --calendar-date "$calendar_date" \
  --slot "$delivery_slot"

echo "[$(date '+%Y-%m-%d %H:%M:%S %z')] done index valuation slot=$delivery_slot"
