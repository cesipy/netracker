#!/usr/bin/env python3
"""netusage - per-network (SSID) upload/download usage tracker.

Single-file CLI + background logger. See README.md for install/usage.
"""
import argparse
import os
import platform
import socket
import subprocess
import sqlite3
import sys
import tempfile
import time
from datetime import date, datetime, timedelta

import psutil

# --- Config ----------------------------------------------------------------

DB_PATH = os.path.expanduser("~/.netusage/netusage.db")
POLL_INTERVAL_SECONDS = 20
DEFAULT_KEEP_DAYS = 35
WIFI_IFACE_MACOS_FALLBACK = "en0"

# Interface name prefixes that are never a real wired/WiFi uplink (VPN
# tunnels, container bridges, AirDrop, etc). Used to avoid mislabeling a
# virtual interface as "ethernet" just because it happens to be up.
_IGNORED_IFACE_PREFIXES = (
    "lo", "utun", "awdl", "llw", "bridge", "p2p", "gif", "stf", "ap1",
    "docker", "veth", "br-", "virbr", "tun", "tap", "vmnet", "ppp",
)

# --- Network detection -------------------------------------------------------

_macos_hardware_ports_cache = None


def _macos_hardware_ports():
    """Map device name -> hardware port name, e.g. {'en0': 'Wi-Fi', 'en8': 'iPhone USB'}."""
    global _macos_hardware_ports_cache
    if _macos_hardware_ports_cache is not None:
        return _macos_hardware_ports_cache
    ports = {}
    try:
        out = subprocess.run(
            ["networksetup", "-listallhardwareports"],
            capture_output=True, text=True, timeout=5,
        ).stdout
        port_name = None
        for line in out.splitlines():
            if line.startswith("Hardware Port:"):
                port_name = line.split(":", 1)[1].strip()
            elif line.startswith("Device:") and port_name:
                ports[line.split(":", 1)[1].strip()] = port_name
                port_name = None
    except (subprocess.SubprocessError, OSError):
        pass
    _macos_hardware_ports_cache = ports
    return ports


def _macos_wifi_device(hardware_ports):
    for device, port_name in hardware_ports.items():
        if port_name == "Wi-Fi":
            return device
    return WIFI_IFACE_MACOS_FALLBACK


SSID_HELPER_APP = os.path.expanduser("~/Applications/NetusageSSID.app")
SSID_HELPER_BACKOFF_SECONDS = 3600
_ssid_helper_disabled_until = 0.0


def _macos_ssid_via_helper():
    """Ask the NetusageSSID helper app (see ssid-helper/) for the SSID.

    Since macOS 14.4 the SSID is only visible to processes with Location
    Services access, which a plain CLI Python can't get. The helper is a tiny
    app bundle that can. It must be started through LaunchServices (`open`):
    executed directly, macOS attributes it to the calling process and
    redacts the SSID even though the app itself is authorized.
    """
    global _ssid_helper_disabled_until
    if not os.path.isdir(SSID_HELPER_APP) or time.time() < _ssid_helper_disabled_until:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        out_path = os.path.join(tmp, "out")
        err_path = os.path.join(tmp, "err")
        try:
            subprocess.run(
                ["open", "-g", "-n", "-W", "--stdout", out_path,
                 "--stderr", err_path, SSID_HELPER_APP],
                capture_output=True, timeout=30,
            )
            with open(out_path) as f:
                ssid = f.read().strip()
            with open(err_path) as f:
                err = f.read().strip()
        except (subprocess.SubprocessError, OSError):
            return None
    if err in ("location access denied", "timeout"):
        # No permission (yet): don't stall every poll waiting on the helper.
        print(f"netusage: SSID helper: {err}; retrying in "
              f"{SSID_HELPER_BACKOFF_SECONDS // 60} min", file=sys.stderr, flush=True)
        _ssid_helper_disabled_until = time.time() + SSID_HELPER_BACKOFF_SECONDS
    return ssid or None


def _macos_ssid(wifi_device):
    ssid = _macos_ssid_via_helper()
    if ssid:
        return ssid
    # Fallback without the helper. networksetup -getairportnetwork misreports
    # "not associated" for CLI callers on recent macOS; ipconfig getsummary at
    # least reports the SSID on systems where it isn't redacted.
    try:
        out = subprocess.run(
            ["ipconfig", "getsummary", wifi_device],
            capture_output=True, text=True, timeout=5,
        ).stdout
    except (subprocess.SubprocessError, OSError):
        return None
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("SSID :"):
            ssid = line.split(":", 1)[1].strip()
            # macOS redacts the SSID for processes without Location access:
            # connected to Wi-Fi, but we can't tell which network.
            if ssid == "<redacted>":
                return "unknown-wifi"
            return ssid or None
    return None


def _linux_ssid():
    try:
        out = subprocess.run(
            ["nmcli", "-t", "-f", "active,ssid", "dev", "wifi"],
            capture_output=True, text=True, timeout=5,
        ).stdout
    except (subprocess.SubprocessError, OSError):
        return None
    for line in out.splitlines():
        if line.startswith("yes:"):
            ssid = line.split(":", 1)[1].strip()
            return ssid or None
    return None


def _wired_network_label(wifi_device, hardware_ports):
    """Best-effort label for the active non-WiFi interface, or None if none is up."""
    try:
        stats = psutil.net_if_stats()
        addrs = psutil.net_if_addrs()
    except Exception:
        return None
    for name, st in stats.items():
        if not st.isup or name == wifi_device:
            continue
        lname = name.lower()
        if lname.startswith("wl") or any(lname.startswith(p) for p in _IGNORED_IFACE_PREFIXES):
            continue
        # `isup` alone isn't enough: macOS registers phantom "Ethernet Adapter"
        # interfaces for empty Thunderbolt ports that report isup=True with
        # nothing plugged in. Require an assigned IPv4 address too.
        if not any(a.family == socket.AF_INET for a in addrs.get(name, [])):
            continue
        port_name = hardware_ports.get(name, "")
        # USB-tethered phone: real cellular data over a wire, not a LAN -
        # keep it distinct from "ethernet" (different cost/quota profile).
        if "iphone" in port_name.lower() or "ipad" in port_name.lower():
            return port_name.lower().replace(" ", "-") + "-tether"
        return "ethernet"
    return None


def get_current_network():
    """Return the SSID, a wired-interface label ('ethernet' or e.g.
    'iphone-usb-tether'), or 'unknown'."""
    system = platform.system()
    wifi_device = None
    hardware_ports = {}
    ssid = None
    if system == "Darwin":
        hardware_ports = _macos_hardware_ports()
        wifi_device = _macos_wifi_device(hardware_ports)
        ssid = _macos_ssid(wifi_device)
    elif system == "Linux":
        ssid = _linux_ssid()
    if ssid:
        return ssid
    wired = _wired_network_label(wifi_device, hardware_ports)
    if wired:
        return wired
    return "unknown"


# --- Storage -----------------------------------------------------------------

def get_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS samples (
            ts INTEGER NOT NULL,
            network TEXT NOT NULL,
            bytes_sent INTEGER NOT NULL,
            bytes_recv INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples(ts);
        CREATE INDEX IF NOT EXISTS idx_samples_network ON samples(network);

        CREATE TABLE IF NOT EXISTS daily_totals (
            date TEXT NOT NULL,
            network TEXT NOT NULL,
            bytes_sent INTEGER NOT NULL,
            bytes_recv INTEGER NOT NULL,
            PRIMARY KEY (date, network)
        );
    """)
    conn.commit()
    return conn


def insert_sample(conn, ts, network, sent, recv):
    conn.execute(
        "INSERT INTO samples (ts, network, bytes_sent, bytes_recv) VALUES (?, ?, ?, ?)",
        (ts, network, sent, recv),
    )
    conn.commit()


# --- Formatting ----------------------------------------------------------

def human_bytes(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024.0:
            return f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} PB"


# --- Query helpers -------------------------------------------------------

def _date_range(days):
    """Return (start, end) ISO date strings for the last `days` days, or
    (None, None) meaning 'all data'."""
    if days is None:
        return None, None
    end = date.today()
    start = end - timedelta(days=days - 1)
    return start.isoformat(), end.isoformat()


def _month_range(spec):
    """Resolve a --month spec to (start_iso, end_iso, num_days, label).

    `spec` is 'YYYY-MM', or 'current'/'this' for the ongoing calendar month.
    For an ongoing month the range stops at today (so daily averages and
    offline-day counts don't include days that haven't happened yet); for a
    past month it spans the whole month.
    """
    today = date.today()
    if spec in ("current", "this"):
        year, month = today.year, today.month
    else:
        try:
            year_s, month_s = spec.split("-")
            year, month = int(year_s), int(month_s)
            if not 1 <= month <= 12:
                raise ValueError
        except ValueError:
            raise SystemExit(
                f"netusage: invalid --month '{spec}'; expected YYYY-MM or 'current'")
    start = date(year, month, 1)
    next_month = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    last = next_month - timedelta(days=1)
    end = min(last, today) if start <= today else start
    num_days = (end - start).days + 1
    return start.isoformat(), end.isoformat(), num_days, start.strftime("%Y-%m")


def _resolve_selection(args):
    """Turn --month / --days into (start, end, num_days, label).

    start/end are None for 'all data'. --month wins over --days if both given.
    """
    month = getattr(args, "month", None)
    if month:
        return _month_range(month)
    days = getattr(args, "days", None)
    if days is not None:
        start, end = _date_range(days)
        return start, end, days, f"last {days} days"
    return None, None, None, "all data"


def _combined_rows(conn, start, end, network=None):
    """Sum bytes per (date, network) across both samples and daily_totals.

    A given date lives entirely in one table or the other (prune moves a
    whole day at a time), so summing across both is safe and never
    double-counts.
    """
    query = """
        SELECT date, network, SUM(bytes_sent) AS bytes_sent, SUM(bytes_recv) AS bytes_recv
        FROM (
            SELECT date(ts, 'unixepoch', 'localtime') AS date, network, bytes_sent, bytes_recv
            FROM samples
            UNION ALL
            SELECT date, network, bytes_sent, bytes_recv
            FROM daily_totals
        )
        WHERE 1=1
    """
    params = []
    if start is not None:
        query += " AND date BETWEEN ? AND ?"
        params += [start, end]
    if network is not None:
        query += " AND network = ?"
        params.append(network)
    query += " GROUP BY date, network ORDER BY date"
    return conn.execute(query, params).fetchall()


# --- Commands --------------------------------------------------------------

def cmd_log(args):
    conn = get_db()
    print(f"netusage: logging started, polling every {POLL_INTERVAL_SECONDS}s, "
          f"db at {DB_PATH}", flush=True)
    prev = psutil.net_io_counters()
    prev_network = get_current_network()
    last_prune_day = None
    while True:
        time.sleep(POLL_INTERVAL_SECONDS)
        try:
            cur = psutil.net_io_counters()
            sent_delta = cur.bytes_sent - prev.bytes_sent
            recv_delta = cur.bytes_recv - prev.bytes_recv
            if sent_delta < 0 or recv_delta < 0:
                # Counter reset (interface reset / reboot / sleep-wake):
                # skip this delta, start fresh from the new baseline.
                sent_delta = 0
                recv_delta = 0
            if sent_delta or recv_delta:
                insert_sample(conn, int(time.time()), prev_network, sent_delta, recv_delta)
            prev = cur
            prev_network = get_current_network()

            # macOS has no separate daily prune timer (see install-macos.sh),
            # so the logger nudges it once a day itself.
            now = datetime.now()
            if platform.system() == "Darwin" and now.hour == 3 and last_prune_day != now.date():
                cmd_prune(argparse.Namespace(keep_days=DEFAULT_KEEP_DAYS))
                last_prune_day = now.date()
        except Exception as exc:
            print(f"netusage: error during sample: {exc}", file=sys.stderr, flush=True)


def cmd_report(args):
    conn = get_db()
    start, end, _num_days, label = _resolve_selection(args)
    rows = _combined_rows(conn, start, end, args.network)
    if not rows:
        print(f"No data ({label}).")
        return

    if args.by == "day":
        print(f"{'Date':<12} {'Network':<20} {'Sent':>10} {'Recv':>10}")
        for r in rows:
            print(f"{r['date']:<12} {r['network']:<20} "
                  f"{human_bytes(r['bytes_sent']):>10} {human_bytes(r['bytes_recv']):>10}")
        return

    if args.by == "month":
        agg = {}
        for r in rows:
            key = (r["date"][:7], r["network"])
            s, rv = agg.get(key, (0, 0))
            agg[key] = (s + r["bytes_sent"], rv + r["bytes_recv"])
        print(f"{'Month':<9} {'Network':<20} {'Sent':>10} {'Recv':>10}")
        for (month, net), (s, rv) in sorted(agg.items()):
            print(f"{month:<9} {net:<20} {human_bytes(s):>10} {human_bytes(rv):>10}")
        return

    totals = {}
    for r in rows:
        s, rv = totals.get(r["network"], (0, 0))
        totals[r["network"]] = (s + r["bytes_sent"], rv + r["bytes_recv"])

    print(f"{'Network':<20} {'Sent':>10} {'Recv':>10}")
    grand_sent = grand_recv = 0
    for net, (s, rv) in sorted(totals.items(), key=lambda kv: -(kv[1][0] + kv[1][1])):
        print(f"{net:<20} {human_bytes(s):>10} {human_bytes(rv):>10}")
        grand_sent += s
        grand_recv += rv
    print("-" * 44)
    print(f"{'TOTAL':<20} {human_bytes(grand_sent):>10} {human_bytes(grand_recv):>10}")


def cmd_list_networks(args):
    conn = get_db()
    rows = conn.execute("""
        SELECT network, MIN(date) AS first_seen, MAX(date) AS last_seen,
               SUM(bytes_sent) AS bytes_sent, SUM(bytes_recv) AS bytes_recv
        FROM (
            SELECT date(ts, 'unixepoch', 'localtime') AS date, network, bytes_sent, bytes_recv
            FROM samples
            UNION ALL
            SELECT date, network, bytes_sent, bytes_recv
            FROM daily_totals
        )
        GROUP BY network
        ORDER BY (bytes_sent + bytes_recv) DESC
    """).fetchall()
    if not rows:
        print("No data.")
        return
    print(f"{'Network':<20} {'First seen':<12} {'Last seen':<12} {'Total':>10}")
    for r in rows:
        total = r["bytes_sent"] + r["bytes_recv"]
        print(f"{r['network']:<20} {r['first_seen']:<12} {r['last_seen']:<12} {human_bytes(total):>10}")


def cmd_stats(args):
    conn = get_db()
    start, end, num_days, label = _resolve_selection(args)
    rows = _combined_rows(conn, start, end)
    print(f"Stats for {label} ({start} to {end}):")
    if not rows:
        print("No data.")
        return

    per_day = {}
    per_network = {}
    for r in rows:
        total = r["bytes_sent"] + r["bytes_recv"]
        per_day[r["date"]] = per_day.get(r["date"], 0) + total
        per_network[r["network"]] = per_network.get(r["network"], 0) + total

    total = sum(per_network.values())
    busiest_day = max(per_day.items(), key=lambda kv: kv[1])
    busiest_network = max(per_network.items(), key=lambda kv: kv[1])
    start_d, end_d = date.fromisoformat(start), date.fromisoformat(end)
    span = (end_d - start_d).days + 1
    all_dates = {(start_d + timedelta(days=i)).isoformat() for i in range(span)}
    zero_days = len(all_dates - per_day.keys())

    print(f"Total usage:      {human_bytes(total)}")
    print(f"Daily average:    {human_bytes(total / num_days)}")
    print(f"Busiest day:      {busiest_day[0]} ({human_bytes(busiest_day[1])})")
    print(f"Busiest network:  {busiest_network[0]} ({human_bytes(busiest_network[1])}, "
          f"{busiest_network[1] / total * 100:.1f}% of total)")
    print(f"Offline days:     {zero_days} / {num_days}")


def cmd_prune(args):
    conn = get_db()
    cutoff_date = (date.today() - timedelta(days=args.keep_days)).isoformat()
    rows = conn.execute("""
        SELECT date(ts, 'unixepoch', 'localtime') AS date, network,
               SUM(bytes_sent) AS bytes_sent, SUM(bytes_recv) AS bytes_recv
        FROM samples
        WHERE date(ts, 'unixepoch', 'localtime') < ?
        GROUP BY date, network
    """, (cutoff_date,)).fetchall()

    with conn:
        for r in rows:
            conn.execute("""
                INSERT INTO daily_totals (date, network, bytes_sent, bytes_recv)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(date, network) DO UPDATE SET
                    bytes_sent = bytes_sent + excluded.bytes_sent,
                    bytes_recv = bytes_recv + excluded.bytes_recv
            """, (r["date"], r["network"], r["bytes_sent"], r["bytes_recv"]))
        conn.execute(
            "DELETE FROM samples WHERE date(ts, 'unixepoch', 'localtime') < ?",
            (cutoff_date,),
        )
    print(f"netusage: pruned {len(rows)} day/network group(s) older than {cutoff_date} "
          f"into daily_totals.")


# --- CLI ---------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(prog="netusage", description="Per-network usage tracker")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("log", help="Run the logging loop (used by the service, not by hand)")

    p_report = sub.add_parser("report", help="Show usage totals")
    p_report_when = p_report.add_mutually_exclusive_group()
    p_report_when.add_argument("--days", type=int, default=None,
                               help="Only include the last N days (default: all data)")
    p_report_when.add_argument("--month", type=str, default=None,
                               help="Only include a calendar month: YYYY-MM, or 'current'")
    p_report.add_argument("--network", type=str, default=None,
                           help="Filter to a single network")
    p_report.add_argument("--by", choices=["day", "month"], default=None,
                           help="Break the report down by day or by calendar month")

    sub.add_parser("list-networks", help="List every network seen, with totals")

    p_stats = sub.add_parser("stats", help="Summary stats: busiest day/network, averages")
    p_stats.add_argument("--days", type=int, default=30,
                          help="Rolling window of the last N days (default: 30)")
    p_stats.add_argument("--month", type=str, default=None,
                          help="A calendar month instead of a rolling window: YYYY-MM, or 'current'")

    p_prune = sub.add_parser("prune", help="Roll old samples into daily_totals")
    p_prune.add_argument("--keep-days", type=int, default=DEFAULT_KEEP_DAYS)

    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()
    commands = {
        "log": cmd_log,
        "report": cmd_report,
        "list-networks": cmd_list_networks,
        "stats": cmd_stats,
        "prune": cmd_prune,
    }
    commands[args.command](args)


if __name__ == "__main__":
    main()
