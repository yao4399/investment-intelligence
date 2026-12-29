#!/bin/zsh
set -euo pipefail
render_plist() {
  /usr/bin/python3 - "$1" "$2" <<'PLISTPY'
import os, pathlib, plistlib, sys
from xml.sax.saxutils import escape
src, dst = map(pathlib.Path, sys.argv[1:])
content = src.read_text().replace("__HOME__", escape(os.environ["HOME"]))
dst.write_bytes(plistlib.dumps(plistlib.loads(content.encode())))
PLISTPY
}


label="org.investmentintelligence.weibo.archive"
valuation_label="org.investmentintelligence.index.valuation.digest"
discovery_evening_label="org.investmentintelligence.author.discovery.evening"
source_dir="${WEIBO_ARCHIVE_SOURCE_DIR:-${0:A:h}}"
service_dir="${WEIBO_ARCHIVE_SERVICE_DIR:-$HOME/.investment_intelligence}"
valuation_runtime_dir="$service_dir/index_valuation_runtime"
launch_agents_dir="${WEIBO_ARCHIVE_LAUNCH_AGENTS_DIR:-$HOME/Library/LaunchAgents}"
plist_name="$label.plist"
plist_path="$launch_agents_dir/$plist_name"
domain="gui/$(id -u)"
retry_label="org.investmentintelligence.index.valuation.retry"
retry_plist_path="$launch_agents_dir/$retry_label.plist"
valuation_plist_name="$valuation_label.plist"
valuation_plist_path="$launch_agents_dir/$valuation_plist_name"
discovery_evening_plist_name="$discovery_evening_label.plist"
discovery_evening_plist_path="$launch_agents_dir/$discovery_evening_plist_name"

usage() {
  cat <<EOF
Usage: $0 <command>

Commands:
  install    Install or refresh monitor, valuation digest, and discovery runtimes.
             --discovery-only installs the separate discovery runtime without restarting monitors.
             --discovery-evening installs/reloads the nightly author discovery email schedule only.
  start      Start the monitor and keep scheduled jobs enabled.
  stop       Stop all managed jobs without restarting them. They remain installed.
  restart    Stop and restart the monitor and reload scheduled jobs.
  disable    Stop and disable all managed jobs.
  enable     Enable all managed jobs and start the monitor now.
  status     Show monitor, valuation schedule, and author evening schedule status.
  logs       Show recent stdout/stderr logs for all managed jobs.
  uninstall  Stop all managed jobs and remove them from LaunchAgents.
EOF
}

sync_code_dir() {
  local src="$1"
  local dst="$2"
  mkdir -p "$dst"
  if command -v rsync >/dev/null 2>&1; then
    rsync -a --delete --exclude='__pycache__/' --exclude='*.pyc' "$src/" "$dst/"
  else
    rm -rf "$dst"
    /usr/bin/ditto "$src" "$dst"
  fi
}

install_discovery_files() {
  local discovery_dir="$service_dir/author_discovery_runtime"
  mkdir -p "$discovery_dir/data" "$discovery_dir/docs" "$discovery_dir/tests"
  sync_code_dir "$source_dir/author_discovery" "$discovery_dir/author_discovery"
  cp "$source_dir/discovery_cli.py" "$discovery_dir/"
  cp "$source_dir/scripts/run_author_evening.py" "$discovery_dir/"
  cp "$source_dir/tests/test_author_discovery.py" "$source_dir/tests/test_author_evening.py" "$discovery_dir/tests/"
  touch "$discovery_dir/tests/__init__.py"
  cp "$source_dir/weibo_archive.py" "$source_dir/xueqiu_archive.py" "$source_dir/weibo_latest.py" "$source_dir/delivery_outbox.py" "$source_dir/social_common.py" "$discovery_dir/"
  cp "$source_dir/docs/author_discovery_design.md" "$source_dir/docs/author_evening_policy.md" "$discovery_dir/docs/"
  /usr/bin/python3 "$source_dir/scripts/build_runtime_manifest.py" --root "$discovery_dir" --output "$discovery_dir/build_manifest.json"
}

copy_service_files() {
  install_discovery_files
  mkdir -p "$launch_agents_dir" "$service_dir" "$service_dir/logs" \
    "$valuation_runtime_dir/scripts" "$valuation_runtime_dir/data" \
    "$valuation_runtime_dir/reports"
  cp "$source_dir/weibo_archive_service.sh" "$service_dir/"
  cp "$source_dir/weibo_archive.py" "$service_dir/"
  cp "$source_dir/xueqiu_archive.py" "$service_dir/"
  cp "$source_dir/delivery_outbox.py" "$service_dir/"
  cp "$source_dir/social_common.py" "$service_dir/"
  cp "$source_dir/weibo_latest.py" "$service_dir/"
  cp "$source_dir/run_weibo_archive_hourly.sh" "$service_dir/"
  cp "$source_dir/scripts/run_index_valuation_digest.sh" "$service_dir/"
  sync_code_dir "$source_dir/index_valuation" "$valuation_runtime_dir/index_valuation"
  cp "$source_dir/weibo_archive.py" "$valuation_runtime_dir/"
  cp "$source_dir/delivery_outbox.py" "$valuation_runtime_dir/"
  cp "$source_dir/social_common.py" "$valuation_runtime_dir/"
  cp "$source_dir/weibo_latest.py" "$valuation_runtime_dir/"
  cp "$source_dir/scripts/update_index_valuation_daily.sh" "$valuation_runtime_dir/scripts/"
  cp "$source_dir/scripts/update_index_valuation_daily.py" "$valuation_runtime_dir/scripts/"
  cp "$source_dir/scripts/compact_index_valuation_db.py" "$valuation_runtime_dir/scripts/"
  cp "$source_dir/scripts/validate_fund_purchase_shadow.py" "$valuation_runtime_dir/scripts/"
  cp "$source_dir/scripts/refresh_fund_purchase.py" "$valuation_runtime_dir/scripts/"
  cp "$source_dir/scripts/build_runtime_manifest.py" "$valuation_runtime_dir/scripts/"
  cp "$source_dir/scripts/send_index_valuation_digest.py" "$valuation_runtime_dir/scripts/"
  cp "$source_dir/scripts/send_index_valuation_email.py" "$valuation_runtime_dir/scripts/"
  cp "$source_dir/scripts/send_index_valuation_failure.py" "$valuation_runtime_dir/scripts/"
  [[ -f "$source_dir/scripts/apple_mail_index_delivery.applescript" ]] && cp "$source_dir/scripts/apple_mail_index_delivery.applescript" "$valuation_runtime_dir/scripts/"
  if [[ ! -d "$valuation_runtime_dir/data/index_valuation" && -d "$source_dir/data/index_valuation" ]]; then
    /usr/bin/ditto "$source_dir/data/index_valuation" "$valuation_runtime_dir/data/index_valuation"
  fi
  if [[ ! -d "$valuation_runtime_dir/reports/index_valuation" && -d "$source_dir/reports/index_valuation" ]]; then
    /usr/bin/ditto "$source_dir/reports/index_valuation" "$valuation_runtime_dir/reports/index_valuation"
  fi
  cp "$source_dir/$plist_name" "$service_dir/"
  cp "$source_dir/$valuation_plist_name" "$service_dir/"
  [[ -f "$source_dir/$discovery_evening_plist_name" ]] && cp "$source_dir/$discovery_evening_plist_name" "$service_dir/"
  # Never overwrite runtime-edited configs or credentials if they already exist.
  [[ -f "$service_dir/weibo_accounts.json" ]] || { [[ -f "$source_dir/weibo_accounts.json" ]] && cp "$source_dir/weibo_accounts.json" "$service_dir/"; }
  [[ -f "$service_dir/xueqiu_accounts.json" ]] || { [[ -f "$source_dir/xueqiu_accounts.json" ]] && cp "$source_dir/xueqiu_accounts.json" "$service_dir/"; }
  [[ -f "$service_dir/schedule_config.json" ]] || { [[ -f "$source_dir/schedule_config.json" ]] && cp "$source_dir/schedule_config.json" "$service_dir/"; }
  [[ -f "$service_dir/feishu_config.json" ]] || { [[ -f "$source_dir/feishu_config.json" ]] && cp "$source_dir/feishu_config.json" "$service_dir/"; }
  [[ -f "$service_dir/deepseek_config.json" ]] || { [[ -f "$source_dir/deepseek_config.json" ]] && cp "$source_dir/deepseek_config.json" "$service_dir/"; }
  [[ -f "$service_dir/index_valuation_email_config.json" ]] || { [[ -f "$source_dir/index_valuation_email_config.json" ]] && cp "$source_dir/index_valuation_email_config.json" "$service_dir/"; }
  [[ -f "$service_dir/.env" ]] || { [[ -f "$source_dir/.env" ]] && cp "$source_dir/.env" "$service_dir/"; }
  [[ -d "$source_dir/accounts" && ! -d "$service_dir/accounts" ]] && cp -R "$source_dir/accounts" "$service_dir/"

  chmod +x "$service_dir/run_weibo_archive_hourly.sh"
  chmod +x "$service_dir/run_index_valuation_digest.sh"
  chmod +x "$service_dir/weibo_archive_service.sh"
  chmod +x "$valuation_runtime_dir/scripts/update_index_valuation_daily.sh"
  chmod +x "$valuation_runtime_dir/scripts/update_index_valuation_daily.py"
  chmod +x "$valuation_runtime_dir/scripts/compact_index_valuation_db.py"
  chmod +x "$valuation_runtime_dir/scripts/build_runtime_manifest.py"
  chmod +x "$valuation_runtime_dir/scripts/send_index_valuation_digest.py"
  chmod +x "$valuation_runtime_dir/scripts/send_index_valuation_email.py"
  chmod +x "$valuation_runtime_dir/scripts/send_index_valuation_failure.py"
  for private_file in "$service_dir/.env" "$service_dir/feishu_config.json" "$service_dir/deepseek_config.json" \
    "$service_dir/index_valuation_email_config.json" \
    "$service_dir/weibo_accounts.json" "$service_dir/xueqiu_accounts.json"; do
    [[ -f "$private_file" ]] && chmod 600 "$private_file"
  done
  /usr/bin/python3 "$valuation_runtime_dir/scripts/build_runtime_manifest.py" \
    --root "$valuation_runtime_dir" \
    --output "$valuation_runtime_dir/build_manifest.json"
  /usr/bin/python3 - "$retry_plist_path" "$retry_label" "$service_dir" <<'PY'
import plistlib
import sys
from pathlib import Path

path, label, service = sys.argv[1:]
root = Path(service)
script = root / "index_valuation_runtime/scripts/send_index_valuation_email.py"
args = ["/usr/bin/python3", str(script), "--action", "recover",
        "--state", str(root / "index_valuation_email_state.json"),
        "--config", str(root / "index_valuation_email_config.json")]
Path(path).write_bytes(plistlib.dumps(dict(Label=label, ProgramArguments=args,
    WorkingDirectory=service, StartInterval=300,
    StandardErrorPath=str(root / "logs/index_valuation_digest.err.log"),
    StandardOutPath=str(root / "logs/index_valuation_digest.out.log"))))
PY
  render_plist "$service_dir/$plist_name" "$plist_path"
  render_plist "$service_dir/$valuation_plist_name" "$valuation_plist_path"
  [[ -f "$service_dir/$discovery_evening_plist_name" ]] && render_plist "$service_dir/$discovery_evening_plist_name" "$discovery_evening_plist_path"
}

bootstrap_plist() {
  local target_plist="$1"
  local target_label="$2"
  [[ -f "$target_plist" ]] || return 0
  launchctl bootout "$domain/$target_label" 2>/dev/null || true
  launchctl enable "$domain/$target_label"
  # bootout can return while launchd is still tearing down the old process.
  local attempt
  for attempt in {1..15}; do
    if launchctl bootstrap "$domain" "$target_plist" 2>/dev/null; then
      return 0
    fi
    sleep 1
  done
  launchctl bootstrap "$domain" "$target_plist"
}

install_job() {
  copy_service_files
  bootstrap_plist "$plist_path" "$label"
  bootstrap_plist "$valuation_plist_path" "$valuation_label"
  bootstrap_plist "$retry_plist_path" "$retry_label"
  bootstrap_plist "$discovery_evening_plist_path" "$discovery_evening_label"
  launchctl kickstart "$domain/$label"
  echo "Installed and enabled $label, $valuation_label (08:00/10:00/12:00/20:00), and $discovery_evening_label (20:30/21:00/21:30)"
}

case "${1:-}" in
  install)
    if [[ "${2:-}" == "--discovery-evening" ]]; then
      install_discovery_files
      mkdir -p "$service_dir/logs" "$launch_agents_dir"
      render_plist "$source_dir/$discovery_evening_plist_name" "$discovery_evening_plist_path"
      bootstrap_plist "$discovery_evening_plist_path" "$discovery_evening_label"
      echo "Installed nightly author email at 20:30 with 21:00/21:30 retries"
    elif [[ "${2:-}" == "--discovery-only" ]]; then
      install_discovery_files
      echo "Installed author discovery runtime; monitor jobs and configuration untouched"
    else
      install_job
    fi
    ;;
  start)
    launchctl enable "$domain/$label" 2>/dev/null || true
    launchctl enable "$domain/$valuation_label" 2>/dev/null || true
    launchctl enable "$domain/$retry_label" 2>/dev/null || true
    [[ -f "$discovery_evening_plist_path" ]] && launchctl enable "$domain/$discovery_evening_label" 2>/dev/null || true
    launchctl kickstart -k "$domain/$label"
    echo "Started $label; scheduled jobs remain enabled."
    ;;
  stop)
    launchctl kill TERM "$domain/$label" 2>/dev/null || true
    launchctl bootout "$domain/$label" 2>/dev/null || true
    launchctl bootout "$domain/$valuation_label" 2>/dev/null || true
    launchctl bootout "$domain/$retry_label" 2>/dev/null || true
    launchctl bootout "$domain/$discovery_evening_label" 2>/dev/null || true
    echo "Stopped all managed jobs (plists remain installed; run 'enable' or 'restart' to resume)."
    ;;
  restart)
    bootstrap_plist "$plist_path" "$label"
    bootstrap_plist "$valuation_plist_path" "$valuation_label"
    bootstrap_plist "$retry_plist_path" "$retry_label"
    bootstrap_plist "$discovery_evening_plist_path" "$discovery_evening_label"
    launchctl kickstart "$domain/$label"
    echo "Restarted all managed jobs."
    ;;
  disable)
    launchctl disable "$domain/$label" 2>/dev/null || true
    launchctl disable "$domain/$valuation_label" 2>/dev/null || true
    launchctl disable "$domain/$retry_label" 2>/dev/null || true
    launchctl disable "$domain/$discovery_evening_label" 2>/dev/null || true
    launchctl kill TERM "$domain/$label" 2>/dev/null || true
    launchctl bootout "$domain/$label" 2>/dev/null || true
    launchctl bootout "$domain/$valuation_label" 2>/dev/null || true
    launchctl bootout "$domain/$retry_label" 2>/dev/null || true
    launchctl bootout "$domain/$discovery_evening_label" 2>/dev/null || true
    echo "Disabled and stopped monitor, valuation schedule, and author evening schedule."
    ;;
  enable)
    if [[ ! -f "$plist_path" || ! -f "$valuation_plist_path" || ! -f "$retry_plist_path" ]]; then
      install_job
    else
      bootstrap_plist "$plist_path" "$label"
      bootstrap_plist "$valuation_plist_path" "$valuation_label"
      bootstrap_plist "$retry_plist_path" "$retry_label"
      bootstrap_plist "$discovery_evening_plist_path" "$discovery_evening_label"
      launchctl kickstart "$domain/$label"
      echo "Enabled all managed jobs and started $label"
    fi
    ;;
  status)
    echo "== monitor =="
    launchctl print "$domain/$label" || true
    echo
    echo "== valuation schedule (08:00/10:00/12:00/20:00) =="
    launchctl print "$domain/$valuation_label" || true
    launchctl print "$domain/$retry_label" || true
    echo
    echo "== author discovery evening (20:30/21:00/21:30) =="
    launchctl print "$domain/$discovery_evening_label" || true
    ;;
  logs)
    echo "== stdout =="
    tail -80 "$service_dir/logs/launchd.out.log" 2>/dev/null || true
    echo
    echo "== stderr =="
    tail -80 "$service_dir/logs/launchd.err.log" 2>/dev/null || true
    echo
    echo "== valuation stdout =="
    tail -80 "$service_dir/logs/index_valuation_digest.out.log" 2>/dev/null || true
    echo
    echo "== valuation stderr =="
    tail -80 "$service_dir/logs/index_valuation_digest.err.log" 2>/dev/null || true
    echo
    echo "== author evening stdout =="
    tail -80 "$service_dir/logs/author_evening.out.log" 2>/dev/null || true
    echo
    echo "== author evening stderr =="
    tail -80 "$service_dir/logs/author_evening.err.log" 2>/dev/null || true
    ;;
  uninstall)
    launchctl bootout "$domain/$label" 2>/dev/null || true
    launchctl bootout "$domain/$valuation_label" 2>/dev/null || true
    launchctl bootout "$domain/$retry_label" 2>/dev/null || true
    launchctl bootout "$domain/$discovery_evening_label" 2>/dev/null || true
    rm -f "$plist_path" "$valuation_plist_path" "$discovery_evening_plist_path" "$retry_plist_path"
    echo "Uninstalled $label, $valuation_label, and $discovery_evening_label. Service files remain at $service_dir."
    ;;
  *)
    usage
    exit 2
    ;;
esac
