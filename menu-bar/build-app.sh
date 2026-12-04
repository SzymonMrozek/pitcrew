#!/usr/bin/env bash
# Builds Pitcrew.app, a menu bar agent without a Dock icon, into .build/ and prints its path.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
version="0.2.0"
app="$here/.build/Pitcrew.app"

swift build --package-path "$here" -c release --product pitcrew-menu-bar >&2
binary="$(swift build --package-path "$here" -c release --show-bin-path)/pitcrew-menu-bar"

rm -rf "$app"
mkdir -p "$app/Contents/MacOS"
cp "$binary" "$app/Contents/MacOS/pitcrew-menu-bar"
cat > "$app/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleExecutable</key><string>pitcrew-menu-bar</string>
  <key>CFBundleIdentifier</key><string>io.github.szymonmrozek.pitcrew.menu-bar</string>
  <key>CFBundleName</key><string>Pitcrew</string>
  <key>CFBundleDisplayName</key><string>Pitcrew</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>$version</string>
  <key>CFBundleVersion</key><string>$version</string>
  <key>LSMinimumSystemVersion</key><string>14.0</string>
  <key>LSUIElement</key><true/>
  <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
PLIST
codesign --force --sign - "$app" >&2
echo "$app"
