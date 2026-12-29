#!/bin/zsh
set -euo pipefail

script_dir="${0:A:h}"
PROJECT_DIR="${INDEX_VALUATION_RUNTIME_DIR:-${script_dir:h}}"
DEEPSEEK_CONFIG="${WEIBO_ARCHIVE_DEEPSEEK_CONFIG:-$HOME/.investment_intelligence/deepseek_config.json}"

resolve_python_bin() {
  if [[ -n "${INDEX_VALUATION_PYTHON_BIN:-}" ]]; then
    echo "$INDEX_VALUATION_PYTHON_BIN"
    return 0
  fi
  local cand
  for cand in /opt/anaconda3/bin/python3 /opt/homebrew/bin/python3 /usr/local/bin/python3 "$(command -v python3 2>/dev/null || true)" /usr/bin/python3; do
    if [[ -n "$cand" && -x "$cand" ]] && "$cand" -c "import pandas, numpy, requests" >/dev/null 2>&1; then
      echo "$cand"
      return 0
    fi
  done
  echo "No Python interpreter with pandas, numpy, and requests found. Set INDEX_VALUATION_PYTHON_BIN." >&2
  return 1
}

PYTHON_BIN="$(resolve_python_bin)"
cd "$PROJECT_DIR"

delivery_slot="${INDEX_VALUATION_DELIVERY_SLOT:-evening}"
extra_args=()
if [[ "$delivery_slot" == "morning" ]]; then
  extra_args+=(--scheduled-morning)
fi
echo "index valuation update slot=$delivery_slot isolated_market_retries=3"

exec "$PYTHON_BIN" scripts/update_index_valuation_daily.py \
  --slot "$delivery_slot" \
  --runtime "$PROJECT_DIR" \
  --python-bin "$PYTHON_BIN" \
  --deepseek-config "$DEEPSEEK_CONFIG" "${extra_args[@]}"
