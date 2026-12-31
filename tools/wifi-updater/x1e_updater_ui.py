#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""On-device interactive Recovery UI and OTA engine for the X1E RAM Linux Updater.

Runs directly on `/dev/tty1` (`fbcon=font:TER16x32`) inside the ESP-booted RAM Linux
environment (`EFI/UniXNU/Updater/`), using 100% pure ASCII so every character renders
crisply on bare-metal Linux kernel framebuffer consoles without needing userspace CJK fonts:

  [1] Scan & Connect Wi-Fi       (RAM-only by default; explicit opt-in for ESP save)
  [2] Check & Apply OTA Update   (pull incremental delta from GitHub Releases or LAN)
  [3] Rollback Previous Kernel   (restore ESP from Payloads.prev / .prev.efi)
  [4] Export XNU Kernel Log      (decode 512 KiB X1ELOG01 ring from iSC to ESP)
  [5] Switch Update Source       (configure GitHub owner/repo or LAN URL)
  [6] Reboot to macOS 27         (arm partition-matched BootNext, umount ESP & reboot)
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
import traceback
import urllib.error
import urllib.parse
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

SIGN_SPEC = importlib.util.spec_from_file_location("x1e_ota_sign", HERE / "x1e_ota_sign.py")
assert SIGN_SPEC is not None and SIGN_SPEC.loader is not None
SIGN_MOD = importlib.util.module_from_spec(SIGN_SPEC)
sys.modules[SIGN_SPEC.name] = SIGN_MOD
SIGN_SPEC.loader.exec_module(SIGN_MOD)

ISC_PART_GUID = uuid.UUID("69646961-6700-11AA-AA11-00306543ECAC")
EFI_GLOBAL_GUID = "8be4df61-93ca-11d2-aa0d-00e098032b8c"
ALLOWED_GITHUB_HOSTS = frozenset(
    {
        "github.com",
        "api.github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "codeload.github.com",
    }
)
OTA_CHANNELS = ("stable", "dev")
DEFAULT_SOURCES = {
    "active": "github",
    "github_repo": "sqlsec/Snapdragon-Hackintosh",
    "channel": "stable",
    "lan_url": "",
    "allow_insecure_http": False,
}


# ---------------------------------------------------------------------------
# Dual-ESP-safe EFI_LOAD_OPTION / EFI_DEVICE_PATH parser & BootNext arming
# ---------------------------------------------------------------------------

def parse_efi_load_option_hd_and_filepath(
    raw_efivar: bytes,
) -> Tuple[Optional[int], Optional[str], Optional[str]]:
    """Parse an efivarfs `BootXXXX-<GUID>` blob (4B var attrs + `EFI_LOAD_OPTION`).

    Returns `(part_num, part_uuid_or_mbr_sig_lower, normalized_loader_path_lower)` extracted
    directly from the binary `EFI_DEVICE_PATH_PROTOCOL` list (Type 4 SubType 1 Hard Drive +
    Type 4 SubType 4 File Path), avoiding substring false positives on multi-ESP machines.
    """
    if len(raw_efivar) < 16:
        return None, None, None
    # efivarfs prepends 4-byte EFI variable attributes; EFI_LOAD_OPTION has Attributes(u32) + FilePathListLength(u16)
    _var_attrs, _load_attrs, fp_list_len = struct.unpack_from("<IIH", raw_efivar, 0)
    pos = 10
    # Skip NUL-terminated UTF-16LE Description
    while pos + 2 <= len(raw_efivar):
        ch, = struct.unpack_from("<H", raw_efivar, pos)
        pos += 2
        if ch == 0:
            break
    else:
        return None, None, None

    end_fp = min(len(raw_efivar), pos + fp_list_len)
    part_num: Optional[int] = None
    part_sig_str: Optional[str] = None
    file_parts: List[str] = []

    while pos + 4 <= end_fp:
        dp_type, dp_sub, dp_len = struct.unpack_from("<BBH", raw_efivar, pos)
        if dp_len < 4 or pos + dp_len > end_fp:
            break
        node = raw_efivar[pos : pos + dp_len]
        pos += dp_len
        if dp_type == 0x7F and dp_sub in (0xFF, 0x01):  # End of Hardware Device Path
            if dp_sub == 0xFF:
                break
            continue
        if dp_type == 4 and dp_sub == 1 and dp_len >= 42:  # Media Hard Drive Device Path
            pnum, _pstart, _psize, sig, _mbr_type, sig_type = struct.unpack_from("<IQQ16sBB", node, 4)
            part_num = pnum
            if sig_type == 2:  # GPT Partition GUID
                part_sig_str = str(uuid.UUID(bytes_le=sig)).lower()
            elif sig_type == 1:  # MBR 32-bit signature
                part_sig_str = f"{struct.unpack_from('<I', sig, 0)[0]:08x}"
        elif dp_type == 4 and dp_sub == 4 and dp_len > 4:  # Media File Path Device Path
            txt = node[4:].decode("utf-16-le", errors="ignore").split("\x00", 1)[0].strip()
            if txt:
                file_parts.append(txt.replace("/", "\\"))

    if not file_parts:
        return part_num, part_sig_str, None
    joined = "\\".join(p.strip("\\") for p in file_parts if p.strip("\\"))
    norm_loader = ("\\" + joined).lower() if joined else None
    return part_num, part_sig_str, norm_loader


def _lookup_gpt_part_uuid_from_parent(part_name: str, part_num: int) -> Optional[str]:
    """Read-only fallback to extract a partition's GPT `PARTUUID` straight from its parent disk GPT."""
    sys_blk = Path("/sys/class/block") / part_name
    try:
        real_sys = sys_blk.resolve()
        parent_name = real_sys.parent.name
    except OSError:
        parent_name = ""
    if not parent_name or parent_name == "block":
        return None
    disk_dev = Path("/dev") / parent_name
    if not disk_dev.exists():
        return None
    try:
        with open(disk_dev, "rb") as f:
            f.seek(512)
            hdr = f.read(512)
            if len(hdr) < 92 or hdr[:8] != b"EFI PART":
                return None
            part_lba, count, esize = struct.unpack_from("<QII", hdr, 72)
            if part_num < 1 or part_num > count or esize < 56:
                return None
            f.seek(part_lba * 512 + (part_num - 1) * esize)
            ent = f.read(esize)
            if len(ent) < 32 or ent[:16] == bytes(16):
                return None
            return str(uuid.UUID(bytes_le=ent[16:32])).lower()
    except OSError:
        return None


def resolve_esp_part_identity(esp: Optional["EspMountManager"]) -> Tuple[Optional[int], Optional[str]]:
    """Resolve `(part_num, gpt_part_uuid_lower)` for the mounted ESP block device in RAM Linux."""
    if esp is None:
        return None, None
    dev = esp.device
    if not dev:
        proc_mounts = Path("/proc/mounts")
        if proc_mounts.is_file():
            try:
                want_mnt = str(esp.path.resolve())
            except OSError:
                want_mnt = str(esp.path)
            for ln in proc_mounts.read_text(errors="replace").splitlines():
                cols = ln.split()
                if len(cols) >= 2 and cols[1] == want_mnt and cols[0].startswith("/dev/"):
                    dev = cols[0]
                    break
    if not dev or not dev.startswith("/dev/"):
        return None, None

    part_name = Path(dev).name
    part_num: Optional[int] = None
    part_uuid: Optional[str] = None

    pfile = Path("/sys/class/block") / part_name / "partition"
    if pfile.is_file():
        try:
            part_num = int(pfile.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            pass

    uevent = Path("/sys/class/block") / part_name / "uevent"
    if uevent.is_file():
        try:
            for ln in uevent.read_text(encoding="utf-8", errors="replace").splitlines():
                if ln.startswith("PARTN=") and part_num is None:
                    part_num = int(ln.split("=", 1)[1].strip())
                elif ln.startswith("PARTUUID="):
                    part_uuid = ln.split("=", 1)[1].strip().lower()
        except (OSError, ValueError):
            pass

    if part_uuid is None and part_num is not None:
        part_uuid = _lookup_gpt_part_uuid_from_parent(part_name, part_num)
    return part_num, part_uuid


def arm_efivar_bootnext_unixnu(
    esp: Optional["EspMountManager"] = None,
    efivars_dir: Path = Path("/sys/firmware/efi/efivars"),
    *,
    expected_part_uuid: Optional[str] = None,
    expected_part_num: Optional[int] = None,
) -> Optional[str]:
    """Find the `BootXXXX` variable matching BOTH the target ESP partition (`PARTUUID` / `PARTN`)
    AND `\\EFI\\UniXNU\\UniXNU.efi`, then write one-shot `BootNext` without touching `BootOrder`.
    """
    if not efivars_dir.is_dir():
        return None
    want_pnum, want_puuid = expected_part_num, (expected_part_uuid.lower() if expected_part_uuid else None)
    if want_pnum is None and want_puuid is None:
        want_pnum, want_puuid = resolve_esp_part_identity(esp)

    want_loader = "\\efi\\unixnu\\unixnu.efi"
    boot_num: Optional[int] = None

    for var in sorted(efivars_dir.glob(f"Boot[0-9A-Fa-f][0-9A-Fa-f][0-9A-Fa-f][0-9A-Fa-f]-{EFI_GLOBAL_GUID}")):
        tag = var.name.split("-", 1)[0][4:]
        try:
            raw = var.read_bytes()
        except OSError:
            continue
        cand_pnum, cand_puuid, cand_loader = parse_efi_load_option_hd_and_filepath(raw)
        if cand_loader != want_loader:
            continue
        if want_puuid is not None:
            if cand_puuid != want_puuid:
                continue
            if want_pnum is not None and cand_pnum is not None and cand_pnum != want_pnum:
                continue
        elif want_pnum is not None:
            if cand_pnum != want_pnum:
                continue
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

def _read_sysfs_text_safe(path: Path) -> Optional[str]:
    """Read a Linux sysfs attribute without `TextIOWrapper`.

    On Qualcomm X1E (`qcom_battmgr` / `ucsi_glink`) in minimal RAM initramfs without ADSP firmware,
    `power_supply` sysfs attributes return `-EAGAIN` (`errno 11`) while `battmgr->service_up` is false.
    In CPython 3.12, `Path.read_text()` (`FileIO` + `TextIOWrapper` with `telling=True`) turns `EAGAIN`
    from `FileIO.read()` into `None` and raises `TypeError: can't concat NoneType to bytes`. Raw
    `os.open` + `os.read` raises `BlockingIOError` (`OSError`) cleanly and never invokes `TextIOWrapper`.
    """
    fd: Optional[int] = None
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        raw = os.read(fd, 128)
        if not raw:
            return None
        return raw.decode("utf-8", errors="replace").strip()
    except Exception:
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def read_battery_status(ps_root: Path = Path("/sys/class/power_supply")) -> Tuple[Optional[int], bool]:
    """Return `(percent, ac_online)` from `/sys/class/power_supply` (safe when `qcom_battmgr` returns `-EAGAIN`)."""
    if not ps_root.is_dir():
        return None, True
    pct: Optional[int] = None
    ac_on = False
    try:
        devs = sorted(ps_root.iterdir())
    except OSError:
        return None, True
    for dev in devs:
        kind = (_read_sysfs_text_safe(dev / "type") or "").lower()
        if not kind:
            continue
        if kind == "battery" and pct is None:
            cap_txt = _read_sysfs_text_safe(dev / "capacity")
            if cap_txt is not None:
                try:
                    pct = int(cap_txt)
                except ValueError:
                    pass
            st = (_read_sysfs_text_safe(dev / "status") or "").lower()
            if st in ("charging", "full", "not charging"):
                ac_on = True
        elif kind in ("mains", "usb"):
            if _read_sysfs_text_safe(dev / "online") == "1":
                ac_on = True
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

    Keeps the underlying block device mounted read-only by default, remounts `rw`
    only during atomic writes, and unmounts cleanly before `reboot -f` / `poweroff -f`.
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

    def unmount_cleanly(self) -> None:
        """Flush buffers and unmount the FAT32 ESP cleanly before kernel reboot/poweroff."""
        if hasattr(os, "sync"):
            os.sync()
        if not self.device or platform.system() != "Linux":
            return
        res = subprocess.run(
            ["umount", str(self.path)],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if res.returncode != 0:
            subprocess.run(
                ["mount", "-o", "remount,ro", str(self.path)],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        if hasattr(os, "sync"):
            os.sync()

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

    def record_applied_ota_state(
        self,
        record: dict,
        consumed_mbox: Optional[ISC_MOD.IscMailbox] = None,
        arm_health_attempts: int = 0,
    ) -> None:
        self.remount(True)
        try:
            blob = (json.dumps(record, indent=2, sort_keys=True) + "\n").encode("utf-8")
            UPDATE_MOD.atomic_write_verified(self.updater_dir / "last_applied_ota.json", blob)
            if consumed_mbox is not None:
                ISC_MOD.write_dual_consumed_slot(
                    self.updater_dir,
                    consumed_mbox.seq,
                    consumed_mbox.request_id,
                    writer=UPDATE_MOD.atomic_write_verified,
                )
                if arm_health_attempts > 0:
                    ISC_MOD.arm_boot_health_trial(
                        self.updater_dir,
                        seq=consumed_mbox.seq,
                        pending_request_id=consumed_mbox.request_id,
                        attempts=arm_health_attempts,
                        target_entry_id="macos",
                        fallback_entry_id="macos-prev",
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
# URL Allowlist, Authenticated HTTPS Transport & Incremental Staging Engine
# ---------------------------------------------------------------------------

def validate_download_url(
    url: str,
    *,
    require_github: bool,
    allow_insecure_http: bool,
) -> str:
    """Validate OTA fetch URL scheme and hostname before opening any network connection."""
    parsed = urllib.parse.urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("https", "http") or not host:
        raise ValueError(f"Unsupported or invalid OTA URL: {url!r}")
    if require_github:
        if scheme != "https":
            raise ValueError(f"GitHub OTA URLs must use HTTPS: {url!r}")
        if host not in ALLOWED_GITHUB_HOSTS:
            raise ValueError(f"Untrusted GitHub download host {host!r} in URL: {url!r}")
        return url
    if scheme == "http" and not allow_insecure_http:
        raise ValueError(
            f"Refusing plaintext HTTP OTA URL {url!r} without explicit opt-in "
            "(enable insecure HTTP in source settings or use HTTPS)."
        )
    return url


class _ValidatedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, *, require_github: bool, allow_insecure_http: bool):
        super().__init__()
        self._require_github = require_github
        self._allow_insecure_http = allow_insecure_http

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_download_url(
            newurl,
            require_github=self._require_github,
            allow_insecure_http=self._allow_insecure_http,
        )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _ssl_ctx() -> ssl.SSLContext:
    for ca in ("/etc/ssl/certs/ca-certificates.crt", "/etc/ssl/cert.pem"):
        if os.path.isfile(ca):
            return ssl.create_default_context(cafile=ca)
    return ssl.create_default_context()


def _open_url(
    req: urllib.request.Request,
    *,
    timeout: float = 20.0,
    require_github: bool = False,
    allow_insecure_http: bool = False,
):
    validate_download_url(
        req.full_url,
        require_github=require_github,
        allow_insecure_http=allow_insecure_http,
    )
    redir = _ValidatedRedirectHandler(
        require_github=require_github,
        allow_insecure_http=allow_insecure_http,
    )
    if req.full_url.startswith("http://"):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), redir)
        return opener.open(req, timeout=timeout)
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=_ssl_ctx()), redir)
    return opener.open(req, timeout=timeout)


def _http_get_bytes(
    url: str,
    *,
    timeout: float = 20.0,
    require_github: bool = False,
    allow_insecure_http: bool = False,
) -> bytes:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "X1E-RAM-Updater/1.0", "Accept": "application/json, application/octet-stream"},
    )
    with _open_url(
        req,
        timeout=timeout,
        require_github=require_github,
        allow_insecure_http=allow_insecure_http,
    ) as resp:
        return resp.read()


def select_github_release_for_channel(releases: Sequence[dict], channel: str) -> Optional[dict]:
    """Pick the newest non-draft OTA release matching `channel` ('stable' or 'dev')."""
    candidates: List[Tuple[str, int, dict]] = []
    for rel in releases:
        if not isinstance(rel, dict) or rel.get("draft"):
            continue
        is_pre = bool(rel.get("prerelease"))
        tag_lower = str(rel.get("tag_name") or "").lower()
        if channel == "stable" and is_pre:
            continue
        manifest_asset = next(
            (a for a in rel.get("assets", []) if isinstance(a, dict) and a.get("name") == "update-manifest.json"),
            None,
        )
        if manifest_asset is None:
            continue
        best_ts = max(
            str(manifest_asset.get("updated_at") or ""),
            str(manifest_asset.get("created_at") or ""),
            str(rel.get("published_at") or ""),
            str(rel.get("created_at") or ""),
        )
        dev_bonus = 1 if (is_pre or tag_lower.startswith(("dev", "main", "nightly"))) else 0
        candidates.append((best_ts, dev_bonus, rel))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2]


def resolve_remote_manifest(sources_cfg: dict) -> Tuple[dict, Dict[str, str], str]:
    """Fetch `update-manifest.json` from active source (`github` stable/dev or `lan`).

    Returns `(manifest_dict, {asset_name: download_url}, human_source_label)`.
    """
    mode = sources_cfg.get("active", "github")
    if mode == "lan":
        base = sources_cfg.get("lan_url", "").strip().rstrip("/")
        if not base:
            raise RuntimeError("LAN server URL is not configured (use [5] Configure Update Source first)")
        allow_http = bool(sources_cfg.get("allow_insecure_http", False))
        m_url = f"{base}/update-manifest.json"
        manifest = json.loads(
            _http_get_bytes(m_url, require_github=False, allow_insecure_http=allow_http).decode("utf-8")
        )
        urls: Dict[str, str] = {}
        for name in manifest.get("files", {}):
            if "/" in name or "\\" in name or name.startswith("."):
                raise RuntimeError(f"Invalid asset name in manifest: {name!r}")
            u = f"{base}/{name}"
            validate_download_url(u, require_github=False, allow_insecure_http=allow_http)
            urls[name] = u
        return manifest, urls, f"LAN ({base})"

    repo = sources_cfg.get("github_repo", "").strip()
    if not repo or "/" not in repo or any(c in repo for c in ("?", "#", "\\", "..")):
        raise RuntimeError(f"Invalid GitHub repo: {repo!r}")
    channel = sources_cfg.get("channel", "stable")
    if channel not in OTA_CHANNELS:
        channel = "stable"
    if channel == "dev":
        api_url = f"https://api.github.com/repos/{repo}/releases?per_page=20"
        rel_list = json.loads(_http_get_bytes(api_url, require_github=True, allow_insecure_http=False).decode("utf-8"))
        rel = select_github_release_for_channel(rel_list if isinstance(rel_list, list) else [], "dev")
        if rel is None:
            raise RuntimeError(f"No published Release or Dev Preview found in '{repo}' yet")
    else:
        api_url = f"https://api.github.com/repos/{repo}/releases/latest"
        try:
            rel = json.loads(_http_get_bytes(api_url, require_github=True, allow_insecure_http=False).decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise RuntimeError(f"No published Stable GitHub Release found in '{repo}' yet (HTTP 404)") from exc
            raise
    assets = {a["name"]: a["browser_download_url"] for a in rel.get("assets", []) if "name" in a}
    if "update-manifest.json" not in assets:
        raise RuntimeError(
            f"GitHub Release {rel.get('tag_name', '?')} in {repo} has no update-manifest.json asset"
        )
    manifest_url = validate_download_url(
        assets["update-manifest.json"], require_github=True, allow_insecure_http=False
    )
    manifest = json.loads(
        _http_get_bytes(manifest_url, require_github=True, allow_insecure_http=False).decode("utf-8")
    )
    urls = {}
    for name in manifest.get("files", {}):
        if name not in assets:
            raise RuntimeError(f"Release {rel.get('tag_name')} missing asset {name!r}")
        urls[name] = validate_download_url(assets[name], require_github=True, allow_insecure_http=False)
    eff_chan = manifest.get("channel") or ("dev" if rel.get("prerelease") else channel)
    return manifest, urls, f"GitHub ({repo} @ {rel.get('tag_name', manifest.get('version', '?'))} [{eff_chan}])"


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


def _prune_old_esp_backups(bkp_root: Path, keep: int = 1) -> None:
    """Keep only the newest `keep` `esp-*` backup directory on ESP so free space stays bounded."""
    if not bkp_root.is_dir():
        return
    snaps = sorted([d for d in bkp_root.iterdir() if d.is_dir() and d.name.startswith("esp-")])
    for old_dir in snaps[:-keep] if keep > 0 else snaps:
        shutil.rmtree(old_dir, ignore_errors=True)


def apply_staged_manifest_dir_to_esp(
    esp: EspMountManager,
    efi_stage: Path,
    cfg_stage: Path,
    manifest: dict,
    updater_stage: Optional[Dict[str, Path]] = None,
    *,
    allow_gpuaddon_overwrite: bool = False,
) -> UPDATE_MOD.EspUpdatePlan:
    """Complete missing local sidecars (`.adt`/`.trustcache`/`.gpuaddon`, and `kc-x1e.macho` for
    open-source-only public releases), require explicit confirmation before overwriting an existing
    `.gpuaddon`, verify static TrustCache linkage and full DarwinBoot preflight, and atomically
    apply onto `esp` with a persistent on-ESP backup.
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

    # Open-source-only public releases omit `kc-x1e.macho`; preserve the installed kernelcache on ESP.
    staged_kc = efi_stage / "kc-x1e.macho"
    if not staged_kc.is_file():
        installed_kc = ux / "Payloads" / "kc-x1e.macho"
        if not installed_kc.is_file():
            raise RuntimeError("Missing Payloads/kc-x1e.macho on ESP; cannot apply open-source-only EFI update")
        shutil.copy2(installed_kc, staged_kc)

    # Requirement #4: Preserve machine-local `.gpuaddon` (may embed Wi-Fi credentials / BT firmware).
    # If absent from bundle, keep existing ESP file; if present and differs, require explicit confirmation.
    staged_addon = efi_stage / "kc-x1e.macho.gpuaddon"
    installed_addon = ux / "Payloads" / "kc-x1e.macho.gpuaddon"
    if not staged_addon.is_file():
        if installed_addon.is_file():
            shutil.copy2(installed_addon, staged_addon)
    elif installed_addon.is_file():
        if UPDATE_MOD.sha256_file(staged_addon) != UPDATE_MOD.sha256_file(installed_addon):
            explicit_ok = bool(allow_gpuaddon_overwrite or manifest.get("allow_gpuaddon_overwrite"))
            if not explicit_ok:
                raise RuntimeError(
                    "OTA bundle includes a modified kc-x1e.macho.gpuaddon which could overwrite "
                    "machine-local Wi-Fi/BT firmware; confirm explicitly (--allow-gpuaddon-overwrite) to proceed"
                )

    req_tc_sha = manifest.get("requires_trustcache_sha256")
    if isinstance(req_tc_sha, str) and req_tc_sha.strip():
        got_tc_sha = UPDATE_MOD.sha256_file(efi_stage / "kc-x1e.macho.trustcache")
        if got_tc_sha.lower() != req_tc_sha.strip().lower():
            raise RuntimeError(
                f"OTA release requires kc-x1e.macho.trustcache sha256={req_tc_sha[:12]}, "
                f"but staged/installed trustcache is {got_tc_sha[:12]}; update local trustcache first"
            )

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

    persistent_bkp_root = esp.updater_dir / "backups"
    esp.remount(True)
    try:
        UPDATE_MOD.execute_esp_plan(plan, backup_root=persistent_bkp_root, arm_bootnext=False)
        _prune_old_esp_backups(persistent_bkp_root, keep=1)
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
    """Download only changed OTA assets, verify every SHA-256 against `manifest`,
    run full DarwinBoot preflight, and atomically apply onto `esp`!
    """
    ux = esp.unixnu_dir
    src_cfg = esp.sources_config()
    require_gh = src_cfg.get("active", "github") != "lan"
    allow_http = bool(src_cfg.get("allow_insecure_http", False)) and not require_gh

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
            with _open_url(
                req,
                timeout=30.0,
                require_github=require_gh,
                allow_insecure_http=allow_http,
            ) as resp, open(dst, "wb") as out:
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
    *,
    allow_gpuaddon_overwrite: bool = False,
) -> Tuple[bool, Optional[dict]]:
    """Unattended closed-loop OTA applier triggered when macOS staged `X1EMBOX1` (`mode=2`) on iSC.

    Security & safety gates enforced before any ESP write:
    1. Ed25519 detached signature (`update-manifest.json.sig`) verified against ESP/initramfs
       `trusted_pubkeys.json` (fail-closed against unprivileged macOS tampering).
    2. Strictly monotonic anti-rollback `release_seq` check against `last_applied_ota.json`.
    3. Machine-local `.gpuaddon` preserved when omitted, or requires explicit confirmation.
    4. Dual-slot `X1EHLTH1` boot-health guard armed (`attempts=2`) so 2 consecutive boot failures
       automatically fall back to `macos-prev` in `UniXNU.efi`.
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

            # Gate 1: Ed25519 signature verification (fail-closed)
            trusted_keys = SIGN_MOD.load_trusted_pubkeys(
                [
                    esp.updater_dir / SIGN_MOD.TRUSTED_PUBKEYS_FILENAME,
                    Path("/etc/x1e-updater") / SIGN_MOD.TRUSTED_PUBKEYS_FILENAME,
                ]
            )
            manifest_raw = (raw_dir / "update-manifest.json").read_bytes()
            sig_p = raw_dir / SIGN_MOD.SIG_FILENAME
            sig_raw = sig_p.read_bytes() if sig_p.is_file() else None
            matched_key_id = SIGN_MOD.verify_manifest_signature(manifest_raw, sig_raw, trusted_keys)

            # Gate 2: Monotonic anti-rollback check
            prev_release_seq = int(prev.get("last_release_seq", 0))
            release_seq = SIGN_MOD.verify_anti_rollback(
                manifest,
                last_applied_release_seq=prev_release_seq,
                allow_same_seq=False,
            )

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

            apply_staged_manifest_dir_to_esp(
                esp,
                efi_stage,
                cfg_stage,
                manifest,
                updater_stage=updater_stage,
                allow_gpuaddon_overwrite=allow_gpuaddon_overwrite,
            )

        record = {
            "status": "ok",
            "last_seq": mbox.seq,
            "last_request_id": mbox.request_id_hex,
            "last_release_seq": release_seq,
            "verified_key_id": matched_key_id,
            "payload_sha256": mbox.payload_sha256_hex,
            "version": manifest.get("version", "unknown"),
            "commit": manifest.get("commit", "unknown"),
            "profile": manifest.get("profile", "legacy"),
            "applied_utc": ts,
        }
        # Gate 3: Arm dual-slot boot-health trial (2 consecutive failed boots -> auto-fallback to macos-prev)
        esp.record_applied_ota_state(record, consumed_mbox=mbox, arm_health_attempts=2)
        print(
            f"[X1E Auto-OTA] Successfully applied signed OTA {record['version']} ({record['commit']}, "
            f"key={matched_key_id}, release_seq={release_seq}); armed 2-strike boot-health guard; rebooting to macOS...",
            flush=True,
        )
    except Exception as exc:
        record = {
            "status": "error",
            "last_seq": mbox.seq,
            "last_request_id": mbox.request_id_hex,
            "last_release_seq": int(prev.get("last_release_seq", 0)),
            "payload_sha256": mbox.payload_sha256_hex,
            "error": str(exc),
            "traceback": traceback.format_exc()[-1500:],
            "failed_utc": ts,
        }
        try:
            esp.record_applied_ota_state(record, consumed_mbox=mbox)
        except Exception:
            pass
        print(f"[X1E Auto-OTA] ERROR: {exc} (ESP kept intact; rebooting back to macOS)", file=sys.stderr, flush=True)

    try:
        if not arm_efivar_bootnext_unixnu(esp):
            UPDATE_MOD.arm_linux_bootnext(esp.path)
    except Exception:
        pass
    return True, record


# ---------------------------------------------------------------------------
# X1ELOG01 Circular Kernel Log Ring Decoder (matches tools/fetch-xnu-log.sh)
# ---------------------------------------------------------------------------

def decode_xnu_log_ring_bytes(raw: bytes, ring_lba: int) -> Tuple[str, List[str]]:
    """Decode the 512 KiB `X1ELOG01` circular XNU log ring (`<8sIIII`: `magic, seq, pos, cap, wrapped`)."""
    if len(raw) >= 64:
        magic, seq, pos, cap, wrapped = struct.unpack_from("<8sIIII", raw, 0)
        if magic == b"X1ELOG01" and 0 < cap <= len(raw) - 64:
            body = raw[64 : 64 + cap]
            ordered = (body[pos % cap :] + body[: pos % cap]) if (wrapped or pos > cap) else body[:pos]
            body_text = ordered.replace(b"\x00", b"").decode("utf-8", errors="replace").rstrip("\n")
            hdr_line = (
                f"# X1ELOG01 seq={seq} pos={pos} cap={cap} wrapped={wrapped} ring_lba={ring_lba}"
            )
            lines = [hdr_line, *[ln for ln in body_text.splitlines() if ln.strip()]]
            return "\n".join(lines) + "\n", lines

    cleaned = bytes(b for b in raw if b in (9, 10) or 32 <= b <= 126).decode("ascii", errors="ignore")
    lines = [ln for ln in cleaned.splitlines() if ln.strip()]
    if not lines:
        lines = [f"# No X1ELOG01 header found at LBA {ring_lba} (ring empty or uninitialized)"]
    return "\n".join(lines) + "\n", lines


def export_xnu_log_to_esp(esp: EspMountManager, disk_dev: str = "/dev/nvme0n1") -> Tuple[Path, List[str]]:
    """Read the 512 KiB (`1024` sectors) XNU `X1ELOG01` circular log ring at `X1E_NVME_LOG_RING_LBA`
    (from `Updater/machine.env` if configured, else `isc_last - 2047` per `detect-disk-layout.py`),
    reconstruct exact wrap-around chronological order, and write `<ESP>/EFI/UniXNU/Updater/logs/xnu-<UTC>.log`.
    """
    local_env = UPDATE_MOD.parse_machine_env(esp.updater_dir / "machine.env")
    ring_lba: Optional[int] = None
    ring_sectors = 1024  # 512 KiB (`fetch-xnu-log.sh` default)
    if local_env.get("X1E_NVME_LOG_RING_LBA", "").isdigit():
        ring_lba = int(local_env["X1E_NVME_LOG_RING_LBA"])
    if local_env.get("X1E_NVME_LOG_RING_SECTORS", "").isdigit():
        ring_sectors = max(1, min(4096, int(local_env["X1E_NVME_LOG_RING_SECTORS"])))

    with open(disk_dev, "rb") as f:
        if ring_lba is None:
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
                if len(e) < 56:
                    break
                if uuid.UUID(bytes_le=e[:16]) == ISC_PART_GUID:
                    _, isc_last = struct.unpack_from("<QQ", e, 32)
                    break
            if isc_last is None:
                raise RuntimeError("Apple_APFS_ISC partition (69646961-...) not found in GPT")
            ring_lba = isc_last - 2047
        f.seek(ring_lba * 512)
        raw = f.read(ring_sectors * 512)

    text, lines = decode_xnu_log_ring_bytes(raw, ring_lba)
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
    ("1", "Scan & Connect Wi-Fi Network       (WCN7850 WPA2/WPA3, RAM-only default)"),
    ("2", "Check & Apply Online OTA Update    (GitHub Releases / LAN Server)"),
    ("3", "Rollback to Previous Kernel        (Restore Payloads.prev / .prev.efi)"),
    ("4", "Export Last macOS Kernel Log       (Decode iSC X1ELOG01 Ring to ESP)"),
    ("5", "Configure Update Source & Channel  (Stable Release / Dev Branch / LAN)"),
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
    chan = src.get("channel", "stable")
    chan_lbl = "dev - main/dev preview, may have bugs" if chan == "dev" else "stable"
    src_str = (
        f"GitHub ({src.get('github_repo')} [{chan_lbl}])"
        if src.get("active") != "lan"
        else f"LAN ({src.get('lan_url') or 'unconfigured'})"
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
    win_w = min(w - 6, 86)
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


def _show_modal(
    stdscr,
    title: str,
    lines: Sequence[str],
    confirm: bool = False,
    default_yes: bool = True,
) -> bool:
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
    if confirm:
        footer = (
            "[Y / Enter] Confirm    [N / Esc] Cancel"
            if default_yes
            else "[Y] Confirm    [N / Enter / Esc] Keep Safe Default (No)"
        )
    else:
        footer = "[Enter / Any Key] Back to Menu"
    win.addnstr(win_h - 2, 2, footer, win_w - 4, curses.A_REVERSE)
    win.refresh()
    while True:
        ch = win.get_wch()
        if not confirm:
            return True
        if ch in ("y", "Y"):
            return True
        if ch in ("n", "N", "\x1b", "q", "Q"):
            return False
        if ch in ("\n", "\r") or ch == curses.KEY_ENTER:
            return default_yes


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

        # [1] Scan & Connect Wi-Fi (RAM-only by default!)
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
            _draw_progress(stdscr, f"Connecting to {ssid}...", "WPA2/WPA3 auth + DHCP + HTTPS clock check", 1, 2, 0.0)
            ok, info = NET_MOD.connect_wifi(ssid, psk)
            if ok:
                saved_note = "Credentials kept in volatile RAM only (not written to FAT32 ESP)."
                if psk and esp.saved_wifi().get(ssid) != psk:
                    want_persist = _show_modal(
                        stdscr,
                        f"Wi-Fi Connected ({ssid} - {info})",
                        [
                            "Keep Wi-Fi password in RAM only (recommended), or persist to ESP?",
                            "",
                            "WARNING: The FAT32 ESP partition is UNENCRYPTED and readable by any OS",
                            "or physical disk access. Press [Enter / N] for RAM-only, or [Y] to save",
                            "plaintext credentials to EFI/UniXNU/Updater/wifi.json.",
                        ],
                        confirm=True,
                        default_yes=False,
                    )
                    if want_persist:
                        try:
                            esp.save_wifi_profile(ssid, psk)
                            saved_note = "Saved to EFI/UniXNU/Updater/wifi.json (explicit user opt-in)."
                        except Exception as exc:
                            saved_note = f"RAM-only (failed saving wifi.json: {exc})"
                    else:
                        _show_modal(
                            stdscr,
                            "Wi-Fi Ready (RAM-Only)",
                            [f"SSID : {ssid}", f"IPv4 : {info}", saved_note],
                        )
                        continue
                _show_modal(
                    stdscr,
                    "Wi-Fi Connected",
                    [f"SSID : {ssid}", f"IPv4 : {info}", saved_note],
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
            plan_lines.append(
                f"Will download {len(changed)} changed file(s) ({dl_mib:.2f} MiB); backup -> Updater/backups & Payloads.prev/."
            )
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
                        "Previous working kernel rotated to Payloads.prev/ (persistent backup in Updater/backups/).",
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
                    ["--- Last 15 lines of X1ELOG01 kernel log ring ---", *tail_lines[-15:]],
                )
            except Exception as exc:
                _show_modal(stdscr, "Export XNU Log Failed", [str(exc)])

        # [5] Configure Update Source & Channel (GitHub Stable / GitHub Dev / LAN)
        elif action_idx == 4:
            cfg = esp.sources_config()
            cur_mode = "3" if cfg.get("active") == "lan" else ("2" if cfg.get("channel") == "dev" else "1")
            choice = _prompt_input(
                stdscr,
                "1 = GitHub Stable (Release), 2 = GitHub Dev (main/dev branch), 3 = Custom/LAN URL:",
                initial=cur_mode,
            )
            if not choice:
                continue
            c_trim = choice.strip()
            if c_trim == "3":
                url = _prompt_input(
                    stdscr,
                    "Enter Server Base URL (https://... recommended, or http://host:8765):",
                    initial=cfg.get("lan_url", ""),
                )
                if url:
                    clean_url = url.strip().rstrip("/")
                    allow_http = False
                    if clean_url.lower().startswith("http://"):
                        allow_http = _show_modal(
                            stdscr,
                            "Allow Unencrypted HTTP Update Source?",
                            [
                                f"URL: {clean_url}",
                                "",
                                "WARNING: Plaintext HTTP has no TLS server authentication.",
                                "Only confirm on a trusted local network. Press [Y] to allow",
                                "plaintext HTTP for this source, or [N / Enter] to cancel.",
                            ],
                            confirm=True,
                            default_yes=False,
                        )
                        if not allow_http:
                            continue
                    cfg["active"] = "lan"
                    cfg["lan_url"] = clean_url
                    cfg["allow_insecure_http"] = allow_http
                    esp.save_sources_config(cfg)
            elif c_trim in ("1", "2"):
                want_chan = "dev" if c_trim == "2" else "stable"
                if want_chan == "dev":
                    if not _show_modal(
                        stdscr,
                        "Enable Dev Preview Channel (main / dev branch)?",
                        [
                            "Dev channel pulls pre-release builds merged into main or dev branch",
                            "before an official Stable Release is tagged.",
                            "",
                            "NOTE: Dev builds let you preview new fixes early, but may contain bugs.",
                            "You can roll back anytime via [3] Rollback or UniXNU entry 'macos-prev'.",
                        ],
                        confirm=True,
                        default_yes=True,
                    ):
                        continue
                repo = _prompt_input(
                    stdscr,
                    "Enter GitHub repository (owner/repo):",
                    initial=cfg.get("github_repo", "sqlsec/Snapdragon-Hackintosh"),
                )
                if repo:
                    cfg["active"] = "github"
                    cfg["channel"] = want_chan
                    cfg["github_repo"] = repo.strip()
                    esp.save_sources_config(cfg)

        # [6] Reboot to macOS
        elif action_idx == 5:
            try:
                if not arm_efivar_bootnext_unixnu(esp):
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
        # RFC 5737 TEST-NET-2 documentation address (zero private LAN IP leakage)
        net = {"online": True, "ssid": "Example-WiFi-6E", "ip": "198.51.100.42", "state": "COMPLETED"}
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

    esp.unmount_cleanly()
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
