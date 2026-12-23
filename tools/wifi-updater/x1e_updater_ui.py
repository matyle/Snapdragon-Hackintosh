#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""On-device interactive Recovery UI and OTA engine for the X1E RAM Linux Updater.

Runs directly on `/dev/tty1` (`fbcon=font:TER16x32`) inside the ESP-booted RAM Linux
environment (`EFI/UniXNU/Updater/`), using 100% pure ASCII so every character renders
crisply on bare-metal Linux kernel framebuffer consoles without needing userspace CJK fonts:

  [1] Scan & Connect Wi-Fi       (save credentials to Updater/wifi.json)
  [2] Check & Apply OTA Update   (pull incremental delta from GitHub Releases or LAN)
  [3] Rollback Previous Kernel   (restore ESP from Payloads.prev / .prev.efi)
  [4] Export XNU Kernel Log      (extract 512 KiB log ring from iSC partition to ESP)
  [5] Switch Update Source       (configure GitHub owner/repo or LAN URL)
  [6] Reboot to macOS 27         (arm one-shot BootNext & reboot)
  [Q] Power Off
"""
from __future__ import annotations

import argparse
import curses
import hashlib
import importlib.util
import json
import os
import platform
import shutil
import ssl
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1] if (HERE.parents[1] / "tools" / "update.py").is_file() else Path("/opt/x1e-updater")

UPD_SPEC = importlib.util.spec_from_file_location("x1e_update", ROOT / "tools" / "update.py")
assert UPD_SPEC is not None and UPD_SPEC.loader is not None
UPDATE_MOD = importlib.util.module_from_spec(UPD_SPEC)
sys.modules[UPD_SPEC.name] = UPDATE_MOD
UPD_SPEC.loader.exec_module(UPDATE_MOD)

NET_SPEC = importlib.util.spec_from_file_location("x1e_net", HERE / "x1e_net.py")
assert NET_SPEC is not None and NET_SPEC.loader is not None
NET_MOD = importlib.util.module_from_spec(NET_SPEC)
sys.modules[NET_SPEC.name] = NET_MOD
NET_SPEC.loader.exec_module(NET_MOD)

ISC_SPEC = importlib.util.spec_from_file_location("x1e_isc_ota", HERE / "x1e_isc_ota.py")
assert ISC_SPEC is not None and ISC_SPEC.loader is not None
ISC_MOD = importlib.util.module_from_spec(ISC_SPEC)
sys.modules[ISC_SPEC.name] = ISC_MOD
ISC_SPEC.loader.exec_module(ISC_MOD)

ISC_PART_GUID = uuid.UUID("69646961-6700-11AA-AA11-00306543ECAC")
EFI_GLOBAL_GUID = "8be4df61-93ca-11d2-aa0d-00e098032b8c"
DEFAULT_SOURCES = {
    "active": "github",
    "github_repo": "sqlsec/Snapdragon-Hackintosh",
    "lan_url": "http://192.168.1.100:8765",
}


def arm_efivar_bootnext_unixnu(efivars_dir: Path = Path("/sys/firmware/efi/efivars")) -> Optional[str]:
    """Find an existing BootXXXX variable referencing `\\EFI\\UniXNU\\UniXNU.efi` via efivarfs
    and write one-shot `BootNext` without ever touching `BootOrder` (no efibootmgr needed).
    """
    if not efivars_dir.is_dir():
        return None
    needle = "\\efi\\unixnu\\unixnu.efi".encode("utf-16-le")
    boot_num: Optional[int] = None
    for var in sorted(efivars_dir.glob(f"Boot[0-9A-Fa-f][0-9A-Fa-f][0-9A-Fa-f][0-9A-Fa-f]-{EFI_GLOBAL_GUID}")):
        tag = var.name.split("-", 1)[0][4:]
        try:
            raw = var.read_bytes()
        except OSError:
            continue
        if needle in raw.lower() or "\\EFI\\UniXNU\\UniXNU.efi".encode("utf-16-le") in raw:
            boot_num = int(tag, 16)
            break
    if boot_num is None:
        return None
    bn_path = efivars_dir / f"BootNext-{EFI_GLOBAL_GUID}"
    if bn_path.exists() and shutil.which("chattr"):
        subprocess.run(["chattr", "-i", str(bn_path)], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # 4-byte attributes (NV | BS | RT = 0x07) + uint16 BootXXXX number
    payload = struct.pack("<IH", 0x00000007, boot_num)
    with open(bn_path, "wb") as f:
        f.write(payload)
    return f"{boot_num:04X}"


# ---------------------------------------------------------------------------
# Hardware & ESP helpers inside RAM Linux
# ---------------------------------------------------------------------------

def read_battery_status() -> Tuple[Optional[int], bool]:
    """Return `(percent, ac_online)` from `/sys/class/power_supply`."""
    ps_root = Path("/sys/class/power_supply")
    if not ps_root.is_dir():
        return None, True
    pct: Optional[int] = None
    ac_on = False
    for dev in sorted(ps_root.iterdir()):
        try:
            kind = (dev / "type").read_text().strip().lower()
        except OSError:
            continue
        if kind == "battery" and pct is None:
            try:
                pct = int((dev / "capacity").read_text().strip())
            except (OSError, ValueError):
                pass
            try:
                st = (dev / "status").read_text().strip().lower()
                if st in ("charging", "full", "not charging"):
                    ac_on = True
            except OSError:
                pass
        elif kind in ("mains", "usb"):
            try:
                if (dev / "online").read_text().strip() == "1":
                    ac_on = True
            except OSError:
                pass
    return pct, ac_on


def load_json_safe(path: Path, default: dict) -> dict:
    if not path.is_file():
        return dict(default)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {**default, **data} if isinstance(data, dict) else dict(default)
    except Exception:
        return dict(default)


class EspMountManager:
    """Manages the ESP mount (`/run/esp` in RAM Linux, or an explicit `--esp` directory).

    Keeps the underlying block device mounted read-only by default and remounts `rw`
    only inside `writable()` context blocks.
    """

    def __init__(self, esp_path: Path, device: Optional[str] = None):
        self.path = esp_path
        self.device = device

    @property
    def unixnu_dir(self) -> Path:
        return self.path / "EFI" / "UniXNU"

    @property
    def updater_dir(self) -> Path:
        return self.unixnu_dir / "Updater"

    def remount(self, rw: bool) -> None:
        if not self.device or platform.system() != "Linux":
            return
        mode = "rw" if rw else "ro"
        subprocess.run(
            ["mount", "-o", f"remount,{mode}", str(self.path)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def sources_config(self) -> dict:
        return load_json_safe(self.updater_dir / "sources.json", DEFAULT_SOURCES)

    def save_sources_config(self, cfg: dict) -> None:
        self.remount(True)
        try:
            data = (json.dumps(cfg, indent=2, sort_keys=True) + "\n").encode("utf-8")
            UPDATE_MOD.atomic_write_verified(self.updater_dir / "sources.json", data)
        finally:
            if hasattr(os, "sync"):
                os.sync()
            self.remount(False)

    def saved_wifi(self) -> Dict[str, str]:
        data = load_json_safe(self.updater_dir / "wifi.json", {"profiles": {}})
        profs = data.get("profiles", {})
        return profs if isinstance(profs, dict) else {}

    def save_wifi_profile(self, ssid: str, psk: str) -> None:
        profs = self.saved_wifi()
        profs[ssid] = psk
        self.remount(True)
        try:
            blob = (json.dumps({"profiles": profs}, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
            UPDATE_MOD.atomic_write_verified(self.updater_dir / "wifi.json", blob, mode=0o600)
        finally:
            if hasattr(os, "sync"):
                os.sync()
            self.remount(False)

    def last_applied_ota(self) -> dict:
        return load_json_safe(self.updater_dir / "last_applied_ota.json", {"last_seq": 0, "last_request_id": ""})

    def record_applied_ota_state(self, record: dict, consumed_mbox: Optional[ISC_MOD.IscMailbox] = None) -> None:
        self.remount(True)
        try:
            blob = (json.dumps(record, indent=2, sort_keys=True) + "\n").encode("utf-8")
            UPDATE_MOD.atomic_write_verified(self.updater_dir / "last_applied_ota.json", blob)
            if consumed_mbox is not None:
                c_path = self.updater_dir / "last_mailbox.bin"
                prev_seq = 0
                if c_path.is_file():
                    prev_seq, _ = ISC_MOD.unpack_consumed_state(c_path.read_bytes())
                if consumed_mbox.seq >= prev_seq:
                    UPDATE_MOD.atomic_write_verified(
                        c_path,
                        ISC_MOD.pack_consumed_state(consumed_mbox.seq, consumed_mbox.request_id),
                    )
        finally:
            if hasattr(os, "sync"):
                os.sync()
            self.remount(False)


def discover_esp_partition(mountpoint: Path = Path("/run/esp")) -> EspMountManager:
    if (mountpoint / "EFI" / "UniXNU").is_dir():
        dev = None
        proc_mounts = Path("/proc/mounts")
        if proc_mounts.is_file():
            for ln in proc_mounts.read_text(errors="replace").splitlines():
                parts = ln.split()
                if len(parts) >= 2 and parts[1] == str(mountpoint):
                    dev = parts[0]
                    break
        return EspMountManager(mountpoint, dev)

    mountpoint.mkdir(parents=True, exist_ok=True)
    candidates: List[str] = []
    for blk in sorted(Path("/sys/class/block").glob("nvme*n*p*")) + sorted(Path("/sys/class/block").glob("sd*[0-9]")):
        dev = f"/dev/{blk.name}"
        if os.path.exists(dev):
            candidates.append(dev)
    for dev in candidates:
        res = subprocess.run(
            ["mount", "-t", "vfat", "-o", "ro", dev, str(mountpoint)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if res.returncode == 0:
            if (mountpoint / "EFI" / "UniXNU").is_dir():
                return EspMountManager(mountpoint, dev)
            subprocess.run(["umount", str(mountpoint)], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    raise RuntimeError("FAT32 boot partition containing EFI/UniXNU was not found (ESP/XBOOTLDR missing)")


# ---------------------------------------------------------------------------
# Remote OTA Manifest Fetching & Incremental Staging Engine
# ---------------------------------------------------------------------------

def _ssl_ctx() -> ssl.SSLContext:
    for ca in ("/etc/ssl/certs/ca-certificates.crt", "/etc/ssl/cert.pem"):
        if os.path.isfile(ca):
            return ssl.create_default_context(cafile=ca)
    return ssl.create_default_context()


def _open_url(req: urllib.request.Request, timeout: float = 20.0):
    if req.full_url.startswith("http://"):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(req, timeout=timeout)
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=_ssl_ctx()))
    return opener.open(req, timeout=timeout)


def _http_get_bytes(url: str, timeout: float = 20.0) -> bytes:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "X1E-RAM-Updater/1.0", "Accept": "application/json, application/octet-stream"},
    )
    with _open_url(req, timeout=timeout) as resp:
        return resp.read()


def resolve_remote_manifest(sources_cfg: dict) -> Tuple[dict, Dict[str, str], str]:
    """Fetch `update-manifest.json` from active source (`github` or `lan`).

    Returns `(manifest_dict, {asset_name: download_url}, human_source_label)`.
    """
    mode = sources_cfg.get("active", "github")
    if mode == "lan":
        base = sources_cfg.get("lan_url", "").rstrip("/")
        if not base:
            raise RuntimeError("LAN server URL is empty")
        m_url = f"{base}/update-manifest.json"
        manifest = json.loads(_http_get_bytes(m_url).decode("utf-8"))
        urls = {name: f"{base}/{name}" for name in manifest.get("files", {})}
        return manifest, urls, f"LAN ({base})"

    repo = sources_cfg.get("github_repo", "").strip()
    if not repo or "/" not in repo:
        raise RuntimeError(f"Invalid GitHub repo: {repo!r}")
    api_url = f"https://api.github.com/repos/{repo}/releases/latest"
    try:
        rel = json.loads(_http_get_bytes(api_url).decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise RuntimeError(f"No published GitHub Release found in '{repo}' yet (HTTP 404)") from exc
        raise
    assets = {a["name"]: a["browser_download_url"] for a in rel.get("assets", []) if "name" in a}
    if "update-manifest.json" not in assets:
        raise RuntimeError(
            f"GitHub Release {rel.get('tag_name', '?')} in {repo} has no update-manifest.json asset"
        )
    manifest = json.loads(_http_get_bytes(assets["update-manifest.json"]).decode("utf-8"))
    urls: Dict[str, str] = {}
    for name in manifest.get("files", {}):
        if name not in assets:
            raise RuntimeError(f"Release {rel.get('tag_name')} missing asset {name!r}")
        urls[name] = assets[name]
    return manifest, urls, f"GitHub ({repo} @ {rel.get('tag_name', manifest.get('version', '?'))})"


def compute_ota_delta(esp: EspMountManager, manifest: dict) -> List[dict]:
    """Compare remote `update-manifest.json` against installed `<ESP>/EFI/UniXNU/`."""
    rows: List[dict] = []
    ux = esp.unixnu_dir
    files_map: Dict[str, dict] = manifest.get("files", {})
    for asset_name, meta in sorted(files_map.items(), key=lambda kv: kv[1].get("esp_rel", kv[0])):
        esp_rel = meta["esp_rel"]
        want_sha = meta["sha256"]
        size = int(meta.get("size", 0))
        live_p = ux / esp_rel
        live_sha = UPDATE_MOD.sha256_file(live_p) if live_p.is_file() else None
        # Note: unixnu.toml is synthesized locally with preserved [boot] & fallback entries,
        # so download template whenever kernel/config differs or always fetch tiny 4 KB template.
        if live_sha is None:
            status = "install"
        elif live_sha == want_sha:
            status = "unchanged"
        else:
            status = "update"
        rows.append(
            {
                "asset": asset_name,
                "esp_rel": esp_rel,
                "status": status,
                "old_sha": live_sha,
                "new_sha": want_sha,
                "size": size,
            }
        )
    return rows


UPDATER_SELF_RELS = {
    "Updater/vmlinuz",
    "Updater/initramfs.img",
    "Updater/x1e80100-lenovo-yoga-slim7x.dtb",
}


def apply_staged_manifest_dir_to_esp(
    esp: EspMountManager,
    efi_stage: Path,
    cfg_stage: Path,
    manifest: dict,
    updater_stage: Optional[Dict[str, Path]] = None,
) -> UPDATE_MOD.EspUpdatePlan:
    """Complete missing local sidecars (`.adt`/`.trustcache`), run full DarwinBoot preflight,
    and atomically apply `efi_stage` + `cfg_stage` (+ optional Recovery `Updater/*` self-updates) onto `esp`.
    """
    ux = esp.unixnu_dir
    for local_sidecar in ("kc-x1e.macho.adt", "kc-x1e.macho.trustcache"):
        staged_sc = efi_stage / local_sidecar
        if not staged_sc.is_file():
            installed_sc = ux / "Payloads" / local_sidecar
            if not installed_sc.is_file():
                raise RuntimeError(
                    f"Missing machine-local {local_sidecar} on ESP; cannot assemble public OTA bundle"
                )
            shutil.copy2(installed_sc, staged_sc)

    if not cfg_stage.is_file():
        installed_cfg = ux / "unixnu.toml"
        if installed_cfg.is_file():
            shutil.copy2(installed_cfg, cfg_stage)
        else:
            shutil.copy2(ROOT / "config" / "unixnu.toml", cfg_stage)

    local_env = esp.updater_dir / "machine.env"
    plan = UPDATE_MOD.build_esp_plan(
        esp.path,
        efi_dir=efi_stage,
        kc_dir=efi_stage,
        config_path=cfg_stage,
        machine_env_path=local_env,
        profile=manifest.get("profile", "legacy"),
        reset_config=False,
    )

    esp.remount(True)
    try:
        with tempfile.TemporaryDirectory(prefix="x1e-esp-bkp-") as bkp_td:
            UPDATE_MOD.execute_esp_plan(plan, backup_root=Path(bkp_td), arm_bootnext=False)
        if updater_stage:
            for esp_rel, src_file in sorted(updater_stage.items()):
                if esp_rel in UPDATER_SELF_RELS and src_file.is_file():
                    dst_u = ux / esp_rel
                    data_u = src_file.read_bytes()
                    if not dst_u.is_file() or UPDATE_MOD.sha256_file(dst_u) != UPDATE_MOD.sha256_bytes(data_u):
                        UPDATE_MOD.atomic_write_verified(dst_u, data_u)
    finally:
        if hasattr(os, "sync"):
            os.sync()
        esp.remount(False)
    return plan


def download_and_apply_ota(
    esp: EspMountManager,
    manifest: dict,
    urls: Dict[str, str],
    on_progress: Optional[Callable[[str, int, int, float], None]] = None,
) -> UPDATE_MOD.EspUpdatePlan:
    """Download only changed OTA assets (reusing unchanged ESP files + local .adt/.trustcache),
    verify every SHA-256 against `manifest`, run full DarwinBoot preflight, and atomically apply!
    """
    ux = esp.unixnu_dir
    with tempfile.TemporaryDirectory(prefix="x1e-ota-stage-") as td:
        stage_dir = Path(td)
        efi_stage = stage_dir / "efi"
        efi_stage.mkdir(parents=True)
        cfg_stage = stage_dir / "unixnu.toml"

        stage_targets = {
            "UniXNU.efi": efi_stage / "UniXNU.efi",
            "Drivers/DarwinBoot.efi": efi_stage / "DarwinBoot.efi",
            "Payloads/kc-x1e.macho": efi_stage / "kc-x1e.macho",
            "Payloads/kc-x1e.macho.adt": efi_stage / "kc-x1e.macho.adt",
            "Payloads/kc-x1e.macho.trustcache": efi_stage / "kc-x1e.macho.trustcache",
            "Payloads/kc-x1e.macho.gpuaddon": efi_stage / "kc-x1e.macho.gpuaddon",
            "unixnu.toml": cfg_stage,
        }

        upd_stage_dir = stage_dir / "updater"
        upd_stage_dir.mkdir(parents=True)
        updater_stage: Dict[str, Path] = {}

        files_map: Dict[str, dict] = manifest.get("files", {})
        for asset_name, meta in files_map.items():
            esp_rel = meta["esp_rel"]
            want_sha = meta["sha256"]
            want_size = int(meta["size"])
            dst = stage_targets.get(esp_rel)
            if dst is None and esp_rel in UPDATER_SELF_RELS:
                dst = upd_stage_dir / Path(esp_rel).name
                updater_stage[esp_rel] = dst
            if dst is None:
                continue
            live_file = ux / esp_rel
            if live_file.is_file() and UPDATE_MOD.sha256_file(live_file) == want_sha:
                shutil.copy2(live_file, dst)
                continue

            url = urls[asset_name]
            req = urllib.request.Request(url, headers={"User-Agent": "X1E-RAM-Updater/1.0"})
            h = hashlib.sha256()
            got = 0
            t0 = time.monotonic()
            with _open_url(req, timeout=30.0) as resp, open(dst, "wb") as out:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    h.update(chunk)
                    got += len(chunk)
                    if on_progress:
                        dt = max(0.001, time.monotonic() - t0)
                        on_progress(asset_name, got, want_size, (got / (1024 * 1024)) / dt)
            if h.hexdigest() != want_sha:
                raise RuntimeError(
                    f"{asset_name} SHA-256 mismatch (expected {want_sha[:12]}, got {h.hexdigest()[:12]})"
                )

        return apply_staged_manifest_dir_to_esp(esp, efi_stage, cfg_stage, manifest, updater_stage=updater_stage)


def discover_isc_source_on_linux() -> Optional[Path]:
    for cand in ("/dev/nvme0n1", "/dev/nvme1n1", "/dev/sda"):
        p = Path(cand)
        if not p.exists():
            continue
        try:
            ISC_MOD.locate_isc_byte_range(p)
            return p
        except Exception:
            continue
    return None


def maybe_apply_staged_isc_ota(
    esp: EspMountManager,
    isc_source: Optional[Path] = None,
) -> Tuple[bool, Optional[dict]]:
    """Unattended closed-loop OTA applier triggered when macOS staged `X1EMBOX1` (`mode=2`) on iSC.

    Returns `(handled, result_record)`. When `handled` is True, `main()` immediately arms
    one-shot `BootNext` and reboots back into macOS (even on error, after recording the failure
    in `Updater/last_applied_ota.json`, so remote SSH sessions never hang at an interactive screen).
    """
    src = isc_source if isc_source is not None else discover_isc_source_on_linux()
    if src is None or not src.exists():
        return False, None

    try:
        mbox = ISC_MOD.scan_isc_best_mailbox(src)
    except Exception:
        return False, None

    if mbox is None or mbox.mode != ISC_MOD.MBOX_MODE_APPLY_OTA_ONCE:
        return False, None

    prev = esp.last_applied_ota()
    if mbox.seq <= int(prev.get("last_seq", 0)) or mbox.request_id_hex == prev.get("last_request_id", ""):
        return False, None

    print(
        f"[X1E Auto-OTA] Detected unapplied iSC OTA mailbox seq={mbox.seq} "
        f"req={mbox.request_id_hex[:12]} ({mbox.total_bytes / (1024 * 1024):.2f} MiB, {mbox.total_chunks} chunks)...",
        flush=True,
    )
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        pct, ac = read_battery_status()
        if pct is not None and pct < 15 and not ac:
            raise RuntimeError(f"battery too low ({pct}% without AC) for unattended ESP update")

        tar_bytes = ISC_MOD.reassemble_ota_tar_from_isc(src, mbox)
        with tempfile.TemporaryDirectory(prefix="x1e-isc-ota-") as td:
            work = Path(td)
            raw_dir = work / "extracted"
            manifest = ISC_MOD.extract_and_verify_ota_tar(tar_bytes, raw_dir)
            efi_stage = work / "efi"
            efi_stage.mkdir(parents=True)
            cfg_stage = work / "unixnu.toml"
            stage_targets = {
                "UniXNU.efi": efi_stage / "UniXNU.efi",
                "Drivers/DarwinBoot.efi": efi_stage / "DarwinBoot.efi",
                "Payloads/kc-x1e.macho": efi_stage / "kc-x1e.macho",
                "Payloads/kc-x1e.macho.adt": efi_stage / "kc-x1e.macho.adt",
                "Payloads/kc-x1e.macho.trustcache": efi_stage / "kc-x1e.macho.trustcache",
                "Payloads/kc-x1e.macho.gpuaddon": efi_stage / "kc-x1e.macho.gpuaddon",
                "unixnu.toml": cfg_stage,
            }
            updater_stage: Dict[str, Path] = {}
            for asset_name, meta in manifest.get("files", {}).items():
                esp_rel = meta["esp_rel"]
                dst = stage_targets.get(esp_rel)
                if dst is not None:
                    shutil.copy2(raw_dir / asset_name, dst)
                elif esp_rel in UPDATER_SELF_RELS:
                    updater_stage[esp_rel] = raw_dir / asset_name

            apply_staged_manifest_dir_to_esp(esp, efi_stage, cfg_stage, manifest, updater_stage=updater_stage)

        record = {
            "status": "ok",
            "last_seq": mbox.seq,
            "last_request_id": mbox.request_id_hex,
            "payload_sha256": mbox.payload_sha256_hex,
            "version": manifest.get("version", "unknown"),
            "commit": manifest.get("commit", "unknown"),
            "profile": manifest.get("profile", "legacy"),
            "applied_utc": ts,
        }
        esp.record_applied_ota_state(record, consumed_mbox=mbox)
        print(
            f"[X1E Auto-OTA] Successfully applied OTA {record['version']} ({record['commit']}); rebooting to macOS...",
            flush=True,
        )
    except Exception as exc:
        record = {
            "status": "error",
            "last_seq": mbox.seq,
            "last_request_id": mbox.request_id_hex,
            "payload_sha256": mbox.payload_sha256_hex,
            "error": str(exc),
            "failed_utc": ts,
        }
        try:
            esp.record_applied_ota_state(record, consumed_mbox=mbox)
        except Exception:
            pass
        print(f"[X1E Auto-OTA] ERROR: {exc} (ESP kept intact; rebooting back to macOS)", file=sys.stderr, flush=True)

    try:
        arm_efivar_bootnext_unixnu()
    except Exception:
        try:
            UPDATE_MOD.arm_linux_bootnext(esp.path)
        except Exception:
            pass
    return True, record


# ---------------------------------------------------------------------------
# XNU Kernel Log Ring Extractor (replaces needing Linux for fetch-xnu-log.sh!)
# ---------------------------------------------------------------------------

def export_xnu_log_to_esp(esp: EspMountManager, disk_dev: str = "/dev/nvme0n1") -> Tuple[Path, List[str]]:
    """Locate the Apple iSC partition (69646961-...) on GPT, read the tail 1 MiB XNU log ring,
    and save printable text to `<ESP>/EFI/UniXNU/Updater/logs/xnu-<UTC>.log`.
    """
    with open(disk_dev, "rb") as f:
        f.seek(512)
        hdr = f.read(512)
        if hdr[:8] != b"EFI PART":
            raise RuntimeError(f"{disk_dev}: no GPT header found")
        part_lba, count, esize = struct.unpack_from("<QII", hdr, 72)
        f.seek(part_lba * 512)
        table = f.read(((count * esize + 511) // 512) * 512)
        isc_last = None
        for i in range(count):
            e = table[i * esize : (i + 1) * esize]
            ptype = uuid.UUID(bytes_le=e[:16])
            if ptype == ISC_PART_GUID:
                _, isc_last = struct.unpack_from("<QQ", e, 32)
                break
        if isc_last is None:
            raise RuntimeError("Apple_APFS_ISC partition (69646961-...) not found in GPT")
        ring_lba = isc_last - 2047
        f.seek(ring_lba * 512)
        raw = f.read(2048 * 512)

    # Extract printable ASCII/UTF-8 log lines from the 1 MiB ring buffer
    cleaned = bytes(b for b in raw if b in (9, 10) or 32 <= b <= 126).decode("ascii", errors="ignore")
    lines = [ln for ln in cleaned.splitlines() if ln.strip()]
    text = "\n".join(lines) + "\n"

    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    out_path = esp.updater_dir / "logs" / f"xnu-{ts}.log"
    esp.remount(True)
    try:
        UPDATE_MOD.atomic_write_verified(out_path, text.encode("utf-8"))
    finally:
        if hasattr(os, "sync"):
            os.sync()
        esp.remount(False)
    return out_path, lines[-18:]


# ---------------------------------------------------------------------------
# Full-Screen Curses Card UI (Yoga OLED 2944x1840 fbcon + Host Preview)
# ---------------------------------------------------------------------------

MENU_ITEMS = [
    ("1", "Scan & Connect Wi-Fi Network       (WCN7850 WPA2/WPA3, auto-saved)"),
    ("2", "Check & Apply Online OTA Update    (GitHub Releases / LAN Server)"),
    ("3", "Rollback to Previous Kernel        (Restore Payloads.prev / .prev.efi)"),
    ("4", "Export Last macOS Kernel Log       (Save iSC XNU Log Ring to ESP)"),
    ("5", "Configure Online Update Source     (GitHub Repo / LAN Server URL)"),
    ("6", "Reboot into macOS 27               (Arm One-Shot BootNext & Reboot)"),
    ("Q", "Power Off"),
]


def format_dashboard_text(esp: EspMountManager, net: dict, batt: Tuple[Optional[int], bool]) -> List[str]:
    ux = esp.unixnu_dir
    kc = ux / "Payloads" / "kc-x1e.macho"
    prev_kc = ux / "Payloads.prev" / "kc-x1e.macho"
    kc_sha = UPDATE_MOD.sha256_file(kc)[:12] if kc.is_file() else "none"
    prev_sha = UPDATE_MOD.sha256_file(prev_kc)[:12] if prev_kc.is_file() else "none"
    st_vfs = os.statvfs(esp.path)
    free_mib = (st_vfs.f_bavail * st_vfs.f_frsize) / (1024 * 1024)
    pct, ac = batt
    batt_str = f"{pct}% ({'AC Online' if ac else 'Battery'})" if pct is not None else "AC Online"
    if net.get("online"):
        net_str = f"Online - {net.get('ssid')}  (IP: {net.get('ip')})"
    else:
        net_str = f"Offline ({net.get('state', 'DISCONNECTED')})"
    src = esp.sources_config()
    src_str = (
        f"GitHub Release ({src.get('github_repo')})"
        if src.get("active") != "lan"
        else f"LAN HTTP ({src.get('lan_url')})"
    )
    dev_raw = str(esp.device or esp.path)
    if len(dev_raw) > 20:
        dev_raw = "..." + dev_raw[-17:]
    return [
        f"Device   : Lenovo Yoga Slim 7x (83ED - Snapdragon X Elite)   Power  : {batt_str}",
        f"Boot ESP : {dev_raw:<20} (Free {free_mib:.0f} MiB)     Kernel : {kc_sha} (.prev: {prev_sha})",
        f"Network  : {net_str}",
        f"Source   : {src_str}",
    ]


def _prompt_input(stdscr, prompt: str, secret: bool = False, initial: str = "") -> Optional[str]:
    h, w = stdscr.getmaxyx()
    win_w = min(w - 6, 82)
    win_h = 7
    y0 = max(2, (h - win_h) // 2)
    x0 = max(2, (w - win_w) // 2)
    win = curses.newwin(win_h, win_w, y0, x0)
    win.keypad(True)
    buf = list(initial)
    while True:
        win.erase()
        win.border()
        win.addnstr(1, 2, prompt, win_w - 4, curses.A_BOLD)
        shown = ("*" * len(buf)) if secret else "".join(buf)
        win.addnstr(3, 2, "> " + shown + "_", win_w - 4)
        win.addnstr(5, 2, "[Enter] Confirm   [Esc] Cancel", win_w - 4, curses.A_DIM)
        win.refresh()
        ch = win.get_wch()
        if ch in ("\n", "\r") or ch == curses.KEY_ENTER:
            return "".join(buf)
        if ch == "\x1b":
            return None
        if ch in ("\b", "\x7f", curses.KEY_BACKSPACE):
            if buf:
                buf.pop()
        elif isinstance(ch, str) and ch.isprintable():
            buf.append(ch)


def _show_modal(stdscr, title: str, lines: Sequence[str], confirm: bool = False) -> bool:
    h, w = stdscr.getmaxyx()
    win_w = min(w - 4, 96)
    win_h = min(h - 2, max(10, len(lines) + 6))
    y0 = max(1, (h - win_h) // 2)
    x0 = max(2, (w - win_w) // 2)
    win = curses.newwin(win_h, win_w, y0, x0)
    win.keypad(True)
    win.erase()
    win.border()
    win.addnstr(1, 2, title, win_w - 4, curses.A_BOLD)
    max_body = win_h - 5
    for idx, ln in enumerate(lines[:max_body]):
        win.addnstr(2 + idx, 2, ln, win_w - 4)
    footer = "[Y / Enter] Apply Now    [N / Esc] Cancel" if confirm else "[Enter / Any Key] Back to Menu"
    win.addnstr(win_h - 2, 2, footer, win_w - 4, curses.A_REVERSE)
    win.refresh()
    while True:
        ch = win.get_wch()
        if not confirm:
            return True
        if ch in ("y", "Y", "\n", "\r") or ch == curses.KEY_ENTER:
            return True
        if ch in ("n", "N", "\x1b", "q", "Q"):
            return False


def _draw_progress(stdscr, title: str, asset: str, got: int, total: int, mbps: float) -> None:
    h, w = stdscr.getmaxyx()
    win_w = min(w - 6, 84)
    win_h = 8
    y0 = max(2, (h - win_h) // 2)
    x0 = max(2, (w - win_w) // 2)
    win = curses.newwin(win_h, win_w, y0, x0)
    win.erase()
    win.border()
    win.addnstr(1, 2, title, win_w - 4, curses.A_BOLD)
    pct = min(100.0, (got * 100.0 / total)) if total > 0 else 100.0
    bar_w = max(10, win_w - 18)
    filled = int(bar_w * pct / 100.0)
    bar = "#" * filled + "-" * (bar_w - filled)
    win.addnstr(3, 2, f"Downloading: {asset}  ({mbps:.1f} MiB/s)", win_w - 4)
    win.addnstr(4, 2, f"[{bar}] {pct:5.1f}%", win_w - 4)
    win.addnstr(
        5,
        2,
        f"{got / (1024 * 1024):.1f} / {total / (1024 * 1024):.1f} MiB  (streaming SHA-256 verification)",
        win_w - 4,
    )
    win.refresh()


def run_curses_ui(stdscr, esp: EspMountManager) -> str:
    curses.curs_set(0)
    stdscr.keypad(True)
    if curses.has_colors():
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_CYAN, -1)
        curses.init_pair(2, curses.COLOR_GREEN, -1)
        curses.init_pair(3, curses.COLOR_YELLOW, -1)

    net = NET_MOD.get_network_status()
    if not net.get("online"):
        saved = esp.saved_wifi()
        if saved:
            try:
                avail = {n["ssid"] for n in NET_MOD.scan_networks()}
                for ssid, psk in saved.items():
                    if ssid in avail:
                        ok, _ = NET_MOD.connect_wifi(ssid, psk)
                        if ok:
                            break
            except Exception:
                pass

    sel = 0
    while True:
        net = NET_MOD.get_network_status()
        batt = read_battery_status()
        stdscr.erase()
        h, w = stdscr.getmaxyx()

        banner = " Snapdragon Hackintosh - X1E Wi-Fi Updater & Recovery "
        stdscr.addnstr(1, 2, banner, w - 4, curses.A_BOLD | (curses.color_pair(1) if curses.has_colors() else 0))
        stdscr.addnstr(2, 2, "-" * min(w - 4, 90), w - 4)

        dash = format_dashboard_text(esp, net, batt)
        for i, ln in enumerate(dash):
            stdscr.addnstr(3 + i, 3, ln, w - 6)
        stdscr.addnstr(8, 2, "-" * min(w - 4, 90), w - 4)

        for idx, (hotkey, label) in enumerate(MENU_ITEMS):
            attr = curses.A_REVERSE | curses.A_BOLD if idx == sel else curses.A_NORMAL
            prefix = " > " if idx == sel else "   "
            stdscr.addnstr(10 + idx * 2, 3, f"{prefix}[{hotkey}]  {label}   ", w - 6, attr)

        stdscr.addnstr(
            min(h - 2, 25),
            3,
            "Keys: [Up/Down] Select  [Enter] Run  [1-6/Q] Shortcut  |  APFS Data & BootOrder untouched",
            w - 6,
            curses.A_DIM,
        )
        stdscr.refresh()

        ch = stdscr.get_wch()
        action_idx: Optional[int] = None
        if ch == curses.KEY_UP:
            sel = (sel - 1) % len(MENU_ITEMS)
        elif ch == curses.KEY_DOWN:
            sel = (sel + 1) % len(MENU_ITEMS)
        elif ch in ("\n", "\r") or ch == curses.KEY_ENTER:
            action_idx = sel
        elif isinstance(ch, str):
            up = ch.upper()
            for i, (hk, _) in enumerate(MENU_ITEMS):
                if up == hk:
                    sel = i
                    action_idx = i
                    break

        if action_idx is None:
            continue

        # [1] Scan & Connect Wi-Fi
        if action_idx == 0:
            try:
                _draw_progress(stdscr, "Scanning Wi-Fi networks...", "WCN7850 2.4G / 5G / 6G", 1, 1, 0.0)
                nets = NET_MOD.scan_networks()
            except Exception as exc:
                _show_modal(stdscr, "Wi-Fi Scan Failed", [str(exc)])
                continue
            if not nets:
                _show_modal(stdscr, "Wi-Fi Scan Results", ["No visible Wi-Fi networks found nearby."])
                continue
            bars = ("*", "**", "***", "****")
            top_list = ", ".join(f"{i+1}:{n['ssid']}" for i, n in enumerate(nets[:5]))
            _show_modal(
                stdscr,
                f"Found {len(nets)} Wi-Fi Network(s) - Press Enter to Select",
                [
                    f"  [{i+1:>2}] {bars[min(3, max(0, n['signal'] - 1))]:<4} {'[WPA]' if n['secure'] else '[OPEN]'}  {n['ssid']} ({n['dbm']} dBm)"
                    for i, n in enumerate(nets[:12])
                ],
                confirm=False,
            )
            pick_str = _prompt_input(
                stdscr,
                f"Enter # (1-{min(12, len(nets))}) or SSID ({top_list[:48]}):",
                secret=False,
                initial="1",
            )
            if not pick_str:
                continue
            if pick_str.isdigit() and 1 <= int(pick_str) <= min(12, len(nets)):
                chosen = nets[int(pick_str) - 1]
                ssid, secure = chosen["ssid"], chosen["secure"]
            else:
                ssid, secure = pick_str.strip(), True
            saved_psk = esp.saved_wifi().get(ssid, "")
            psk = ""
            if secure:
                entered = _prompt_input(stdscr, f"Password for [{ssid}]:", secret=True, initial=saved_psk)
                if entered is None:
                    continue
                psk = entered
            _draw_progress(stdscr, f"Connecting to {ssid}...", "WPA2/WPA3 auth + DHCP + UTC clock sync", 1, 2, 0.0)
            ok, info = NET_MOD.connect_wifi(ssid, psk)
            if ok:
                try:
                    esp.save_wifi_profile(ssid, psk)
                except Exception:
                    pass
                _show_modal(
                    stdscr,
                    "Wi-Fi Connected",
                    [f"SSID     : {ssid}", f"IPv4     : {info}", "Saved to ESP Updater/wifi.json for automatic reconnect."],
                )
            else:
                _show_modal(stdscr, "Wi-Fi Connection Failed", [f"SSID   : {ssid}", f"Reason : {info}"])

        # [2] Online Check & Apply Incremental Update
        elif action_idx == 1:
            pct, ac = batt
            if pct is not None and pct < 25 and not ac:
                _show_modal(
                    stdscr,
                    "Low Battery Write Guard",
                    [f"Battery is at {pct}% without AC power.", "Connect USB-C charger (or charge >= 25%) before updating ESP."],
                )
                continue
            if not net.get("online"):
                _show_modal(stdscr, "Network Offline", ["Press [1] to connect Wi-Fi (or plug in USB-C Ethernet) first."])
                continue
            try:
                _draw_progress(stdscr, "Checking update source...", "Fetching update-manifest.json", 1, 2, 0.0)
                manifest, urls, src_label = resolve_remote_manifest(esp.sources_config())
                rows = compute_ota_delta(esp, manifest)
            except (urllib.error.URLError, RuntimeError, ValueError, OSError, ISC_MOD.IscOtaError) as exc:
                _show_modal(stdscr, "Failed Fetching Update Manifest", [str(exc)])
                continue

            changed = [r for r in rows if r["status"] != "unchanged"]
            plan_lines = [
                f"Source  : {src_label}",
                f"Version : {manifest.get('version', '?')} (commit {manifest.get('commit', '?')}, profile {manifest.get('profile', 'legacy')})",
                "",
            ]
            for r in rows:
                o_s = r["old_sha"][:10] if r["old_sha"] else "-"
                n_s = r["new_sha"][:10]
                plan_lines.append(
                    f"  [{r['status']:<9}] {r['esp_rel']:<36} {o_s} -> {n_s} ({r['size']/(1024*1024):.2f} MiB)"
                )
            if not manifest.get("includes_private_sidecars"):
                plan_lines.append("  [preserve ] Payloads/kc-x1e.macho.{adt,trustcache}  (keep local identity & trustcache)")

            if not changed:
                plan_lines.append("")
                plan_lines.append("All ESP boot and kernel components already match the latest SHA-256!")
                _show_modal(stdscr, "Already Up to Date", plan_lines, confirm=False)
                continue

            dl_mib = sum(r["size"] for r in changed) / (1024 * 1024)
            plan_lines.append("")
            plan_lines.append(f"Will download {len(changed)} changed file(s) ({dl_mib:.2f} MiB); current kernel rotates to Payloads.prev/.")
            if not _show_modal(stdscr, "Incremental OTA Plan - Apply Now?", plan_lines, confirm=True):
                continue

            try:
                download_and_apply_ota(
                    esp,
                    manifest,
                    urls,
                    on_progress=lambda name, g, t, spd: _draw_progress(
                        stdscr, f"Applying OTA ({src_label})", name, g, t, spd
                    ),
                )
                _show_modal(
                    stdscr,
                    "OTA Update Complete!",
                    [
                        "All changed ESP components passed DarwinBoot preflight & SHA-256 read-back verification.",
                        "Previous working kernel rotated to Payloads.prev/ (boot menu entry: macos-prev).",
                        "APFS Data & UEFI BootOrder untouched. Press [6] to reboot into macOS 27!",
                    ],
                )
            except Exception as exc:
                _show_modal(stdscr, "Update Aborted (Existing ESP Kept Intact)", [str(exc)])

        # [3] Rollback ESP from Payloads.prev
        elif action_idx == 2:
            prev_dir = esp.unixnu_dir / "Payloads.prev"
            if not UPDATE_MOD.coherent_kernel_set_exists(prev_dir):
                _show_modal(stdscr, "No Fallback Snapshot Found", [f"No previous kernel snapshot in {prev_dir}."])
                continue
            cur_sha = UPDATE_MOD.sha256_file(esp.unixnu_dir / "Payloads" / "kc-x1e.macho")[:12]
            prv_sha = UPDATE_MOD.sha256_file(prev_dir / "kc-x1e.macho")[:12]
            if not _show_modal(
                stdscr,
                "Confirm Rollback to Previous Kernel?",
                [
                    f"Current kernel SHA-256  : {cur_sha}",
                    f"Rollback target SHA-256 : {prv_sha} (Payloads.prev/kc-x1e.macho*)",
                    "",
                    "Restores previous coherent kernel set atomically via .NEW + SHA-256 read-back verification.",
                ],
                confirm=True,
            ):
                continue
            try:
                esp.remount(True)
                try:
                    UPDATE_MOD.rollback_esp(
                        esp.path,
                        config_template=esp.unixnu_dir / "unixnu.toml",
                        from_backup=None,
                        execute=True,
                        arm_bootnext=False,
                    )
                finally:
                    if hasattr(os, "sync"):
                        os.sync()
                    esp.remount(False)
                _show_modal(stdscr, "Rollback Complete", [f"Atomically restored kernel to {prv_sha} (SHA-256 verified)."])
            except Exception as exc:
                _show_modal(stdscr, "Rollback Failed", [str(exc)])

        # [4] Export XNU Log Ring
        elif action_idx == 3:
            try:
                saved_p, tail_lines = export_xnu_log_to_esp(esp)
                _show_modal(
                    stdscr,
                    f"Exported XNU Log -> {saved_p.relative_to(esp.path)}",
                    ["--- Last 15 lines of XNU log ring ---", *tail_lines[-15:]],
                )
            except Exception as exc:
                _show_modal(stdscr, "Export XNU Log Failed", [str(exc)])

        # [5] Configure Update Source (GitHub / LAN)
        elif action_idx == 4:
            cfg = esp.sources_config()
            choice = _prompt_input(
                stdscr,
                "Enter 1 for GitHub Releases, or 2 for LAN HTTP Server:",
                initial="1" if cfg.get("active") != "lan" else "2",
            )
            if not choice:
                continue
            if choice.strip() == "2":
                url = _prompt_input(
                    stdscr,
                    "Enter LAN HTTP Server URL (e.g. http://192.168.1.100:8765):",
                    initial=cfg.get("lan_url", "http://192.168.1.100:8765"),
                )
                if url:
                    cfg["active"] = "lan"
                    cfg["lan_url"] = url.strip().rstrip("/")
                    esp.save_sources_config(cfg)
            else:
                repo = _prompt_input(
                    stdscr,
                    "Enter GitHub repository (owner/repo):",
                    initial=cfg.get("github_repo", "sqlsec/Snapdragon-Hackintosh"),
                )
                if repo:
                    cfg["active"] = "github"
                    cfg["github_repo"] = repo.strip()
                    esp.save_sources_config(cfg)

        # [6] Reboot to macOS
        elif action_idx == 5:
            try:
                arm_efivar_bootnext_unixnu()
            except Exception:
                try:
                    UPDATE_MOD.arm_linux_bootnext(esp.path)
                except Exception:
                    pass
            return "reboot"

        # [Q] Power Off
        elif action_idx == 6:
            return "poweroff"


def render_static_preview(esp: EspMountManager) -> str:
    """Render a deterministic pure-ASCII text preview of the main screen."""
    saved_dev = esp.device
    if esp.device is None:
        esp.device = "/dev/nvme0n1p4"
    try:
        net = {"online": True, "ssid": "Home-WiFi-5G", "ip": "192.168.1.212", "state": "COMPLETED"}
        dash = format_dashboard_text(esp, net, (95, True))
    finally:
        esp.device = saved_dev
    out = [
        " Snapdragon Hackintosh - X1E Wi-Fi Updater & Recovery",
        " " + "-" * 86,
        *[f"  {ln}" for ln in dash],
        " " + "-" * 86,
        "",
    ]
    for idx, (hk, label) in enumerate(MENU_ITEMS):
        marker = " > " if idx == 1 else "   "
        out.append(f" {marker}[{hk}]  {label}")
        out.append("")
    out.append("  Keys: [Up/Down] Select  [Enter] Run  [1-6/Q] Shortcut  |  APFS Data & BootOrder untouched")
    return "\n".join(out) + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--esp", type=Path, help="Explicit mounted ESP path (auto-discovered in RAM Linux)")
    ap.add_argument("--isc-image", type=Path, default=None, help="Optional iSC partition/disk image for staged OTA")
    ap.add_argument("--auto-only", action="store_true", help="Check & apply staged iSC OTA once and exit without TUI")
    ap.add_argument("--render-preview", action="store_true", help="Print main dashboard layout and exit")
    args = ap.parse_args(argv)

    esp = EspMountManager(args.esp) if args.esp else discover_esp_partition()
    if args.render_preview:
        print(render_static_preview(esp), end="")
        return 0

    handled, record = maybe_apply_staged_isc_ota(esp, isc_source=args.isc_image)
    if args.auto_only:
        if handled and record and record.get("status") != "ok":
            return 2
        return 0

    if handled:
        next_action = "reboot"
    else:
        next_action = curses.wrapper(run_curses_ui, esp)

    if hasattr(os, "sync"):
        os.sync()
    if (platform.system() == "Linux" and os.getpid() == 1) or os.environ.get("X1E_RAM_UPDATER") == "1":
        try:
            Path("/run/x1e-action").write_text(next_action, encoding="utf-8")
        except OSError:
            pass
        cmd = ["poweroff", "-f"] if next_action == "poweroff" else ["reboot", "-f"]
        subprocess.run(cmd, check=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
