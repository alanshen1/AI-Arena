#!/bin/bash
# Build Delegate.app.
#
#   ./build.sh               Development build next to the delegate folder. It runs that
#                            folder, so edits take effect on the next start. Quit the app
#                            before rebuilding.
#   ./build.sh --dist [DIR]  Self-contained build in DIR (default: <project>/dist). The
#                            service is copied into Contents/Resources/delegate, the binary
#                            runs on Apple silicon and Intel, and Delegate-<version>.zip is
#                            written next to the app. The app still needs python3 (3.9 or
#                            later, standard library only) on the machine it runs on.
#
# The signature is ad hoc in both modes: no Developer ID, no notarization.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
PROJECT="$(cd "$HERE/../../.." && pwd)"
PACKAGE="$PROJECT/delegate"

MODE=dev
OUT="$PROJECT"
if [ "${1:-}" = "--dist" ]; then
  MODE=dist
  OUT="${2:-$PROJECT/dist}"
  mkdir -p "$OUT"
  OUT="$(cd "$OUT" && pwd)"
  if [ "$OUT" = "$PROJECT" ]; then
    echo "--dist must not write into the project folder itself" >&2
    exit 2
  fi
elif [ $# -gt 0 ]; then
  echo "usage: build.sh [--dist [DIR]]" >&2
  exit 2
fi

VERSION="$(sed -n 's/^SPEC_VERSION = "\(.*\)"$/\1/p' "$PACKAGE/__init__.py")"
if [ -z "$VERSION" ]; then
  echo "cannot read SPEC_VERSION from $PACKAGE/__init__.py" >&2
  exit 1
fi

# The Intel slice needs macOS 13: the Command Line Tools ship the Swift back-deployment
# libraries for Apple silicon only, so an Intel build for macOS 11 or 12 does not link.
# Info.plist says the same in LSMinimumSystemVersionByArchitecture.
compile() {  # compile ARCH OUTPUT
  local min=11.0
  if [ "$1" = "x86_64" ]; then min=13.0; fi
  swiftc -swift-version 5 -O -target "$1-apple-macos$min" "$HERE/main.swift" -o "$2"
}

APP="$OUT/Delegate.app"
if [ "$MODE" = "dist" ]; then
  rm -rf "$APP"
fi
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"

if [ "$MODE" = "dist" ]; then
  WORK="$(mktemp -d)"
  trap 'rm -rf "$WORK"' EXIT
  compile arm64 "$WORK/Delegate-arm64"
  compile x86_64 "$WORK/Delegate-x86_64"
  lipo -create "$WORK/Delegate-arm64" "$WORK/Delegate-x86_64" -output "$APP/Contents/MacOS/Delegate"
  # Only what the service runs from: no tests, no build assets, no backups.
  DEST="$APP/Contents/Resources/delegate"
  mkdir -p "$DEST"
  cp "$PACKAGE"/*.py "$DEST/"
  cp -R "$PACKAGE/static" "$PACKAGE/schema" "$DEST/"
  find "$DEST" \( -name __pycache__ -o -name .DS_Store \) -prune -exec rm -rf {} +
else
  compile "$(uname -m)" "$APP/Contents/MacOS/Delegate"
fi

cp "$HERE/Info.plist" "$APP/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Set :CFBundleShortVersionString $VERSION" \
  -c "Set :CFBundleVersion $VERSION" "$APP/Contents/Info.plist"
cp "$HERE/../Delegate.icns" "$APP/Contents/Resources/Delegate.icns"
/usr/bin/xattr -cr "$APP"
/usr/bin/codesign --force -s - "$APP"
/usr/bin/codesign --verify --strict "$APP"

if [ "$MODE" = "dist" ]; then
  ZIP="$OUT/Delegate-$VERSION.zip"
  rm -f "$ZIP"
  /usr/bin/ditto -c -k --keepParent "$APP" "$ZIP"
  echo "$ZIP"
fi
echo "$APP"
