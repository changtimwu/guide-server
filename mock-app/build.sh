#!/usr/bin/env bash
# Build mock-app/build/MockTrader.app from MockTrader.swift.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
app="$here/build/MockTrader.app"
rm -rf "$app"
mkdir -p "$app/Contents/MacOS"
swiftc -O "$here/MockTrader.swift" -o "$app/Contents/MacOS/MockTrader"
cat > "$app/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>MockTrader</string>
  <key>CFBundleIdentifier</key><string>dev.example.mocktrader</string>
  <key>CFBundleExecutable</key><string>MockTrader</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>0.1</string>
  <key>NSHighResolutionCapable</key><true/>
</dict></plist>
PLIST
echo "$app"
