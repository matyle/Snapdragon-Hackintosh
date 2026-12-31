#!/bin/bash
# SPDX-License-Identifier: MIT
# Build and install the native SwiftUI menu bar & window updater (/Applications/X1EUpdater.app)
# plus the standalone CLI (/usr/local/bin/x1e-ota -> /usr/local/share/x1e-ota/...) on Yoga macOS.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../../.." && pwd)"
BUILD_DIR="$(mktemp -d "${TMPDIR:-/tmp}/x1e-updater-gui.XXXXXX")"
trap 'rm -rf "$BUILD_DIR"' EXIT

if ! command -v swiftc >/dev/null 2>&1; then
  echo "ERROR: swiftc not found (install Xcode Command Line Tools first: xcode-select --install)" >&2
  exit 1
fi

APP_BUNDLE="$BUILD_DIR/X1EUpdater.app"
mkdir -p "$APP_BUNDLE/Contents/MacOS" "$APP_BUNDLE/Contents/Resources"

cat > "$APP_BUNDLE/Contents/Info.plist" << 'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleExecutable</key>
    <string>X1EUpdater</string>
    <key>CFBundleIdentifier</key>
    <string>org.x1e.updater.gui</string>
    <key>CFBundleName</key>
    <string>X1EUpdater</string>
    <key>CFBundleDisplayName</key>
    <string>X1E 系统更新</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleShortVersionString</key>
    <string>1.0.0</string>
    <key>CFBundleVersion</key>
    <string>1</string>
    <key>LSMinimumSystemVersion</key>
    <string>14.0</string>
    <key>LSUIElement</key>
    <true/>
    <key>NSHighResolutionCapable</key>
    <true/>
</dict>
</plist>
EOF

echo "[1/3] Compiling X1EUpdater.app (SwiftUI native ARM64)..."
swiftc -O -parse-as-library \
  -framework AppKit \
  -framework SwiftUI \
  -framework UserNotifications \
  "$HERE/X1EUpdater.swift" \
  -o "$APP_BUNDLE/Contents/MacOS/X1EUpdater"
codesign --force --deep --sign - "$APP_BUNDLE"

echo "[2/3] Installing standalone x1e-ota CLI into /usr/local/share/x1e-ota and /usr/local/bin/x1e-ota..."
sudo mkdir -p /usr/local/share/x1e-ota/tools/wifi-updater /usr/local/share/x1e-ota/config /usr/local/bin
sudo cp -f "$ROOT/tools/update.py" "$ROOT/tools/check-bootargs-len.py" /usr/local/share/x1e-ota/tools/
sudo cp -f \
  "$ROOT/tools/wifi-updater/remote_ota.py" \
  "$ROOT/tools/wifi-updater/x1e_isc_ota.py" \
  "$ROOT/tools/wifi-updater/x1e_ota_sign.py" \
  "$ROOT/tools/wifi-updater/publish_release.py" \
  /usr/local/share/x1e-ota/tools/wifi-updater/
if [ -f "$ROOT/config/unixnu.toml" ]; then
  sudo cp -f "$ROOT/config/unixnu.toml" /usr/local/share/x1e-ota/config/unixnu.toml
fi
sudo chmod 0755 /usr/local/share/x1e-ota/tools/wifi-updater/remote_ota.py
sudo ln -sf /usr/local/share/x1e-ota/tools/wifi-updater/remote_ota.py /usr/local/bin/x1e-ota

echo "[3/3] Installing /Applications/X1EUpdater.app..."
sudo rm -rf /Applications/X1EUpdater.app
sudo cp -R "$APP_BUNDLE" /Applications/X1EUpdater.app

pkill -f "/Applications/X1EUpdater.app" 2>/dev/null || true
open /Applications/X1EUpdater.app
echo "Installed /Applications/X1EUpdater.app and /usr/local/bin/x1e-ota."
