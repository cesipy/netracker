#!/usr/bin/env bash
# Builds the NetusageSSID helper app into $1 (default ~/Applications/NetusageSSID.app).
#
# macOS binds the Location Services grant to the app's bundle ID *and* path,
# so build it in place at its final location; a copied bundle reports
# "authorized" but still gets no SSID.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP="${1:-$HOME/Applications/NetusageSSID.app}"

mkdir -p "$APP/Contents/MacOS"
cp "$HERE/Info.plist" "$APP/Contents/Info.plist"
swiftc -O "$HERE/ssid.swift" -o "$APP/Contents/MacOS/ssid" \
    -framework CoreLocation -framework CoreWLAN
codesign --force --sign - "$APP"
echo "built $APP"
