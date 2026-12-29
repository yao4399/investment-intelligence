#!/bin/zsh
set -euo pipefail

label="org.investmentintelligence.weibo.archive.menubar"
plist_path="$HOME/Library/LaunchAgents/$label.plist"
app_dir="$HOME/Applications/InvestmentIntelligence.app"

launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
rm -f "$plist_path"

echo "Uninstalled menu bar LaunchAgent."
echo "App remains at $app_dir; remove it manually if you no longer need double-click launch."
