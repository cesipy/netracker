#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="$HOME/.local/share/netusage"
BIN_DIR="$HOME/.local/bin"
UNIT_DIR="$HOME/.config/systemd/user"

VENV_DIR="$INSTALL_DIR/venv"

mkdir -p "$INSTALL_DIR" "$BIN_DIR" "$UNIT_DIR"

cp "$SCRIPT_DIR/netusage.py" "$INSTALL_DIR/netusage.py"
chmod +x "$INSTALL_DIR/netusage.py"

# Isolated venv so psutil doesn't need a system-wide/--user pip install
# (avoids PEP 668 "externally managed environment" failures). A failed venv
# creation can leave bin/python3 behind without pip, so validate both before
# reusing it and rebuild incomplete environments.
if [ ! -x "$VENV_DIR/bin/python3" ] || \
   ! "$VENV_DIR/bin/python3" -m pip --version >/dev/null 2>&1; then
    if [ -e "$VENV_DIR" ]; then
        echo "Repairing incomplete Python virtual environment..."
    fi
    if ! python3 -m venv --clear "$VENV_DIR"; then
        echo >&2
        echo "Could not create the Python virtual environment." >&2
        echo "On Ubuntu/Debian, install venv support and run this installer again:" >&2
        echo "  sudo apt install python3-venv" >&2
        exit 1
    fi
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

sed -e "s#__PYTHON_BIN__#$PYTHON_BIN#g" \
    -e "s#__SCRIPT_PATH__#$INSTALL_DIR/netusage.py#g" \
    "$SCRIPT_DIR/netusage.service" > "$UNIT_DIR/netusage.service"

sed -e "s#__PYTHON_BIN__#$PYTHON_BIN#g" \
    -e "s#__SCRIPT_PATH__#$INSTALL_DIR/netusage.py#g" \
    "$SCRIPT_DIR/netusage-prune.service" > "$UNIT_DIR/netusage-prune.service"

cp "$SCRIPT_DIR/netusage-prune.timer" "$UNIT_DIR/netusage-prune.timer"

systemctl --user daemon-reload
systemctl --user enable --now netusage.service
systemctl --user enable --now netusage-prune.timer

echo "netusage installed and started (systemd user unit, Restart=on-failure)."
echo
echo "IMPORTANT: run 'loginctl enable-linger $USER' so this keeps running after you log out."
echo
echo "Verify it's running:"
echo "  systemctl --user status netusage.service   # should say 'active (running)'"
echo "  systemctl --user is-active netusage.service"
echo "  journalctl --user -u netusage.service -f"
echo
echo "Query:  netusage report --days 7   (add $BIN_DIR to PATH if 'netusage' isn't found)"
echo "Uninstall: systemctl --user disable --now netusage.service netusage-prune.timer && rm $UNIT_DIR/netusage.service $UNIT_DIR/netusage-prune.service $UNIT_DIR/netusage-prune.timer"
