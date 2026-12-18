# netusage

Per-network (SSID) upload/download tracker. Runs continuously as a
background service (auto-restarts on crash, starts at login), logs deltas
to SQLite (`~/.netusage/netusage.db`).

Wired connections are labeled `ethernet`, except a USB/Lightning-tethered
iPhone or iPad, which gets its own label (e.g. `iphone-usb-tether`) instead
of being lumped in with real Ethernet — it's cellular data on a wire, with
a very different cost/quota profile, so it's worth tracking separately.

## Install
- macOS: `./install-macos.sh` (launchd user agent, `KeepAlive=true` + `RunAtLoad=true`)
- Ubuntu: `./install-linux.sh`, then `loginctl enable-linger $USER` so it
  survives logout (systemd user unit, `Restart=on-failure` + daily prune timer)

Both installers create an isolated venv at `~/.local/share/netusage/venv`
for `psutil` (no system-wide pip install) and put a `netusage` wrapper on
`~/.local/bin` that runs through that same venv.

## Verify it's running
- macOS: `launchctl list | grep netusage` (shows PID + last exit code), or
  `tail -f ~/Library/Logs/netusage.log`
- Ubuntu: `systemctl --user status netusage.service`, or
  `journalctl --user -u netusage.service -f`
- Either OS, functionally: `netusage report --days 1` should show non-zero
  data within a minute or two of install.

Confirmed working end-to-end on macOS (Sequoia, Apple Silicon): after
`./install-macos.sh`, `launchctl list | grep netusage` showed a running PID
with exit status 0, and `netusage report --days 1` showed real bytes within
one poll cycle (~20s). Also confirmed live: with an iPhone tethered over
Lightning/USB (Personal Hotspot), traffic was correctly logged as
`iphone-usb-tether`, not `ethernet` — this needed a fix beyond just
checking `psutil`'s `isup` flag, since macOS reports `isup=True` on empty
Thunderbolt "Ethernet Adapter" ports even with nothing plugged in; the
detection now also requires an assigned IPv4 address.

**Known gotcha (macOS Wi-Fi names):** since macOS 14.4 the SSID is only
visible to apps with Location Services access. Command-line tools get
"not associated" (`networksetup -getairportnetwork`) or `<redacted>`
(`ipconfig getsummary`), and a CLI Python can't be granted Location
access. So `install-macos.sh` builds a tiny helper app,
`~/Applications/NetusageSSID.app` (source in `ssid-helper/`, needs
`swiftc` from the Xcode Command Line Tools), and asks for the permission
once. Click **Allow**. The logger starts it via `open` on every poll; it
has to go through LaunchServices, because when executed directly macOS
attributes it to the calling process and still redacts the SSID. The grant
is tied to the app's path, so don't move the bundle. Without the helper,
Wi-Fi traffic is logged as `unknown-wifi`. If you clicked "Don't Allow",
re-enable NetusageSSID under System Settings → Privacy & Security →
Location Services.

**Known gotcha (macOS + Homebrew Python):** if `install-macos.sh` fails with
`No module named pip` after venv creation, your Homebrew Python has a
mismatched `libexpat` that breaks `ensurepip` — a pre-existing Homebrew
issue, unrelated to this script. The installer already falls back to
Apple's `/usr/bin/python3` automatically in this case; you don't need to
do anything (this is exactly what happened during testing above).

## Query
- `netusage report --days 7` — totals per network, last 7 days (rolling window)
- `netusage report --month current` — totals for the current calendar month
- `netusage report --month 2026-06` — totals for a specific past month
- `netusage report --days 7 --by day` — daily breakdown instead of one total
- `netusage report --by month` — all history, broken down per calendar month
- `netusage list-networks` — every SSID seen, first/last seen, totals
- `netusage stats --days 30` — busiest day/network, daily average, offline days
- `netusage stats --month current` — same stats scoped to this calendar month

`--days N` is a rolling window (the last N days ending today); `--month`
is a calendar month. For the current month the range stops at today, so
daily-average and offline-day counts don't include days that haven't
happened yet. `--days` and `--month` can't be combined.

## Uninstall
- macOS: `launchctl unload ~/Library/LaunchAgents/com.cedric.netusage.plist && rm ~/Library/LaunchAgents/com.cedric.netusage.plist`
- Linux: `systemctl --user disable --now netusage.service netusage-prune.timer`


## Todos
- [ ] rename to netracker
- [x] bug that a wifi is called "unknown"
