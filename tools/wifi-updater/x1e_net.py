#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
# Adapted from yzddmr6/onepluspad-2pro-macos boot/installer/erhai-net (BSD-2-Clause-Patent)
# for Lenovo Yoga Slim 7x (83ED / WCN7850 ath12k + USB Ethernet) RAM Updater environment.
"""Wi-Fi and network manager for the X1E RAM Updater environment.

Commands:
  x1e_net.py scan                  JSON array of scanned Wi-Fi networks (ssid, signal 0-4, dbm, secure)
  x1e_net.py connect SSID [PSK]    Associate via wpa_supplicant, run udhcpc, and verify UTC clock
  x1e_net.py status                JSON status object (online, iface, kind, state, ssid, ip)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Tuple

MIN_SANE_UTC_EPOCH = 1767225600  # 2026-01-01T00:00:00Z floor (never trust plaintext HTTP Date)

CTRL_DIR = Path("/run/wpa_supplicant")
CONF_PATH = Path("/run/x1e-updater/wpa_supplicant.conf")
UDHCPC_SCRIPT = Path("/etc/udhcpc.script")


def find_wifi_interface() -> Optional[str]:
    net_root = Path("/sys/class/net")
    if not net_root.is_dir():
        return None
    for path in sorted(net_root.iterdir()):
        if (path / "wireless").is_dir() or (path / "phy80211").exists():
            return path.name
    return None


def find_wired_interfaces() -> List[str]:
    net_root = Path("/sys/class/net")
    if not net_root.is_dir():
        return []
    out: List[str] = []
    for path in sorted(net_root.iterdir()):
        if path.name == "lo":
            continue
        if (path / "wireless").is_dir() or (path / "phy80211").exists():
            continue
        out.append(path.name)
    return out


def ipv4_of(ifname: str) -> Optional[str]:
    if shutil.which("ip") is None:
        return None
    res = subprocess.run(
        ["ip", "-4", "-o", "addr", "show", "dev", ifname],
        capture_output=True,
        text=True,
        check=False,
    )
    m = re.search(r"\binet\s+(\d+\.\d+\.\d+\.\d+)/", res.stdout)
    return m.group(1) if m else None


def bring_up_wired_dhcp() -> Optional[Tuple[str, str]]:
    """Try automatic DHCP on any plugged-in USB-C Ethernet / USB tethering adapter."""
    for ifname in find_wired_interfaces():
        subprocess.run(["ip", "link", "set", ifname, "up"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ip_now = ipv4_of(ifname)
        if ip_now:
            return ifname, ip_now
        carrier = Path(f"/sys/class/net/{ifname}/carrier")
        try:
            if carrier.is_file() and carrier.read_text().strip() != "1":
                continue
        except OSError:
            pass
        if shutil.which("udhcpc"):
            cmd = ["udhcpc", "-i", ifname, "-n", "-q", "-f", "-t", "3", "-T", "2"]
            if UDHCPC_SCRIPT.is_file():
                cmd += ["-s", str(UDHCPC_SCRIPT)]
            subprocess.run(cmd, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            ip_now = ipv4_of(ifname)
            if ip_now:
                sync_clock_http()
                return ifname, ip_now
    return None


class Supplicant:
    def __init__(self, ifname: str):
        self.ifname = ifname
        CTRL_DIR.mkdir(parents=True, exist_ok=True)
        if not (CTRL_DIR / ifname).exists():
            CONF_PATH.parent.mkdir(parents=True, exist_ok=True)
            CONF_PATH.write_text(f"ctrl_interface={CTRL_DIR}\nupdate_config=0\n", encoding="utf-8")
            subprocess.run(["ip", "link", "set", ifname, "up"], check=True)
            subprocess.run(
                ["wpa_supplicant", "-B", "-i", ifname, "-c", str(CONF_PATH), "-P", "/run/wpa_supplicant.pid"],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            for _ in range(60):
                if (CTRL_DIR / ifname).exists():
                    break
                time.sleep(0.1)
        if not (CTRL_DIR / ifname).exists():
            raise RuntimeError(f"wpa_supplicant control socket did not appear for {ifname}")
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.sock.bind(f"\0x1e-net-{os.getpid()}-{int(time.monotonic()*1000)}")
        self.sock.connect(str(CTRL_DIR / ifname))
        self.sock.settimeout(10.0)

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    def request(self, command: str) -> str:
        self.sock.send(command.encode("utf-8"))
        while True:
            reply = self.sock.recv(65536).decode("utf-8", errors="replace")
            if not reply.startswith("<"):
                return reply.strip()

    def event(self) -> Optional[str]:
        try:
            while True:
                reply = self.sock.recv(65536).decode("utf-8", errors="replace")
                if reply.startswith("<"):
                    return reply.split(">", 1)[1]
        except (TimeoutError, socket.timeout):
            return None

    def status_dict(self) -> Dict[str, str]:
        return dict(
            line.split("=", 1) for line in self.request("STATUS").splitlines() if "=" in line
        )


def unescape_ssid(ssid: str) -> str:
    raw = re.sub(
        rb"\\(x[0-9a-fA-F]{2}|.)",
        lambda m: (
            bytes([int(m.group(1)[1:], 16)])
            if m.group(1)[:1] == b"x"
            else {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"e": b"\x1b"}.get(m.group(1), m.group(1))
        ),
        ssid.encode("utf-8", errors="surrogateescape"),
    )
    return raw.decode("utf-8", errors="replace")


def signal_bars(dbm: int) -> int:
    return 0 if dbm <= -90 else 1 if dbm <= -80 else 2 if dbm <= -70 else 3 if dbm <= -60 else 4


def scan_networks() -> List[dict]:
    ifname = find_wifi_interface()
    if not ifname:
        raise RuntimeError("No Wi-Fi interface detected (WCN7850 ath12k not ready)")
    wpa = Supplicant(ifname)
    try:
        wpa.request("ATTACH")
        if wpa.request("SCAN") not in ("OK", "FAIL-BUSY"):
            raise RuntimeError("Wi-Fi scan command refused")
        deadline = time.monotonic() + 12.0
        wpa.sock.settimeout(2.0)
        while time.monotonic() < deadline:
            ev = wpa.event()
            if ev and ev.startswith("CTRL-EVENT-SCAN-RESULTS"):
                break
        best: Dict[str, Tuple[int, bool]] = {}
        for line in wpa.request("SCAN_RESULTS").splitlines()[1:]:
            fields = line.split("\t")
            if len(fields) < 5 or not fields[4]:
                continue
            ssid = unescape_ssid(fields[4]).strip()
            if not ssid or ssid.startswith("\x00"):
                continue
            try:
                level = int(fields[2])
            except ValueError:
                level = -85
            flags = fields[3]
            secure = any(k in flags for k in ("WPA", "WEP", "SAE", "RSN"))
            if ssid not in best or level > best[ssid][0]:
                best[ssid] = (level, secure)
        return [
            {"ssid": ssid, "dbm": level, "signal": signal_bars(level), "secure": secure}
            for ssid, (level, secure) in sorted(best.items(), key=lambda item: -item[1][0])
        ]
    finally:
        wpa.close()


def sync_clock_http() -> bool:
    """Ensure UTC clock is at least `MIN_SANE_UTC_EPOCH` without ever trusting plaintext HTTP Date headers.

    Security invariant: never mutate system clock from unauthenticated HTTP responses (which could
    roll back time to replay expired TLS certificates). When RTC is already >= 2026-01-01 UTC, keep
    hardware RTC untouched; only if RTC lost power and reset to 1970 (< 2026-01-01), advance to the
    monotonic release floor and verify authenticated HTTPS reachability against the local CA bundle.
    """
    if time.time() < MIN_SANE_UTC_EPOCH:
        floor_str = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(MIN_SANE_UTC_EPOCH))
        subprocess.run(
            ["date", "-u", "-s", floor_str],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    ctx = ssl.create_default_context()
    for ca in ("/etc/ssl/certs/ca-certificates.crt", "/etc/ssl/cert.pem"):
        if os.path.isfile(ca):
            ctx = ssl.create_default_context(cafile=ca)
            break
    try:
        req = urllib.request.Request("https://api.github.com", method="HEAD", headers={"User-Agent": "X1E-Net/1.0"})
        with urllib.request.urlopen(req, timeout=5, context=ctx):
            return True
    except Exception:
        return False


def connect_wifi(ssid: str, psk: str = "") -> Tuple[bool, str]:
    ifname = find_wifi_interface()
    if not ifname:
        return False, "no-interface"
    wpa = Supplicant(ifname)
    try:
        wpa.request("REMOVE_NETWORK all")
        net_id = wpa.request("ADD_NETWORK")
        settings = [("ssid", ssid.encode("utf-8").hex()), ("scan_ssid", "1")]
        if psk:
            settings += [
                ("key_mgmt", "WPA-PSK WPA-PSK-SHA256 SAE"),
                ("ieee80211w", "1"),
                ("psk", json.dumps(psk)),
                ("sae_password", json.dumps(psk)),
            ]
        else:
            settings += [("key_mgmt", "NONE")]
        for k, v in settings:
            if wpa.request(f"SET_NETWORK {net_id} {k} {v}") != "OK":
                return False, f"auth-config ({k})"
        wpa.request("ATTACH")
        wpa.request(f"SELECT_NETWORK {net_id}")
        deadline = time.monotonic() + 28.0
        wpa.sock.settimeout(2.0)
        while wpa.status_dict().get("wpa_state") != "COMPLETED":
            if time.monotonic() > deadline:
                return False, "timeout"
            ev = wpa.event() or ""
            if "reason=WRONG_KEY" in ev or "CTRL-EVENT-AUTH-REJECT" in ev:
                wpa.request(f"DISABLE_NETWORK {net_id}")
                return False, "wrong-password"
        cmd = ["udhcpc", "-i", ifname, "-n", "-q", "-f", "-t", "6", "-T", "3"]
        if UDHCPC_SCRIPT.is_file():
            cmd += ["-s", str(UDHCPC_SCRIPT)]
        if subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
            return False, "dhcp-failed"
        sync_clock_http()
        ip_now = ipv4_of(ifname) or ""
        return True, ip_now
    finally:
        wpa.close()


def get_network_status() -> dict:
    wired = bring_up_wired_dhcp()
    if wired:
        return {
            "online": True,
            "iface": wired[0],
            "kind": "ethernet",
            "state": "CONNECTED",
            "ssid": f"Wired ({wired[0]})",
            "ip": wired[1],
        }
    ifname = find_wifi_interface()
    if not ifname:
        return {
            "online": False,
            "iface": None,
            "kind": "wifi",
            "state": "NO_INTERFACE",
            "ssid": "",
            "ip": None,
        }
    ip_now = ipv4_of(ifname)
    state = "DISCONNECTED"
    ssid = ""
    if (CTRL_DIR / ifname).exists():
        try:
            wpa = Supplicant(ifname)
            st = wpa.status_dict()
            wpa.close()
            state = st.get("wpa_state", "DISCONNECTED")
            ssid = unescape_ssid(st.get("ssid", ""))
            ip_now = ip_now or st.get("ip_address")
        except Exception:
            pass
    return {
        "online": bool(ip_now and state == "COMPLETED"),
        "iface": ifname,
        "kind": "wifi",
        "state": state,
        "ssid": ssid,
        "ip": ip_now,
    }


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("scan")
    p_conn = sub.add_parser("connect")
    p_conn.add_argument("ssid")
    p_conn.add_argument("psk", nargs="?", default="")
    sub.add_parser("status")
    args = p.parse_args(argv)

    if args.cmd == "scan":
        print(json.dumps(scan_networks(), ensure_ascii=False))
        return 0
    if args.cmd == "connect":
        ok, info = connect_wifi(args.ssid, args.psk)
        if not ok:
            print(info, file=sys.stderr)
            return 1
        print(info)
        return 0
    print(json.dumps(get_network_status(), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
