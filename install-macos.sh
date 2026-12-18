#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="$HOME/.local/share/netusage"
BIN_DIR="$HOME/.local/bin"
PLIST_DEST="$HOME/Library/LaunchAgents/com.cedric.netusage.plist"

VENV_DIR="$INSTALL_DIR/venv"

mkdir -p "$INSTALL_DIR" "$BIN_DIR" "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"

cp "$SCRIPT_DIR/netusage.py" "$INSTALL_DIR/netusage.py"
chmod +x "$INSTALL_DIR/netusage.py"

# Pick a python3 that can actually build a working venv+pip. Some Homebrew
# Python installs end up with a mismatched libexpat that breaks pip/ensurepip;
# fall back to Apple's /usr/bin/python3 (Xcode CLT) if PATH's python3 is broken.
find_python() {
    for candidate in "$(command -v python3 2>/dev/null || true)" /usr/bin/python3; do
        [ -n "$candidate" ] && [ -x "$candidate" ] || continue
        if "$candidate" -c "import ensurepip, pyexpat" 2>/dev/null; then
            echo "$candidate"
            return 0
        fi
    done
    return 1
}

SYSTEM_PYTHON="$(find_python)" || {
    echo "No working python3 found (checked PATH and /usr/bin/python3)." >&2
    exit 1
}

# Isolated venv so psutil doesn't need a system-wide/--user pip install
# (avoids PEP 668 "externally managed environment" failures).
if [ ! -x "$VENV_DIR/bin/python3" ]; then
    "$SYSTEM_PYTHON" -m venv "$VENV_DIR"
fi
PYTHON_BIN="$VENV_DIR/bin/python3"
"$PYTHON_BIN" -m pip install -q --upgrade pip psutil

# Wrapper so the `netusage` command on PATH also runs through the venv,
# not whatever python3 happens to be first on PATH.
cat > "$BIN_DIR/netusage" << WRAPPER
#!/usr/bin/env bash
exec "$PYTHON_BIN" "$INSTALL_DIR/netusage.py" "\$@"
WRAPPER
chmod +x "$BIN_DIR/netusage"

# SSID helper app: macOS only reveals the Wi-Fi name to apps with Location
# Services access, which a CLI python can't get. Rebuild only when the
# sources change, and ask for the permission once (a dialog pops up).
SSID_APP="$HOME/Applications/NetusageSSID.app"
SSID_STAMP="$INSTALL_DIR/ssid-helper.sha"
SSID_SHA="$(cat "$SCRIPT_DIR/ssid-helper/ssid.swift" "$SCRIPT_DIR/ssid-helper/Info.plist" | shasum | cut -d' ' -f1)"
if command -v swiftc >/dev/null 2>&1; then
    if [ ! -d "$SSID_APP" ] || [ "$(cat "$SSID_STAMP" 2>/dev/null)" != "$SSID_SHA" ]; then
        "$SCRIPT_DIR/ssid-helper/build.sh" "$SSID_APP"
        echo "$SSID_SHA" > "$SSID_STAMP"
    fi
    echo "Requesting Location permission for NetusageSSID (click 'Allow' if asked)..."
    SSID_OUT="$(mktemp)"
    open -g -n -W --stdout "$SSID_OUT" --env NETUSAGE_SSID_TIMEOUT=120 "$SSID_APP" 2>/dev/null || true
    SSID="$(cat "$SSID_OUT")"
    rm -f "$SSID_OUT"
    echo "SSID helper reports: ${SSID:-<nothing - not on Wi-Fi or permission denied>}"
else
    echo "swiftc not found (install Xcode Command Line Tools); Wi-Fi names will show as unknown-wifi." >&2
fi

sed -e "s#__PYTHON_BIN__#$PYTHON_BIN#g" \
    -e "s#__SCRIPT_PATH__#$INSTALL_DIR/netusage.py#g" \
    -e "s#__HOME__#$HOME#g" \
    "$SCRIPT_DIR/com.cedric.netusage.plist" > "$PLIST_DEST"

launchctl unload "$PLIST_DEST" 2>/dev/null || true
launchctl load "$PLIST_DEST"

echo "netusage installed and started (launchd user agent, KeepAlive=true so it restarts on crash)."
echo
echo "Verify it's running:"
echo "  launchctl list | grep netusage        # should show a PID and last exit status 0"
echo "  tail -f $HOME/Library/Logs/netusage.log"
echo
echo "Query:  netusage report --days 7   (add $BIN_DIR to PATH if 'netusage' isn't found)"
echo "Uninstall: launchctl unload $PLIST_DEST && rm $PLIST_DEST"
