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


cd "${0:A:h}"

label="org.investmentintelligence.weibo.archive.menubar"
service_dir="$HOME/.investment_intelligence"
app_dir="$HOME/Applications/InvestmentIntelligence.app"
contents_dir="$app_dir/Contents"
macos_dir="$contents_dir/MacOS"
resources_dir="$contents_dir/Resources"
plist_path="$HOME/Library/LaunchAgents/$label.plist"

mkdir -p "$macos_dir" "$resources_dir" "$service_dir/logs" "$HOME/Library/LaunchAgents" "$HOME/Applications"

swiftc -O WeiboArchiveMenuBar.swift -o "$macos_dir/WeiboArchiveMenuBar"
chmod +x "$macos_dir/WeiboArchiveMenuBar"

icon_python=""
for candidate in /opt/anaconda3/bin/python3 /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
  if [[ -x "$candidate" ]] && "$candidate" -c 'import PIL' >/dev/null 2>&1; then
    icon_python="$candidate"
    break
  fi
done
if [[ -n "$icon_python" ]]; then
  "$icon_python" generate_app_icon.py
elif [[ ! -d WeiboArchive.iconset ]]; then
  echo "Pillow is unavailable and WeiboArchive.iconset is missing." >&2
  exit 1
fi
iconutil -c icns WeiboArchive.iconset -o "$resources_dir/AppIcon.icns"
# Keep the compatibility copy in Contents synchronized as older installs may
# already have one there and macOS can continue resolving it from that path.
cp "$resources_dir/AppIcon.icns" "$contents_dir/AppIcon.icns"

cat > "$contents_dir/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleExecutable</key>
  <string>WeiboArchiveMenuBar</string>
  <key>CFBundleIdentifier</key>
  <string>org.investmentintelligence.weibo.archive.menubar.app</string>
  <key>CFBundleName</key>
  <string>Weibo Archive Menu Bar</string>
  <key>CFBundleDisplayName</key>
  <string>信息监控决策台</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundleVersion</key>
  <string>2</string>
  <key>CFBundleShortVersionString</key>
  <string>1.0</string>
  <key>LSUIElement</key>
  <false/>
</dict>
</plist>
PLIST

/usr/bin/codesign --force --deep --sign - "$app_dir" >/dev/null 2>&1 || true
/usr/bin/xattr -dr com.apple.quarantine "$app_dir" 2>/dev/null || true

render_plist org.investmentintelligence.weibo.archive.menubar.plist "$plist_path"

launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$plist_path"
launchctl enable "gui/$(id -u)/$label"
launchctl kickstart -k "gui/$(id -u)/$label"

echo "Installed and started menu bar app: $app_dir"
