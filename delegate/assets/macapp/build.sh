#!/bin/bash
# Build Delegate.app next to the delegate folder. Quit the app before rebuilding.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
APP="$(cd "$HERE/../../.." && pwd)/Delegate.app"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
swiftc -swift-version 5 -O -target "$(uname -m)-apple-macos11.0" \
  "$HERE/main.swift" -o "$APP/Contents/MacOS/Delegate"
cp "$HERE/Info.plist" "$APP/Contents/Info.plist"
cp "$HERE/../Delegate.icns" "$APP/Contents/Resources/Delegate.icns"
/usr/bin/xattr -cr "$APP"
/usr/bin/codesign --force -s - "$APP"
echo "$APP"
