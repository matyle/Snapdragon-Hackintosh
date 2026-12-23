#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Lossless incremental updater and rollback tool for Snapdragon Hackintosh (X1E).

Inspired by the read-only preview / atomic staging / `.prev` fallback workflow of
yzddmr6/onepluspad-2pro-macos (`tools/install update`, BSD-2-Clause-Patent), adapted
clean-room for Yoga Slim 7x (83ED) bare-metal UEFI + APFS Volume Group deployments.

By default every subcommand prints a **read-only plan** and writes nothing; pass
`--execute` to apply changes. It never writes firmware partitions, never modifies
UEFI `BootOrder`, never touches APFS `Data` or non-UniXNU ESP directories, and
never prints serial numbers or volume UUIDs.

Subcommands:
  esp       Incrementally update `<ESP>/EFI/UniXNU/` (Linux, WSL2, or macOS USB/image).
            Validates PE32+/MH_FILESET/ADT/TrustCache/GpuAddon and boot-args <= 1,023 B
            before writing, skips SHA-256-identical files, backs up replaced files to
            `build/update-backup/`, stages writes via `.NEW` + fsync + SHA-256 readback,
            rotates the previous coherent kernel set to `Payloads.prev/` (and loader/driver
            to `.prev.efi`), preserves `[boot]` user settings in `unixnu.toml`, and maintains
            a `macos-prev` rollback entry in the UniXNU menu.
  macos     Incrementally update built macOS userland components (`NativeAdrenoMetalV2.bundle`,
            `X1EAudio.driver`, `x1e-vt-encoderd`, `x1e-bluetool`, `x1e-absentd`, `x1e-dp0d`)
            locally (`--root /`) or over SSH (`--target user@host`) with timestamped backups,
            ad-hoc codesigning, and SHA-256 verification.
  rollback  Atomically roll back `<ESP>/EFI/UniXNU/` (from on-ESP `.prev` slots or
            `--from-backup DIR`) or macOS userland components (from target backup snapshots).
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import platform
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

ROOT = Path(__file__).resolve().parents[1]
KERNEL_LIMIT = (256 - 2) * 1024 * 1024  # DarwinBoot WINDOW_SIZE - 2 MiB
ESP_HEADROOM_BYTES = 8 * 1024 * 1024
PREV_ENTRY_ID = "macos-prev"
PREV_ENTRY_TITLE = "macOS 27 (previous kernel, rollback)"
PREV_KERNEL_REL = "Payloads.prev/kc-x1e.macho"
UPDATER_ENTRY_ID = "x1e-updater"
UPDATER_ENTRY_TITLE = "macOS 27 (Wi-Fi Updater & Recovery)"
UPDATER_KERNEL_REL = "Updater/vmlinuz"
UPDATER_INITRD_REL = "Updater/initramfs.img"
UPDATER_DTB_REL = "Updater/x1e80100-lenovo-yoga-slim7x.dtb"
UPDATER_LINUX_ARGS = (
    "rdinit=/init console=tty0 fbcon=font:TER16x32 clk_ignore_unused pd_ignore_unused "
    "arm64.nopauth iommu.passthrough=0 deferred_probe_timeout=30"
)
TXN_FILENAME = ".update-txn.json"
UNIXNU_LOADER_EFI_PATH = r"\EFI\UniXNU\UniXNU.efi"
KERNEL_SIDECARS: Tuple[str, ...] = (
    "kc-x1e.macho",
    "kc-x1e.macho.adt",
    "kc-x1e.macho.trustcache",
    "kc-x1e.macho.gpuaddon",
)
KERNEL_ROUND_ROLES = frozenset(("kernel", "adt", "trustcache", "gpuaddon", "config"))
MACHINE_WIDE_ARG_KEYS: Tuple[str, ...] = (
    "cpus",
    "droidvm-timebase-hz",
    "maxmem",
)
PER_ENTRY_MACHINE_ARG_KEYS = frozenset(
    (
        "cpus",
        "maxmem",
        "sheng-smp",
        "droidvm-timebase-hz",
        "droidvm-display-hz",
        "x1e-gpu-va-gib",
        "x1e-dpu-90hz",
        "x1e-scale",
        "x1e-dpu-10bit",
        "x1e-dpu-pcc",
        "x1e-backlight",
        "x1e-camera",
        "x1e-camera-auto",
        "x1e-camera-opts",
        "x1e-cdsp",
        "x1e-cdsp-fw",
        "x1e-usb4",
        "x1e-gpu-raw",
    )
)
MACOS_BACKUP_BASE_REL = "Library/Application Support/X1EUpdate/backups"


class UpdateError(RuntimeError):
    """Raised when preflight validation, staging, or readback verification fails."""


def _load_bootargs_checker():
    checker_path = ROOT / "tools" / "check-bootargs-len.py"
    spec = importlib.util.spec_from_file_location("check_bootargs_len", checker_path)
    if spec is None or spec.loader is None:
        raise UpdateError(f"cannot load {checker_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


BOOTARGS_MOD = _load_bootargs_checker()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def sha256_tree(path: Path) -> str:
    """Deterministic SHA-256 over a file or directory bundle (ignoring .DS_Store)."""
    if path.is_file() and not path.is_symlink():
        return sha256_file(path)
    if not path.exists():
        raise FileNotFoundError(str(path))
    h = hashlib.sha256()
    entries: List[Tuple[str, Path]] = []
    for root, dirs, files in os.walk(path):
        dirs.sort()
        files.sort()
        root_p = Path(root)
        for name in files:
            if name == ".DS_Store":
                continue
            full = root_p / name
            rel = full.relative_to(path).as_posix()
            entries.append((rel, full))
    entries.sort(key=lambda item: item[0])
    for rel, full in entries:
        h.update(f"FILE:{rel}\0".encode("utf-8"))
        if full.is_symlink():
            target = os.readlink(full)
            h.update(f"SYMLINK:{target}\0".encode("utf-8"))
        else:
            st = full.stat()
            exec_bit = 1 if (st.st_mode & 0o111) else 0
            h.update(f"EXEC:{exec_bit}:LEN:{st.st_size}\0".encode("utf-8"))
            with open(full, "rb") as f:
                while True:
                    chunk = f.read(1024 * 1024)
                    if not chunk:
                        break
                    h.update(chunk)
    return h.hexdigest()


def short_sha(digest: Optional[str]) -> str:
    return digest[:12] if digest else "-"


def fmt_mib(num_bytes: int) -> str:
    return f"{num_bytes / (1024 * 1024):.2f} MiB"


# ---------------------------------------------------------------------------
# Offline preflight validators (PE32+ / MH_FILESET / ADT / TrustCache / Addon)
# ---------------------------------------------------------------------------

def verify_pe_arm64(data: bytes, label: str) -> None:
    if len(data) < 0x80 or data[:2] != b"MZ":
        raise UpdateError(f"{label}: missing MZ header (not a UEFI PE32+ image)")
    pe_off, = struct.unpack_from("<I", data, 0x3C)
    if pe_off + 26 > len(data) or data[pe_off : pe_off + 4] != b"PE\x00\x00":
        raise UpdateError(f"{label}: missing PE\\0\\0 signature")
    machine, = struct.unpack_from("<H", data, pe_off + 4)
    opt_magic, = struct.unpack_from("<H", data, pe_off + 24)
    if machine != 0xAA64 or opt_magic != 0x20B:
        raise UpdateError(
            f"{label}: expected ARM64 PE32+ (0xaa64 / 0x20b), got {machine:#x} / {opt_magic:#x}"
        )


def verify_kc_fileset(data: bytes, label: str = "kc-x1e.macho") -> None:
    if len(data) < 32:
        raise UpdateError(f"{label}: file too small ({len(data)} B)")
    magic, cputype, cpusubtype, filetype, ncmds, sizeofcmds, _, _ = struct.unpack_from(
        "<8I", data, 0
    )
    if magic != 0xFEEDFACF or cputype != 0x0100000C:
        raise UpdateError(f"{label}: bad Mach-O magic/cputype ({magic:#x} / {cputype:#x})")
    if (cpusubtype & 0x00FFFFFF) not in (0, 2):
        raise UpdateError(f"{label}: unsupported DarwinBoot cpusubtype {cpusubtype:#x}")
    if filetype != 12:  # MH_FILESET
        raise UpdateError(f"{label}: expected MH_FILESET (12), got {filetype}")
    if 32 + sizeofcmds > len(data):
        raise UpdateError(f"{label}: load commands exceed file size")

    segments: List[Tuple[int, int, int, int, str]] = []
    fileset_entries: Dict[str, Tuple[int, int]] = {}
    off = 32
    for _ in range(ncmds):
        if off + 8 > len(data):
            raise UpdateError(f"{label}: truncated load command header")
        cmd, cmdsize = struct.unpack_from("<II", data, off)
        if cmdsize < 8 or off + cmdsize > len(data):
            raise UpdateError(f"{label}: invalid load command size {cmdsize}")
        if cmd == 0x19:  # LC_SEGMENT_64
            segname = data[off + 8 : off + 24].split(b"\0", 1)[0].decode("ascii", errors="replace")
            vmaddr, vmsize, fileoff, filesize = struct.unpack_from("<4Q", data, off + 24)
            if fileoff + filesize > len(data) or filesize > vmsize:
                raise UpdateError(f"{label}: segment {segname} out of bounds")
            if vmsize > 0:
                segments.append((vmaddr, vmaddr + vmsize, fileoff, filesize, segname))
        elif cmd == 0x80000035:  # LC_FILESET_ENTRY
            vmaddr, fileoff, str_off, _ = struct.unpack_from("<QQII", data, off + 8)
            if str_off >= cmdsize:
                raise UpdateError(f"{label}: invalid LC_FILESET_ENTRY string offset")
            entry_id = data[off + str_off : off + cmdsize].split(b"\0", 1)[0].decode(
                "ascii", errors="replace"
            )
            fileset_entries[entry_id] = (vmaddr, fileoff)
        off += cmdsize

    if not segments:
        raise UpdateError(f"{label}: no loadable LC_SEGMENT_64 segments")
    span = max(s[1] for s in segments) - min(s[0] for s in segments)
    if span > KERNEL_LIMIT:
        raise UpdateError(f"{label}: VA span {fmt_mib(span)} exceeds DarwinBoot 254 MiB limit")
    if "com.apple.kernel" not in fileset_entries:
        raise UpdateError(f"{label}: missing com.apple.kernel LC_FILESET_ENTRY")
    _, k_foff = fileset_entries["com.apple.kernel"]
    if k_foff + 32 > len(data):
        raise UpdateError(f"{label}: com.apple.kernel offset out of bounds")
    kmagic, _, ksub, ktype = struct.unpack_from("<4I", data, k_foff)
    if kmagic != 0xFEEDFACF or ktype != 2:
        raise UpdateError(f"{label}: embedded com.apple.kernel is not MH_EXECUTE")
    if ksub != cpusubtype:
        raise UpdateError(
            f"{label}: KC cpusubtype {cpusubtype:#x} != com.apple.kernel {ksub:#x}"
        )


def parse_adt_node(buf: bytes, offset: int = 0) -> Tuple[dict, int]:
    if offset + 8 > len(buf):
        raise UpdateError("ADT truncated at node header")
    nprops, nchildren = struct.unpack_from("<II", buf, offset)
    cur = offset + 8
    props: Dict[str, bytes] = {}
    for _ in range(nprops):
        if cur + 36 > len(buf):
            raise UpdateError("ADT truncated at property header")
        raw_name, length = struct.unpack_from("<32sI", buf, cur)
        cur += 36
        if cur + length > len(buf):
            raise UpdateError("ADT truncated inside property value")
        key = raw_name.split(b"\0", 1)[0].decode("ascii", errors="replace")
        props[key] = buf[cur : cur + length]
        cur += length + ((-length) % 4)
    children: Dict[str, dict] = {}
    for _ in range(nchildren):
        child, cur = parse_adt_node(buf, cur)
        cname = child["props"].get("name", b"").split(b"\0", 1)[0].decode("ascii", errors="replace")
        children[cname] = child
    return {"props": props, "children": children}, cur


def parse_machine_env(path: Path) -> Dict[str, str]:
    env: Dict[str, str] = {}
    if not path.is_file():
        return env
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def verify_adt_and_addon(
    adt_data: bytes,
    addon_data: Optional[bytes],
    machine_env: Optional[Dict[str, str]] = None,
    label: str = "kc-x1e.macho.adt",
) -> None:
    root, end = parse_adt_node(adt_data, 0)
    if end != len(adt_data):
        raise UpdateError(f"{label}: trailing bytes ({end} parsed of {len(adt_data)})")
    chosen = root["children"].get("chosen")
    if not chosen:
        raise UpdateError(f"{label}: missing /chosen node")
    bmh = chosen["props"].get("boot-manifest-hash")
    if bmh is None or len(bmh) != 48:
        raise UpdateError(f"{label}: /chosen/boot-manifest-hash missing or != 48 bytes")
    mmap_node = chosen["children"].get("memory-map")
    if not mmap_node:
        raise UpdateError(f"{label}: missing /chosen/memory-map node")
    if mmap_node["props"].get("TrustCache") != bytes(16):
        raise UpdateError(f"{label}: /chosen/memory-map/TrustCache must be 16 zero bytes")

    has_addon_slot = "GpuAddon" in mmap_node["props"]
    if has_addon_slot and mmap_node["props"].get("GpuAddon") != bytes(16):
        raise UpdateError(f"{label}: /chosen/memory-map/GpuAddon must be 16 zero bytes")
    if has_addon_slot and addon_data is None:
        raise UpdateError(
            f"{label}: ADT reserves /chosen/memory-map/GpuAddon, so kc-x1e.macho.gpuaddon is required "
            "(DarwinBoot would fail with EFI_COMPROMISED_DATA)"
        )
    if not has_addon_slot and addon_data is not None:
        raise UpdateError(
            f"{label}: kc-x1e.macho.gpuaddon is present, but ADT lacks /chosen/memory-map/GpuAddon "
            "(DarwinBoot would fail with EFI_COMPROMISED_DATA)"
        )
    if addon_data is not None:
        if len(addon_data) < 24 or addon_data[:8] != b"NGPUADD2":
            raise UpdateError("kc-x1e.macho.gpuaddon: missing NGPUADD2 magic header")
        declared_size, = struct.unpack_from("<Q", addon_data, 16)
        if declared_size != len(addon_data):
            raise UpdateError(
                f"kc-x1e.macho.gpuaddon: header size {declared_size} != actual {len(addon_data)}"
            )

    # Verify volume UUID coherence against config/machine.env when present (never print UUIDs).
    if machine_env:
        want_boot = machine_env.get("X1E_BOOT_UUID", "").strip().upper()
        want_root = machine_env.get("X1E_ROOT_UUID", "").strip().upper()
        if want_boot and "boot-uuid" in chosen["props"]:
            got_boot = (
                chosen["props"]["boot-uuid"].split(b"\0", 1)[0].decode("utf-8", errors="replace").strip().upper()
            )
            if got_boot and got_boot != want_boot:
                raise UpdateError(
                    f"{label}: /chosen/boot-uuid does not match config/machine.env X1E_BOOT_UUID "
                    "(rebuild KC/ADT after changing machine.env)"
                )
        if want_root and "root-matching" in chosen["props"]:
            rm_text = (
                chosen["props"]["root-matching"].split(b"\0", 1)[0].decode("utf-8", errors="replace")
            )
            m = re.search(r"<key>UUID</key>\s*<string>([^<]+)</string>", rm_text, re.IGNORECASE)
            if m and m.group(1).strip().upper() != want_root:
                raise UpdateError(
                    f"{label}: /chosen/root-matching UUID does not match config/machine.env X1E_ROOT_UUID "
                    "(rebuild KC/ADT after upgrading System volume or machine.env)"
                )


def verify_trustcache_bundle(data: bytes, label: str = "kc-x1e.macho.trustcache") -> Tuple[int, int]:
    if len(data) < 8:
        raise UpdateError(f"{label}: file too small ({len(data)} B)")
    count, = struct.unpack_from("<I", data, 0)
    if count == 0 or count > 64 or len(data) < 4 + 4 * count:
        raise UpdateError(f"{label}: invalid module count {count}")
    offsets = struct.unpack_from(f"<{count}I", data, 4)
    if offsets[0] < 4 + 4 * count:
        raise UpdateError(f"{label}: module 0 overlaps offset header")
    total_entries = 0
    for idx, start in enumerate(offsets):
        end = offsets[idx + 1] if idx + 1 < count else len(data)
        if end <= start or end - start < 24:
            raise UpdateError(f"{label}: module {idx} has invalid bounds ({start}..{end})")
        mod = data[start:end]
        ver, = struct.unpack_from("<I", mod, 0)
        entries, = struct.unpack_from("<I", mod, 20)
        if ver == 2:
            stride = 24
        elif ver == 1:
            stride = 22
        else:
            raise UpdateError(f"{label}: module {idx} has unsupported version {ver}")
        if len(mod) != 24 + entries * stride:
            raise UpdateError(
                f"{label}: module {idx} length {len(mod)} != expected {24 + entries * stride}"
            )
        prev = None
        for e in range(entries):
            cdhash = mod[24 + e * stride : 24 + e * stride + 20]
            if prev is not None and cdhash <= prev:
                raise UpdateError(f"{label}: module {idx} CDHashes not strictly sorted at {e}")
            prev = cdhash
        total_entries += entries
    return count, total_entries


def adt_cpu_count(adt_data: bytes) -> Optional[int]:
    """Count `/cpus` child nodes with `device_type == "cpu"` in an ADT binary."""
    try:
        root, _ = parse_adt_node(adt_data, 0)
    except UpdateError:
        return None
    cpus_node = root["children"].get("cpus")
    if not cpus_node:
        return None
    count = 0
    for child in cpus_node["children"].values():
        dt = child["props"].get("device_type", b"").split(b"\0", 1)[0]
        if dt == b"cpu":
            count += 1
    return count if count > 0 else None


# ---------------------------------------------------------------------------
# unixnu.toml synthesis (preserve [boot], unknown entries, and machine args)
# ---------------------------------------------------------------------------

@dataclass
class TomlEntryBlock:
    comments: List[str]
    lines: List[str]
    entry_id: Optional[str]
    entry_type: Optional[str]
    args: Optional[str]
    enabled: bool


def _extract_boot_settings(toml_text: str) -> Dict[str, str]:
    """Extract single-line scalar settings from `[boot]` in an installed unixnu.toml."""
    in_boot = False
    found: Dict[str, str] = {}
    for raw in toml_text.splitlines():
        stripped = raw.strip()
        if re.fullmatch(r"\[\s*boot\s*\]\s*(?:#.*)?", stripped):
            in_boot = True
            continue
        if stripped.startswith("["):
            in_boot = False
            continue
        if not in_boot or not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, rhs = stripped.split("=", 1)
        key = key.strip()
        val = rhs.split("#", 1)[0].strip()
        if key and val:
            found[key] = val
    return found


def _apply_boot_settings(preamble_lines: Sequence[str], settings: Dict[str, str]) -> List[str]:
    if not settings:
        return list(preamble_lines)
    out: List[str] = []
    in_boot = False
    applied: Set[str] = set()
    for line in preamble_lines:
        stripped = line.strip()
        if re.fullmatch(r"\[\s*boot\s*\]\s*(?:#.*)?", stripped):
            in_boot = True
            out.append(line)
            continue
        if stripped.startswith("["):
            if in_boot:
                for k, v in settings.items():
                    if k not in applied:
                        out.append(f"{k} = {v}")
                        applied.add(k)
            in_boot = False
            out.append(line)
            continue
        if in_boot and "=" in stripped and not stripped.startswith("#"):
            key = stripped.split("=", 1)[0].strip()
            if key in settings:
                out.append(f"{key} = {settings[key]}")
                applied.add(key)
                continue
        out.append(line)
    if in_boot:
        for k, v in settings.items():
            if k not in applied:
                out.append(f"{k} = {v}")
                applied.add(k)
    return out


def _split_toml_preamble_and_entries(toml_text: str) -> Tuple[List[str], List[TomlEntryBlock]]:
    """Split a `unixnu.toml` document into header/driver preamble and `[[entry]]` blocks."""
    raw_lines = toml_text.splitlines()
    entry_indices = [
        idx
        for idx, ln in enumerate(raw_lines)
        if re.fullmatch(r"\[\[\s*entry\s*\]\]\s*(?:#.*)?", ln.strip())
    ]
    if not entry_indices:
        return raw_lines, []

    # Attach contiguous `#` comment lines immediately preceding an `[[entry]]` ONLY for entries after preamble,
    # while keeping file-level usage comments before the first `[[entry]]` attached to the first block cleanly.
    boundaries: List[Tuple[int, int, int]] = []  # (comment_start, header_idx, block_end)
    for pos, hdr_idx in enumerate(entry_indices):
        prev_end = boundaries[-1][2] if boundaries else 0
        c_start = hdr_idx
        while c_start > prev_end and raw_lines[c_start - 1].strip().startswith("#"):
            c_start -= 1
        next_hdr = entry_indices[pos + 1] if pos + 1 < len(entry_indices) else len(raw_lines)
        if pos + 1 < len(entry_indices):
            next_c = next_hdr
            while next_c > hdr_idx + 1 and raw_lines[next_c - 1].strip().startswith("#"):
                next_c -= 1
            blk_end = next_c
        else:
            blk_end = len(raw_lines)
        boundaries.append((c_start, hdr_idx, blk_end))

    preamble = list(raw_lines[: boundaries[0][0]])
    while preamble and preamble[-1].strip() == "":
        preamble.pop()

    entries: List[TomlEntryBlock] = []
    for c_start, hdr_idx, blk_end in boundaries:
        comments = list(raw_lines[c_start:hdr_idx])
        body = list(raw_lines[hdr_idx:blk_end])
        while body and body[-1].strip() == "":
            body.pop()
        eid: Optional[str] = None
        etype: Optional[str] = None
        eargs: Optional[str] = None
        enabled = True
        for bline in body:
            s = bline.strip()
            if s.startswith("#") or "=" not in s:
                continue
            m_id = re.match(r'^id\s*=\s*"([^"]*)"', s)
            if m_id:
                eid = m_id.group(1)
                continue
            m_type = re.match(r'^type\s*=\s*"([^"]*)"', s)
            if m_type:
                etype = m_type.group(1)
                continue
            m_args = re.match(r'^args\s*=\s*"([^"]*)"', s)
            if m_args:
                eargs = m_args.group(1)
                continue
            m_en = re.match(r"^enabled\s*=\s*(true|false)\b", s)
            if m_en:
                enabled = m_en.group(1) == "true"
        entries.append(
            TomlEntryBlock(
                comments=comments,
                lines=body,
                entry_id=eid,
                entry_type=etype,
                args=eargs,
                enabled=enabled,
            )
        )
    return preamble, entries


def _parse_bootargs_tokens(args_str: str) -> List[Tuple[str, Optional[str], str]]:
    """Parse space-separated boot-args into `(key, value_or_None, raw_token)` tuples."""
    parsed: List[Tuple[str, Optional[str], str]] = []
    for tok in args_str.split():
        if "=" in tok and not tok.startswith("="):
            k, v = tok.split("=", 1)
            parsed.append((k, v, tok))
        else:
            parsed.append((tok, None, tok))
    return parsed


def _merge_xnu_entry_args(
    template_args: str,
    installed_entry_args: Optional[str],
    machine_wide_overrides: Dict[str, str],
) -> str:
    """Merge template XNU boot-args with per-machine topology (`cpus=10`, etc.) and user opt-in flags."""
    tmpl_tokens = _parse_bootargs_tokens(template_args)
    tmpl_keys = {k for k, _, _ in tmpl_tokens}

    inst_map: Dict[str, Optional[str]] = {}
    extra_user_tokens: List[str] = []
    if installed_entry_args:
        for k, v, raw in _parse_bootargs_tokens(installed_entry_args):
            inst_map[k] = v
            if k not in tmpl_keys:
                extra_user_tokens.append(raw)

    merged: List[str] = []
    seen_keys: Set[str] = set()
    for k, v, raw in tmpl_tokens:
        seen_keys.add(k)
        if v is not None:
            if k in PER_ENTRY_MACHINE_ARG_KEYS and k in inst_map and inst_map[k] is not None:
                merged.append(f"{k}={inst_map[k]}")
                continue
            if k in machine_wide_overrides:
                merged.append(f"{k}={machine_wide_overrides[k]}")
                continue
        merged.append(raw)

    # Inject machine-wide keys (such as `cpus`) if the entry didn't have one yet, and keep user extras.
    for mk, mv in machine_wide_overrides.items():
        if mk not in seen_keys and mk == "cpus":
            merged.append(f"{mk}={mv}")
            seen_keys.add(mk)
    for raw in extra_user_tokens:
        k = raw.split("=", 1)[0] if "=" in raw else raw
        if k not in seen_keys:
            merged.append(raw)
            seen_keys.add(k)
    return " ".join(merged)


def _replace_entry_args(entry: TomlEntryBlock, new_args: str) -> TomlEntryBlock:
    new_lines: List[str] = []
    replaced = False
    for ln in entry.lines:
        if not replaced and re.match(r'^\s*args\s*=\s*"[^"]*"', ln):
            indent = re.match(r"^(\s*)", ln).group(1)  # type: ignore[union-attr]
            new_lines.append(f'{indent}args = "{new_args}"')
            replaced = True
        else:
            new_lines.append(ln)
    if not replaced:
        new_lines.append(f'args = "{new_args}"')
    return TomlEntryBlock(
        comments=list(entry.comments),
        lines=new_lines,
        entry_id=entry.entry_id,
        entry_type=entry.entry_type,
        args=new_args,
        enabled=entry.enabled,
    )


def _find_entry_args(toml_text: str, preferred_id: str = "macos") -> Optional[str]:
    try:
        entries = BOOTARGS_MOD.parse_entries(toml_text)
    except ValueError:
        _, blocks = _split_toml_preamble_and_entries(toml_text)
        entries = [(b.entry_id or "", b.args) for b in blocks if b.args is not None]
    for eid, args in entries:
        if eid == preferred_id:
            return args
    for eid, args in entries:
        if eid != PREV_ENTRY_ID and args:
            return args
    return entries[0][1] if entries else None


def synthesize_unixnu_toml(
    template_text: str,
    installed_text: Optional[str],
    *,
    preserve_boot: bool,
    has_prev_kernel: bool,
    has_wifi_updater: bool = False,
    prev_args_override: Optional[str] = None,
    adt_cpus: Optional[int] = None,
) -> str:
    tmpl_preamble, tmpl_entries = _split_toml_preamble_and_entries(template_text)
    tmpl_entries = [
        e for e in tmpl_entries if e.entry_id not in (PREV_ENTRY_ID, UPDATER_ENTRY_ID)
    ]
    tmpl_ids = {e.entry_id for e in tmpl_entries if e.entry_id}
    tmpl_boot = _extract_boot_settings(template_text)

    inst_entries: List[TomlEntryBlock] = []
    inst_by_id: Dict[str, TomlEntryBlock] = {}
    saved_boot: Dict[str, str] = {}
    if preserve_boot and installed_text:
        saved_boot = _extract_boot_settings(installed_text)
        _, inst_entries = _split_toml_preamble_and_entries(installed_text)
        for ie in inst_entries:
            if ie.entry_id and ie.entry_id not in inst_by_id:
                inst_by_id[ie.entry_id] = ie

    # Determine machine-wide hardware arg overrides (`cpus=10`, `droidvm-timebase-hz`, `maxmem`).
    machine_wide_overrides: Dict[str, str] = {}
    if preserve_boot and inst_entries:
        ref_xnu = inst_by_id.get("macos") or next(
            (
                ie
                for ie in inst_entries
                if ie.entry_type == "xnu" and ie.entry_id != PREV_ENTRY_ID and ie.args
            ),
            None,
        )
        if ref_xnu and ref_xnu.args:
            for k, v, _ in _parse_bootargs_tokens(ref_xnu.args):
                if k in MACHINE_WIDE_ARG_KEYS and v is not None:
                    machine_wide_overrides[k] = v
    elif adt_cpus is not None and adt_cpus > 0:
        machine_wide_overrides["cpus"] = str(adt_cpus)

    # 1. Update known template entries while preserving machine-specific args (`cpus=10`, etc.).
    regular_entries: List[TomlEntryBlock] = []
    action_entries: List[TomlEntryBlock] = []
    for te in tmpl_entries:
        updated = te
        if te.entry_type == "xnu" and te.args is not None:
            ie = inst_by_id.get(te.entry_id or "") if preserve_boot else None
            merged_args = _merge_xnu_entry_args(
                te.args,
                ie.args if ie else None,
                machine_wide_overrides,
            )
            if merged_args != te.args:
                updated = _replace_entry_args(te, merged_args)
        if updated.entry_type == "action":
            action_entries.append(updated)
        else:
            regular_entries.append(updated)

    # 2. Preserve unknown user-defined `[[entry]]` blocks from installed `unixnu.toml`.
    custom_entries: List[TomlEntryBlock] = []
    if preserve_boot and inst_entries:
        for ie in inst_entries:
            if ie.entry_id in (PREV_ENTRY_ID, UPDATER_ENTRY_ID):
                continue
            if ie.entry_id and ie.entry_id in tmpl_ids:
                continue
            custom_entries.append(ie)

    # 3. Synthesize `macos-prev` fallback entry when a verified `Payloads.prev/` kernel set exists.
    prev_entries: List[TomlEntryBlock] = []
    if has_prev_kernel:
        prev_args = prev_args_override
        if not prev_args and installed_text:
            prev_args = _find_entry_args(installed_text, "macos")
        if not prev_args:
            for e in regular_entries:
                if e.entry_id == "macos" and e.args:
                    prev_args = e.args
                    break
        if not prev_args:
            raise UpdateError("cannot determine boot-args for macos-prev fallback entry")
        prev_entries.append(
            TomlEntryBlock(
                comments=[
                    "# Automatic fallback to the previous working kernel snapshot rotated by tools/update.py."
                ],
                lines=[
                    "[[entry]]",
                    f'id = "{PREV_ENTRY_ID}"',
                    f'title = "{PREV_ENTRY_TITLE}"',
                    'type = "xnu"',
                    f'path = "{PREV_KERNEL_REL}"',
                    f'args = "{prev_args}"',
                    "enabled = true",
                ],
                entry_id=PREV_ENTRY_ID,
                entry_type="xnu",
                args=prev_args,
                enabled=True,
            )
        )

    # 4. Synthesize `x1e-updater` entry when On-ESP RAM Wi-Fi Updater & Recovery exists.
    updater_entries: List[TomlEntryBlock] = []
    if has_wifi_updater:
        existing_upd = inst_by_id.get(UPDATER_ENTRY_ID)
        if existing_upd is not None:
            updater_entries.append(existing_upd)
        else:
            updater_entries.append(
                TomlEntryBlock(
                    comments=[
                        "# On-ESP RAM Linux Wi-Fi Updater & Recovery environment."
                    ],
                    lines=[
                        "[[entry]]",
                        f'id = "{UPDATER_ENTRY_ID}"',
                        f'title = "{UPDATER_ENTRY_TITLE}"',
                        'type = "linux"',
                        f'path = "{UPDATER_KERNEL_REL}"',
                        f'initrd = "{UPDATER_INITRD_REL}"',
                        f'dtb = "{UPDATER_DTB_REL}"',
                        f'args = "{UPDATER_LINUX_ARGS}"',
                        "enabled = true",
                    ],
                    entry_id=UPDATER_ENTRY_ID,
                    entry_type="linux",
                    args=UPDATER_LINUX_ARGS,
                    enabled=True,
                )
            )

    final_entries = [
        *regular_entries,
        *custom_entries,
        *prev_entries,
        *updater_entries,
        *action_entries,
    ]
    valid_default_ids = {e.entry_id for e in final_entries if e.entry_id and e.enabled}

    if saved_boot:
        raw_def = saved_boot.get("default", "").strip()
        if raw_def.startswith('"') and raw_def.endswith('"') and len(raw_def) >= 2:
            def_id = raw_def[1:-1]
            if def_id not in valid_default_ids:
                tmpl_def = tmpl_boot.get("default")
                if tmpl_def:
                    saved_boot["default"] = tmpl_def
                else:
                    saved_boot.pop("default", None)
        preamble_out = _apply_boot_settings(tmpl_preamble, saved_boot)
    else:
        preamble_out = list(tmpl_preamble)

    out_lines: List[str] = list(preamble_out)
    for blk in final_entries:
        if out_lines and out_lines[-1].strip() != "":
            out_lines.append("")
        out_lines.extend(blk.comments)
        out_lines.extend(blk.lines)
    text = "\n".join(out_lines).rstrip() + "\n"

    # Validate final synthesized TOML against XNU's 1,023-byte ASCII boot-args limit.
    with tempfile.NamedTemporaryFile("w", suffix=".toml", encoding="utf-8", delete=False) as tf:
        tf.write(text)
        tmp_path = Path(tf.name)
    try:
        _, _, errors = BOOTARGS_MOD.check_file(tmp_path)
    finally:
        tmp_path.unlink(missing_ok=True)
    if errors:
        raise UpdateError("unixnu.toml validation failed:\n  " + "\n  ".join(errors))
    return text


# ---------------------------------------------------------------------------
# Atomic file staging & ESP update / rollback engine
# ---------------------------------------------------------------------------

def atomic_write_verified(dst: Path, data: bytes, mode: int = 0o644) -> str:
    """Stage `data` to `<dst>.NEW`, fsync, verify readback SHA-256, atomically rename, verify final."""
    want_sha = sha256_bytes(data)
    dst.parent.mkdir(parents=True, exist_ok=True)
    staged = dst.parent / f"{dst.name}.NEW"
    try:
        with open(staged, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(staged, mode)
        except OSError:
            pass  # FAT32 / vfat may ignore POSIX mode bits
        if sha256_file(staged) != want_sha:
            raise UpdateError(f"staging SHA-256 readback mismatch at {staged}")
        os.replace(staged, dst)
    except OSError as exc:
        staged.unlink(missing_ok=True)
        hint = ""
        if platform.system() == "Darwin" and exc.errno in (1, 5, 13, 30):
            hint = (
                " (Note: on bare-metal Yoga macOS, X1ENVMeBlock intentionally blocks writes to "
                "internal non-Apple NVMe partitions; update internal ESP from Linux/WSL2 or stage "
                "onto an external USB FAT32 drive.)"
            )
        raise UpdateError(f"failed writing {dst}: {exc}{hint}") from exc
    except Exception:
        staged.unlink(missing_ok=True)
        raise

    if sha256_file(dst) != want_sha:
        raise UpdateError(f"post-rename SHA-256 readback mismatch at {dst}")
    return want_sha


def detect_esp_mount() -> Optional[Path]:
    """Auto-detect a mounted vfat/msdos ESP on Linux (`/boot`, `/efi`, `/boot/efi`)."""
    if platform.system() != "Linux":
        return None
    mounts: Dict[str, str] = {}
    proc_mounts = Path("/proc/mounts")
    if proc_mounts.is_file():
        for line in proc_mounts.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.split()
            if len(parts) >= 3:
                mounts[parts[1]] = parts[2]
    for candidate in ("/boot", "/efi", "/boot/efi"):
        p = Path(candidate)
        if mounts.get(candidate) == "vfat" and (p / "EFI").is_dir():
            return p
    return None


def resolve_kc_dir(efi_dir: Path, profile: str) -> Path:
    if profile == "legacy":
        return efi_dir
    if profile in ("26C60", "26C60-control"):
        return ROOT / "build" / "xnu-x1e" / profile / "efi"
    raise UpdateError(f"unknown --kc-profile {profile!r} (expected legacy, 26C60, or 26C60-control)")


def wifi_updater_bundle_exists(unixnu_dir: Path) -> bool:
    """True when `<ESP>/EFI/UniXNU/Updater/` holds `vmlinuz`, `initramfs.img`, and `.dtb`."""
    return all(
        (unixnu_dir / rel).is_file() and (unixnu_dir / rel).stat().st_size > 0
        for rel in (UPDATER_KERNEL_REL, UPDATER_INITRD_REL, UPDATER_DTB_REL)
    )


def coherent_kernel_set_exists(payload_dir: Path) -> bool:
    """True when `payload_dir` contains a complete, DarwinBoot-validatable kernel set."""
    kc = payload_dir / "kc-x1e.macho"
    adt = payload_dir / "kc-x1e.macho.adt"
    tc = payload_dir / "kc-x1e.macho.trustcache"
    addon = payload_dir / "kc-x1e.macho.gpuaddon"
    if not (kc.is_file() and adt.is_file() and tc.is_file()):
        return False
    try:
        verify_kc_fileset(kc.read_bytes(), str(kc.name))
        verify_trustcache_bundle(tc.read_bytes(), str(tc.name))
        verify_adt_and_addon(
            adt.read_bytes(),
            addon.read_bytes() if addon.is_file() else None,
            machine_env=None,
            label=str(adt.name),
        )
    except UpdateError:
        return False
    return True


def _snapshot_kernel_dir(payload_dir: Path) -> Dict[str, Optional[str]]:
    """Capture SHA-256 digests of all 4 kernel sidecars (`None` for absent optional sidecar)."""
    snap: Dict[str, Optional[str]] = {}
    for name in KERNEL_SIDECARS:
        fp = payload_dir / name
        snap[name] = sha256_file(fp) if fp.is_file() else None
    return snap


def _verify_snapshot_dir(payload_dir: Path, expected: Optional[Dict[str, Optional[str]]]) -> bool:
    """True when `payload_dir` is DarwinBoot-coherent and matches every digest in `expected`."""
    if not expected or not coherent_kernel_set_exists(payload_dir):
        return False
    for name in KERNEL_SIDECARS:
        want = expected.get(name)
        fp = payload_dir / name
        if want is None:
            if fp.exists():
                return False
        else:
            if not fp.is_file() or sha256_file(fp) != want:
                return False
    return True


def _load_update_txn(unixnu_dir: Path) -> Optional[dict]:
    txn_path = unixnu_dir / TXN_FILENAME
    if not txn_path.is_file():
        return None
    try:
        data = json.loads(txn_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("state") == "in_progress":
            return data
    except (OSError, ValueError):
        return {"state": "in_progress", "corrupt": True}
    return None


@dataclass
class EspPlanItem:
    role: str
    rel_path: str  # relative to <ESP>/EFI/UniXNU
    action: str  # unchanged | update | install | remove
    old_sha: Optional[str]
    new_sha: Optional[str]
    old_size: int
    new_size: int
    new_bytes: Optional[bytes]


@dataclass
class EspUpdatePlan:
    esp_root: Path
    unixnu_dir: Path
    profile: str
    items: List[EspPlanItem]
    rotate_kernel_to_prev: bool
    reuse_prev_kernel: bool
    kernel_round_active: bool
    rotate_loader_to_prev: bool
    rotate_driver_to_prev: bool
    has_prev_kernel_after: bool
    prev_args: Optional[str]
    pending_txn: Optional[dict]
    required_bytes: int
    free_bytes: int
    tc_modules: int
    tc_entries: int


def build_esp_plan(
    esp_root: Path,
    *,
    efi_dir: Path,
    kc_dir: Path,
    config_path: Path,
    machine_env_path: Path,
    profile: str,
    reset_config: bool,
) -> EspUpdatePlan:
    if not esp_root.is_dir():
        raise UpdateError(f"ESP path does not exist or is not a directory: {esp_root}")

    unixnu_efi = efi_dir / "UniXNU.efi"
    darwin_efi = efi_dir / "DarwinBoot.efi"
    kc_path = kc_dir / "kc-x1e.macho"
    adt_path = kc_dir / "kc-x1e.macho.adt"
    tc_path = kc_dir / "kc-x1e.macho.trustcache"
    addon_path = kc_dir / "kc-x1e.macho.gpuaddon"
    require_addon = addon_path.is_file() or (kc_dir.resolve() != efi_dir.resolve())

    required_sources = [unixnu_efi, darwin_efi, kc_path, adt_path, tc_path]
    if require_addon:
        required_sources.append(addon_path)
    for src in required_sources:
        if not src.is_file() or src.stat().st_size == 0:
            raise UpdateError(f"missing or empty build artifact: {src}")
    if not config_path.is_file():
        raise UpdateError(f"missing UniXNU config template: {config_path}")

    # Offline binary preflight checks before touching the ESP.
    loader_bytes = unixnu_efi.read_bytes()
    driver_bytes = darwin_efi.read_bytes()
    kc_bytes = kc_path.read_bytes()
    adt_bytes = adt_path.read_bytes()
    tc_bytes = tc_path.read_bytes()
    addon_bytes = addon_path.read_bytes() if addon_path.is_file() else None

    verify_pe_arm64(loader_bytes, "UniXNU.efi")
    verify_pe_arm64(driver_bytes, "DarwinBoot.efi")
    verify_kc_fileset(kc_bytes, "kc-x1e.macho")
    tc_modules, tc_entries = verify_trustcache_bundle(tc_bytes, "kc-x1e.macho.trustcache")
    machine_env = parse_machine_env(machine_env_path)
    verify_adt_and_addon(adt_bytes, addon_bytes, machine_env=machine_env, label="kc-x1e.macho.adt")
    detected_adt_cpus = adt_cpu_count(adt_bytes)

    dst_dir = esp_root / "EFI" / "UniXNU"
    live_payloads = dst_dir / "Payloads"
    prev_payloads = dst_dir / "Payloads.prev"
    installed_toml_path = dst_dir / "unixnu.toml"
    installed_toml = (
        installed_toml_path.read_text(encoding="utf-8") if installed_toml_path.is_file() else None
    )
    pending_txn = _load_update_txn(dst_dir)

    candidates: List[Tuple[str, str, Optional[bytes]]] = [
        ("loader", "UniXNU.efi", loader_bytes),
        ("driver", "Drivers/DarwinBoot.efi", driver_bytes),
        ("kernel", "Payloads/kc-x1e.macho", kc_bytes),
        ("adt", "Payloads/kc-x1e.macho.adt", adt_bytes),
        ("trustcache", "Payloads/kc-x1e.macho.trustcache", tc_bytes),
        ("gpuaddon", "Payloads/kc-x1e.macho.gpuaddon", addon_bytes),
    ]

    items: List[EspPlanItem] = []
    payload_changing = False
    payload_matched_target = 0
    payload_differs_target = 0
    loader_changing = False
    driver_changing = False

    for role, rel, new_data in candidates:
        live_file = dst_dir / rel
        live_exists = live_file.is_file()
        old_sha = sha256_file(live_file) if live_exists else None
        old_size = live_file.stat().st_size if live_exists else 0
        if new_data is None:
            if live_exists:
                items.append(EspPlanItem(role, rel, "remove", old_sha, None, old_size, 0, None))
                payload_changing = True
                payload_differs_target += 1
            continue
        new_sha = sha256_bytes(new_data)
        new_size = len(new_data)
        if not live_exists:
            action = "install"
        elif old_sha == new_sha:
            action = "unchanged"
        else:
            action = "update"
        if rel.startswith("Payloads/"):
            if action == "unchanged":
                payload_matched_target += 1
            else:
                payload_changing = True
                payload_differs_target += 1
        elif action != "unchanged":
            if role == "loader":
                loader_changing = live_exists
            elif role == "driver":
                driver_changing = live_exists
        items.append(EspPlanItem(role, rel, action, old_sha, new_sha, old_size, new_size, new_data))

    live_kernel_coherent = coherent_kernel_set_exists(live_payloads)
    prev_kernel_coherent = coherent_kernel_set_exists(prev_payloads)
    reuse_prev_kernel = False
    rotate_kernel_to_prev = False

    if pending_txn is not None:
        txn_snap = pending_txn.get("prev_snapshot")
        if isinstance(txn_snap, dict) and _verify_snapshot_dir(prev_payloads, txn_snap):
            # Interrupted mid-update after `Payloads.prev` was populated: reuse verified `.prev`!
            reuse_prev_kernel = True
        elif isinstance(txn_snap, dict) and _verify_snapshot_dir(live_payloads, txn_snap):
            # Interrupted before `Payloads/` was touched: finish rotating untouched live -> `.prev`.
            rotate_kernel_to_prev = True
        elif prev_kernel_coherent:
            reuse_prev_kernel = True
    elif (
        payload_changing
        and prev_kernel_coherent
        and payload_matched_target > 0
        and payload_differs_target > 0
        and (live_payloads / "kc-x1e.macho").is_file()
        and (prev_payloads / "kc-x1e.macho").is_file()
        and sha256_file(live_payloads / "kc-x1e.macho") == sha256_bytes(kc_bytes)
        and sha256_file(prev_payloads / "kc-x1e.macho") != sha256_bytes(kc_bytes)
    ):
        # Defensive guard even if `.update-txn.json` was removed externally: `Payloads/kc-x1e.macho`
        # was already replaced with the new KC while sidecars lag behind — reuse clean `Payloads.prev`!
        reuse_prev_kernel = True
    else:
        rotate_kernel_to_prev = payload_changing and live_kernel_coherent

    if pending_txn is not None:
        if pending_txn.get("prev_loader_sha") and (dst_dir / "UniXNU.prev.efi").is_file():
            if sha256_file(dst_dir / "UniXNU.prev.efi") == pending_txn.get("prev_loader_sha"):
                loader_changing = False
        if pending_txn.get("prev_driver_sha") and (dst_dir / "Drivers" / "DarwinBoot.prev.efi").is_file():
            if sha256_file(dst_dir / "Drivers" / "DarwinBoot.prev.efi") == pending_txn.get("prev_driver_sha"):
                driver_changing = False

    has_prev_kernel_after = rotate_kernel_to_prev or reuse_prev_kernel or prev_kernel_coherent
    kernel_round_active = payload_changing or (pending_txn is not None)

    # Pin `macos-prev` boot-args to the kernel residing in `Payloads.prev/`:
    # - When rotating live -> `.prev`, `macos-prev` inherits the currently installed `macos` args;
    # - When reusing `.prev` (interrupted retry or idempotent re-run), keep `.prev`'s existing args!
    prev_args: Optional[str] = None
    if has_prev_kernel_after:
        if pending_txn and isinstance(pending_txn.get("prev_args"), str) and pending_txn["prev_args"]:
            prev_args = pending_txn["prev_args"]
        elif not rotate_kernel_to_prev and installed_toml:
            _, inst_blks = _split_toml_preamble_and_entries(installed_toml)
            existing_prev = next((b for b in inst_blks if b.entry_id == PREV_ENTRY_ID and b.args), None)
            if existing_prev and existing_prev.args:
                prev_args = existing_prev.args
        if not prev_args and installed_toml:
            prev_args = _find_entry_args(installed_toml, "macos")

    synthesized_toml = synthesize_unixnu_toml(
        config_path.read_text(encoding="utf-8"),
        installed_toml,
        preserve_boot=not reset_config,
        has_prev_kernel=has_prev_kernel_after,
        has_wifi_updater=wifi_updater_bundle_exists(dst_dir),
        prev_args_override=prev_args,
        adt_cpus=detected_adt_cpus,
    )
    if not prev_args and has_prev_kernel_after:
        prev_args = _find_entry_args(synthesized_toml, "macos")

    toml_bytes = synthesized_toml.encode("utf-8")
    toml_new_sha = sha256_bytes(toml_bytes)
    toml_old_sha = sha256_file(installed_toml_path) if installed_toml_path.is_file() else None
    toml_old_size = installed_toml_path.stat().st_size if installed_toml_path.is_file() else 0
    if toml_old_sha is None:
        toml_action = "install"
    elif toml_old_sha == toml_new_sha:
        toml_action = "unchanged"
    else:
        toml_action = "update"
    items.append(
        EspPlanItem(
            "config",
            "unixnu.toml",
            toml_action,
            toml_old_sha,
            toml_new_sha,
            toml_old_size,
            len(toml_bytes),
            toml_bytes,
        )
    )

    # Peak ESP disk delta: staging `.NEW` + `.prev` rotation + net growth + 8 MiB safety margin.
    net_delta = 0
    peak_staging = 0
    for it in items:
        if it.action in ("install", "update"):
            net_delta += it.new_size - it.old_size
            peak_staging = max(peak_staging, it.new_size)
        elif it.action == "remove":
            net_delta -= it.old_size
    if rotate_kernel_to_prev:
        live_set_bytes = sum(
            (live_payloads / name).stat().st_size
            for name in KERNEL_SIDECARS
            if (live_payloads / name).is_file()
        )
        prev_set_bytes = (
            sum(f.stat().st_size for f in prev_payloads.iterdir() if f.is_file())
            if prev_payloads.is_dir()
            else 0
        )
        net_delta += max(0, live_set_bytes - prev_set_bytes)
    if loader_changing and not (dst_dir / "UniXNU.prev.efi").is_file():
        net_delta += (dst_dir / "UniXNU.efi").stat().st_size
    if driver_changing and not (dst_dir / "Drivers" / "DarwinBoot.prev.efi").is_file():
        net_delta += (dst_dir / "Drivers" / "DarwinBoot.efi").stat().st_size

    required_bytes = max(0, net_delta) + peak_staging + ESP_HEADROOM_BYTES
    st_vfs = os.statvfs(esp_root)
    free_bytes = st_vfs.f_bavail * st_vfs.f_frsize

    return EspUpdatePlan(
        esp_root=esp_root,
        unixnu_dir=dst_dir,
        profile=profile,
        items=items,
        rotate_kernel_to_prev=rotate_kernel_to_prev,
        reuse_prev_kernel=reuse_prev_kernel,
        kernel_round_active=kernel_round_active,
        rotate_loader_to_prev=loader_changing,
        rotate_driver_to_prev=driver_changing,
        has_prev_kernel_after=has_prev_kernel_after,
        prev_args=prev_args,
        pending_txn=pending_txn,
        required_bytes=required_bytes,
        free_bytes=free_bytes,
        tc_modules=tc_modules,
        tc_entries=tc_entries,
    )


def print_esp_plan(plan: EspUpdatePlan) -> None:
    print(f"ESP target : {plan.unixnu_dir} (profile: {plan.profile})")
    print(
        f"Preflight  : PE32+/MH_FILESET/ADT/TrustCache ({plan.tc_modules} modules, "
        f"{plan.tc_entries} CDHashes) + boot-args <= 1023 B [OK]"
    )
    print(
        f"ESP space  : peak required {fmt_mib(plan.required_bytes)} (incl. 8 MiB headroom), "
        f"available {fmt_mib(plan.free_bytes)}"
    )
    print("\nComponent plan:")
    for it in plan.items:
        print(
            f"  [{it.action:<9}] {it.rel_path:<34} "
            f"{short_sha(it.old_sha)} -> {short_sha(it.new_sha)}  ({fmt_mib(it.new_size)})"
        )
    if plan.reuse_prev_kernel:
        print("  [reuse    ] Payloads.prev/kc-x1e.macho*        (verified fallback preserved across retry)")
    elif plan.rotate_kernel_to_prev:
        print("  [rotate   ] Payloads/kc-x1e.macho*             -> Payloads.prev/kc-x1e.macho*")
    if plan.rotate_loader_to_prev:
        print("  [rotate   ] UniXNU.efi                         -> UniXNU.prev.efi")
    if plan.rotate_driver_to_prev:
        print("  [rotate   ] Drivers/DarwinBoot.efi             -> Drivers/DarwinBoot.prev.efi")
    if plan.has_prev_kernel_after:
        print(f"  [fallback ] unixnu.toml entry '{PREV_ENTRY_ID}' -> {PREV_KERNEL_REL}")


# ---------------------------------------------------------------------------
# Pre-write ESP + GPT backup & Dual-ESP BootNext matching
# ---------------------------------------------------------------------------

@dataclass
class EspBlockInfo:
    part_dev: str
    whole_disk: Optional[str]
    part_num: Optional[int]
    part_uuid: Optional[str]  # GPT Partition GUID (lowercase)
    pt_uuid: Optional[str] = None  # Disk GUID or MBR signature (lowercase)
    fstype: Optional[str] = None


def parse_gpt_headers_from_stream(
    read_at: Callable[[int, int], bytes],
) -> Optional[Tuple[int, bytes, bytes, dict]]:
    """Read & CRC32-verify Primary and Backup GPT headers/entries using only SEEK_SET reads."""
    probe = read_at(0, 34 * 4096)
    if len(probe) < 34 * 512:
        return None
    sect = 0
    for candidate_sect in (512, 4096):
        if len(probe) >= candidate_sect + 92 and probe[candidate_sect : candidate_sect + 8] == b"EFI PART":
            sect = candidate_sect
            break
    if sect == 0:
        return None

    hdr_raw = bytearray(probe[sect : sect + 92])
    _, hdr_size, hdr_crc, _, my_lba, backup_lba, first_usable, last_usable = struct.unpack_from(
        "<IIIIQQQQ", hdr_raw, 8
    )
    if hdr_size < 92 or hdr_size > sect or my_lba != 1 or backup_lba <= my_lba:
        return None
    full_hdr = bytearray(probe[sect : sect + hdr_size])
    struct.pack_into("<I", full_hdr, 16, 0)
    if (zlib.crc32(full_hdr) & 0xFFFFFFFF) != hdr_crc:
        return None

    ent_lba, num_ent, ent_sz, ent_crc = struct.unpack_from("<QIII", probe, sect + 72)
    if num_ent == 0 or num_ent > 1024 or ent_sz < 128 or ent_sz > 1024:
        return None
    ent_bytes_len = num_ent * ent_sz
    ent_sectors = (ent_bytes_len + sect - 1) // sect
    primary_total = (2 + ent_sectors) * sect
    primary_gpt = probe[:primary_total] if len(probe) >= primary_total else read_at(0, primary_total)
    if len(primary_gpt) < primary_total:
        return None
    entries_buf = primary_gpt[ent_lba * sect : ent_lba * sect + ent_bytes_len]
    if len(entries_buf) == ent_bytes_len and (zlib.crc32(entries_buf) & 0xFFFFFFFF) != ent_crc:
        return None

    backup_start = (backup_lba - ent_sectors) * sect
    backup_total = (ent_sectors + 1) * sect
    backup_gpt = read_at(backup_start, backup_total)
    if len(backup_gpt) != backup_total or backup_gpt[-sect : -sect + 8] != b"EFI PART":
        return None

    partitions: List[dict] = []
    for idx in range(num_ent):
        eoff = idx * ent_sz
        if eoff + 128 > len(entries_buf):
            break
        ptype = entries_buf[eoff : eoff + 16]
        if ptype == bytes(16):
            continue
        first_l, last_l, attrs = struct.unpack_from("<QQQ", entries_buf, eoff + 32)
        raw_name = entries_buf[eoff + 56 : eoff + 128].decode("utf-16le", errors="ignore").split("\0", 1)[0]
        partitions.append(
            {
                "index": idx + 1,
                "first_lba": first_l,
                "last_lba": last_l,
                "sectors": (last_l - first_l + 1) if last_l >= first_l else 0,
                "attributes": attrs,
                "name": raw_name,
            }
        )

    info = {
        "sector_size": sect,
        "primary_lba": my_lba,
        "backup_lba": backup_lba,
        "first_usable_lba": first_usable,
        "last_usable_lba": last_usable,
        "partition_count": len(partitions),
        "partitions": partitions,
    }
    return sect, primary_gpt, backup_gpt, info


def capture_gpt_from_device_or_image(disk_path: Path, out_dir: Path) -> Optional[Dict[str, str]]:
    """Read-only dump of Primary & Backup GPT sectors from a whole-disk device or raw disk image."""
    candidates = [disk_path]
    s_path = str(disk_path)
    if s_path.startswith("/dev/disk"):
        candidates.insert(0, Path(s_path.replace("/dev/disk", "/dev/rdisk", 1)))

    for cand in candidates:
        try:
            fd = os.open(str(cand), os.O_RDONLY)
        except OSError:
            continue
        try:
            def _pread(offset: int, length: int) -> bytes:
                os.lseek(fd, offset, os.SEEK_SET)
                chunks: List[bytes] = []
                rem = length
                while rem > 0:
                    blk = os.read(fd, rem)
                    if not blk:
                        break
                    chunks.append(blk)
                    rem -= len(blk)
                return b"".join(chunks)

            parsed = parse_gpt_headers_from_stream(_pread)
            if parsed is None:
                continue
            _, primary_gpt, backup_gpt, info = parsed
            out_dir.mkdir(parents=True, exist_ok=True)
            p_sha = atomic_write_verified(out_dir / "gpt-primary.bin", primary_gpt)
            b_sha = atomic_write_verified(out_dir / "gpt-backup.bin", backup_gpt)
            info_bytes = (json.dumps(info, indent=2, sort_keys=True) + "\n").encode("utf-8")
            i_sha = atomic_write_verified(out_dir / "gpt-layout.json", info_bytes)
            return {
                "gpt-primary.bin": p_sha,
                "gpt-backup.bin": b_sha,
                "gpt-layout.json": i_sha,
            }
        except OSError:
            continue
        finally:
            os.close(fd)
    return None


def _detect_mounted_esp_devices(esp_root: Path) -> Optional[EspBlockInfo]:
    """Return block device info ONLY when `esp_root` is the direct mountpoint of a FAT volume."""
    try:
        real_esp = esp_root.resolve()
    except OSError:
        return None

    sys_name = platform.system()
    if sys_name == "Linux" and shutil.which("findmnt"):
        try:
            out = subprocess.check_output(
                ["findmnt", "-rn", "-o", "TARGET,SOURCE,FSTYPE", "--target", str(real_esp)],
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()
            if not out:
                return None
            parts = out.splitlines()[0].split()
            if len(parts) < 3:
                return None
            mnt_target, src, fstype = parts[0], parts[1].split("[", 1)[0], parts[2]
            if Path(mnt_target).resolve() != real_esp or fstype not in ("vfat", "msdos", "fat"):
                return None
            whole_disk: Optional[str] = None
            part_num: Optional[int] = None
            part_uuid: Optional[str] = None
            pt_uuid: Optional[str] = None
            if shutil.which("lsblk"):
                pk = subprocess.check_output(
                    ["lsblk", "-ndo", "PKNAME", src], text=True, stderr=subprocess.DEVNULL
                ).strip()
                if pk:
                    whole_disk = f"/dev/{pk.splitlines()[0].strip()}"
                pu = subprocess.check_output(
                    ["lsblk", "-ndo", "PARTUUID", src], text=True, stderr=subprocess.DEVNULL
                ).strip()
                if pu:
                    part_uuid = pu.splitlines()[0].strip().lower()
                ptu = subprocess.check_output(
                    ["lsblk", "-ndo", "PTUUID", src], text=True, stderr=subprocess.DEVNULL
                ).strip()
                if ptu:
                    pt_uuid = ptu.splitlines()[0].strip().lower()
            pfile = Path("/sys/class/block") / Path(src).name / "partition"
            if pfile.is_file():
                part_num = int(pfile.read_text(encoding="utf-8").strip())
            return EspBlockInfo(src, whole_disk, part_num, part_uuid, pt_uuid, fstype)
        except (OSError, ValueError, subprocess.SubprocessError):
            return None

    if sys_name == "Darwin":
        try:
            df_out = subprocess.check_output(
                ["df", "-P", str(real_esp)], text=True, stderr=subprocess.DEVNULL
            ).strip()
            lines = df_out.splitlines()
            if len(lines) < 2:
                return None
            cols = lines[-1].split(None, 5)
            if len(cols) < 6:
                return None
            src, mnt_target = cols[0], cols[5]
            if not src.startswith("/dev/disk") or Path(mnt_target).resolve() != real_esp:
                return None
            m = re.match(r"^(/dev/disk\d+)(?:s(\d+))?$", src)
            whole = m.group(1) if m else None
            pnum = int(m.group(2)) if (m and m.group(2)) else None
            return EspBlockInfo(src, whole, pnum, None, None, "msdos")
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
    return None


def _capture_raw_esp_partition(
    part_dev: str,
    out_file: Path,
    *,
    max_bytes: int = 512 * 1024 * 1024,
) -> Optional[str]:
    """Read-only raw image copy of a mounted FAT32 ESP partition when readable and within size/free budget."""
    candidates = [part_dev]
    if part_dev.startswith("/dev/disk"):
        candidates.insert(0, part_dev.replace("/dev/disk", "/dev/rdisk", 1))

    free_on_host = shutil.disk_usage(out_file.parent).free
    for cand in candidates:
        try:
            fd = os.open(cand, os.O_RDONLY)
        except OSError:
            continue
        tmp_img = out_file.parent / f"{out_file.name}.NEW"
        h = hashlib.sha256()
        total = 0
        aborted = False
        try:
            with open(tmp_img, "wb") as wf:
                while True:
                    buf = os.read(fd, 1024 * 1024)
                    if not buf:
                        break
                    total += len(buf)
                    if total > max_bytes or total + 64 * 1024 * 1024 > free_on_host:
                        aborted = True
                        break
                    wf.write(buf)
                    h.update(buf)
                if not aborted and total > 0:
                    wf.flush()
                    os.fsync(wf.fileno())
            if aborted or total == 0:
                tmp_img.unlink(missing_ok=True)
                continue
            digest = h.hexdigest()
            if sha256_file(tmp_img) != digest:
                tmp_img.unlink(missing_ok=True)
                continue
            os.replace(tmp_img, out_file)
            return digest
        except OSError:
            tmp_img.unlink(missing_ok=True)
            continue
        finally:
            os.close(fd)
    return None


def _backup_directory_verified(
    src_dir: Path,
    backup_dir: Path,
    meta: dict,
    *,
    esp_root: Optional[Path] = None,
    disk_device: Optional[Path] = None,
) -> Path:
    """Create a SHA-256-verified pre-write backup of `<ESP>/EFI/UniXNU/`, full ESP files, and GPT/raw ESP."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    real_bkp = backup_dir.resolve()
    files_manifest: Dict[str, str] = {}
    extra_artifacts: Dict[str, str] = {}

    if src_dir.is_dir():
        for root, dirs, files in os.walk(src_dir):
            root_p = Path(root)
            if root_p == src_dir:
                dirs[:] = [d for d in dirs if d != "Updater"]
            if root_p.resolve() == real_bkp or real_bkp in root_p.resolve().parents:
                dirs[:] = []
                continue
            dirs.sort()
            files.sort()
            for name in files:
                if name.endswith(".NEW") or name == TXN_FILENAME:
                    continue
                src_file = root_p / name
                if not src_file.is_file():
                    continue
                rel = src_file.relative_to(src_dir).as_posix()
                want_sha = sha256_file(src_file)
                dst_file = backup_dir / "files" / rel
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, dst_file)
                if sha256_file(dst_file) != want_sha:
                    raise UpdateError(f"backup SHA-256 verification failed for {rel}")
                files_manifest[rel] = want_sha

    # Full ESP file-level archive (`esp-files.tar`) covering non-UniXNU bootloaders as well.
    if esp_root is not None and esp_root.is_dir():
        tar_tmp = backup_dir / "esp-files.tar.NEW"
        tar_dst = backup_dir / "esp-files.tar"
        skip_top = {".Spotlight-V100", ".fseventsd", ".Trashes", ".TemporaryItems"}
        esp_files_manifest: Dict[str, str] = {}
        try:
            with tarfile.open(tar_tmp, "w") as tf:
                for root, dirs, files in os.walk(esp_root):
                    root_p = Path(root)
                    if root_p == esp_root:
                        dirs[:] = [d for d in dirs if d not in skip_top]
                    if root_p == src_dir:
                        dirs[:] = [d for d in dirs if d != "Updater"]
                    if root_p.resolve() == real_bkp or real_bkp in root_p.resolve().parents:
                        dirs[:] = []
                        continue
                    dirs.sort()
                    files.sort()
                    for name in files:
                        if name.endswith(".NEW") or name in (".DS_Store", TXN_FILENAME):
                            continue
                        fp = root_p / name
                        if not fp.is_file() or fp.is_symlink():
                            continue
                        rel_esp = fp.relative_to(esp_root).as_posix()
                        try:
                            esp_files_manifest[rel_esp] = sha256_file(fp)
                            tf.add(str(fp), arcname=rel_esp, recursive=False)
                        except OSError:
                            continue
            tar_sha = sha256_file(tar_tmp)
            os.replace(tar_tmp, tar_dst)
            extra_artifacts["esp-files.tar"] = tar_sha
        except Exception:
            tar_tmp.unlink(missing_ok=True)
            raise
    else:
        esp_files_manifest = {}

    # Block-level GPT headers (`gpt-primary.bin`, `gpt-backup.bin`) & raw ESP image (`esp-partition.img`)
    blk_info = _detect_mounted_esp_devices(esp_root) if esp_root is not None else None
    target_whole_disk = disk_device or (Path(blk_info.whole_disk) if (blk_info and blk_info.whole_disk) else None)
    if target_whole_disk is not None:
        gpt_hashes = capture_gpt_from_device_or_image(target_whole_disk, backup_dir)
        if gpt_hashes:
            extra_artifacts.update(gpt_hashes)
        else:
            print(f"Note: no GPT backup, {target_whole_disk} is not readable or has no valid GPT.")
    bkp_inside_esp = False
    if esp_root is not None:
        try:
            real_esp = esp_root.resolve()
            bkp_inside_esp = real_bkp == real_esp or real_esp in real_bkp.parents
        except OSError:
            bkp_inside_esp = False
    if blk_info and blk_info.part_dev and not bkp_inside_esp:
        raw_sha = _capture_raw_esp_partition(blk_info.part_dev, backup_dir / "esp-partition.img")
        if raw_sha:
            extra_artifacts["esp-partition.img"] = raw_sha
        else:
            print("Note: no raw ESP image in this backup (partition unreadable, over 512 MiB, or too little free space).")

    restore_doc = (
        "# ESP & GPT Pre-Write Backup\n\n"
        "- Roll back UniXNU (or recover a formatted FAT32 ESP):\n"
        f"  `python3 tools/update.py rollback esp --esp <ESP_MOUNT> --from-backup {backup_dir} --execute`\n"
        "- Verify backup integrity:\n"
        "  `(cd <BACKUP_DIR> && shasum -a 256 -c SHA256SUMS)`\n"
    ).encode("utf-8")
    extra_artifacts["RESTORE.md"] = atomic_write_verified(backup_dir / "RESTORE.md", restore_doc)

    manifest = {
        "schema": 1,
        "kind": "esp",
        "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "files": files_manifest,
        "esp_files": esp_files_manifest,
        "artifacts": extra_artifacts,
        **meta,
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    m_sha = atomic_write_verified(backup_dir / "MANIFEST.json", manifest_bytes)

    sums_lines: List[str] = [f"{m_sha}  MANIFEST.json"]
    for aname, asha in sorted(extra_artifacts.items()):
        sums_lines.append(f"{asha}  {aname}")
    for rel, fsha in sorted(files_manifest.items()):
        sums_lines.append(f"{fsha}  files/{rel}")
    atomic_write_verified(backup_dir / "SHA256SUMS", ("\n".join(sums_lines) + "\n").encode("utf-8"))
    return backup_dir


def find_matching_boot_entry(
    efibootmgr_verbose: str,
    esp_info: EspBlockInfo,
    loader_path: str = UNIXNU_LOADER_EFI_PATH,
) -> Optional[str]:
    """Match a `BootXXXX` line in `efibootmgr -v` by BOTH target ESP partition identity AND loader path."""
    want_loader = loader_path.replace("/", "\\").lower()
    if not want_loader.startswith("\\"):
        want_loader = "\\" + want_loader

    hd_re = re.compile(
        r"HD\(\s*(\d+)\s*,\s*(GPT|MBR)\s*,\s*([0-9A-Fa-f-]+|0x[0-9A-Fa-f]+)\s*(?:,[^)]*)?\)",
        re.IGNORECASE,
    )
    file_re = re.compile(r"File\(\s*([^)]+?)\s*\)", re.IGNORECASE)

    for raw_line in efibootmgr_verbose.splitlines():
        m_boot = re.match(r"^Boot([0-9A-Fa-f]{4})\*?\s+", raw_line)
        if not m_boot:
            continue
        m_hd = hd_re.search(raw_line)
        if not m_hd:
            continue
        hd_part = int(m_hd.group(1))
        hd_scheme = m_hd.group(2).upper()
        hd_id = m_hd.group(3).strip().lower()

        # Verify partition identity matches the target ESP (never match another ESP!).
        if esp_info.part_uuid:
            if hd_scheme != "GPT" or hd_id != esp_info.part_uuid.lower():
                continue
            if esp_info.part_num is not None and hd_part != esp_info.part_num:
                continue
        elif esp_info.part_num is not None:
            if hd_part != esp_info.part_num:
                continue
            if esp_info.pt_uuid and hd_scheme == "MBR":
                if hd_id.lstrip("0x") != esp_info.pt_uuid.lower().lstrip("0x"):
                    continue
        else:
            continue

        # Verify loader path matches `\EFI\UniXNU\UniXNU.efi` (supports `File(\...)` and `/\EFI\...`).
        tail = raw_line[m_hd.end() :].strip()
        m_file = file_re.search(tail)
        if m_file:
            cand_loader = m_file.group(1).strip().replace("/", "\\").lower()
        else:
            # efibootmgr 18+ format: `HD(...)/\EFI\UniXNU\UniXNU.efi` followed by optional load-options
            raw_path = tail.lstrip("/")
            cand_loader = raw_path.split(None, 1)[0].split("\t", 1)[0].replace("/", "\\").lower()
        if not cand_loader.startswith("\\"):
            cand_loader = "\\" + cand_loader
        if cand_loader == want_loader:
            return m_boot.group(1).upper()
    return None


def resolve_linux_esp_block_info(
    esp_root: Path,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> EspBlockInfo:
    """Resolve `esp_root` mountpoint to `(part_dev, whole_disk, part_num, part_uuid)` on Linux."""
    src_res = runner(
        ["findmnt", "-no", "SOURCE", "--target", str(esp_root)],
        check=True,
        capture_output=True,
        text=True,
    )
    src = src_res.stdout.strip().splitlines()[0].split("[", 1)[0].strip()
    if not src:
        raise UpdateError(f"cannot determine block device for ESP {esp_root}")

    lsblk_res = runner(
        ["lsblk", "-ndo", "PKNAME,PARTN,PARTUUID,PTUUID", src],
        check=True,
        capture_output=True,
        text=True,
    )
    tokens = lsblk_res.stdout.strip().splitlines()[0].split() if lsblk_res.stdout.strip() else []
    pkname = tokens[0] if len(tokens) >= 1 and tokens[0] != "-" else ""
    partn_str = tokens[1] if len(tokens) >= 2 and tokens[1] != "-" else ""
    part_uuid = tokens[2].lower() if len(tokens) >= 3 and tokens[2] != "-" else None
    pt_uuid = tokens[3].lower() if len(tokens) >= 4 and tokens[3] != "-" else None

    part_num: Optional[int] = int(partn_str) if partn_str.isdigit() else None
    if part_num is None:
        part_file = Path("/sys/class/block") / Path(src).name / "partition"
        if part_file.is_file():
            part_num = int(part_file.read_text(encoding="utf-8").strip())
    whole_disk = f"/dev/{pkname}" if pkname and not pkname.startswith("/dev/") else (pkname or None)
    if not part_uuid and part_num is None:
        raise UpdateError(f"cannot resolve GPT PARTUUID or partition number for {src}")
    return EspBlockInfo(
        part_dev=src,
        whole_disk=whole_disk,
        part_num=part_num,
        part_uuid=part_uuid,
        pt_uuid=pt_uuid,
        fstype="vfat",
    )


def arm_linux_bootnext(
    esp_root: Path,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    which: Callable[[str], Optional[str]] = shutil.which,
    system_name: Optional[str] = None,
    esp_info_override: Optional[EspBlockInfo] = None,
) -> Optional[str]:
    """Arm one-shot UEFI BootNext matching BOTH target ESP partition and `\\EFI\\UniXNU\\UniXNU.efi`."""
    active_sys = system_name or platform.system()
    if active_sys != "Linux" or which("efibootmgr") is None:
        return None
    if esp_info_override is not None:
        esp_info = esp_info_override
    else:
        if which("findmnt") is None or which("lsblk") is None:
            raise UpdateError("findmnt and lsblk are required to match target ESP for BootNext")
        esp_info = resolve_linux_esp_block_info(esp_root, runner=runner)

    efi_out = runner(
        ["efibootmgr", "-v"], check=True, capture_output=True, text=True
    ).stdout
    boot_num = find_matching_boot_entry(efi_out, esp_info, UNIXNU_LOADER_EFI_PATH)
    if not boot_num:
        if not esp_info.whole_disk or esp_info.part_num is None:
            raise UpdateError(
                f"no BootXXXX entry matches target ESP ({esp_info.part_dev}) and cannot determine disk/part to create one"
            )
        runner(
            [
                "efibootmgr",
                "--create-only",
                "--disk",
                esp_info.whole_disk,
                "--part",
                str(esp_info.part_num),
                "--label",
                "UniXNU (macOS)",
                "--loader",
                UNIXNU_LOADER_EFI_PATH,
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        efi_out = runner(
            ["efibootmgr", "-v"], check=True, capture_output=True, text=True
        ).stdout
        boot_num = find_matching_boot_entry(efi_out, esp_info, UNIXNU_LOADER_EFI_PATH)
    if not boot_num:
        raise UpdateError(
            f"could not find or create 'UniXNU (macOS)' UEFI boot entry for ESP {esp_info.part_dev}"
        )
    runner(["efibootmgr", "--bootnext", boot_num], check=True, capture_output=True, text=True)
    return boot_num


def execute_esp_plan(
    plan: EspUpdatePlan,
    *,
    backup_root: Path,
    arm_bootnext: bool,
    disk_device: Optional[Path] = None,
) -> Optional[Path]:
    if plan.free_bytes < plan.required_bytes:
        raise UpdateError(
            f"insufficient free space on ESP ({fmt_mib(plan.free_bytes)} free, "
            f"need {fmt_mib(plan.required_bytes)} incl. staging & 8 MiB headroom)"
        )

    changed_items = [it for it in plan.items if it.action != "unchanged"]
    if not changed_items and not plan.kernel_round_active:
        print("\nAll ESP components match SHA-256; nothing to write.")
        if arm_bootnext:
            num = arm_linux_bootnext(plan.esp_root)
            if num:
                print(f"Armed one-shot BootNext={num} (BootOrder untouched).")
        return None

    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    backup_dir = backup_root / f"esp-{ts}"
    seq = 1
    while backup_dir.exists():
        backup_dir = backup_root / f"esp-{ts}-{seq}"
        seq += 1
    _backup_directory_verified(
        plan.unixnu_dir,
        backup_dir,
        {"profile": plan.profile},
        esp_root=plan.esp_root,
        disk_device=disk_device,
    )
    print(f"\nBacked up existing ESP/GPT state -> {backup_dir}")

    dst_dir = plan.unixnu_dir
    dst_dir.mkdir(parents=True, exist_ok=True)
    txn_path = dst_dir / TXN_FILENAME
    live_payloads = dst_dir / "Payloads"
    prev_payloads = dst_dir / "Payloads.prev"

    # 1. Establish write-ahead transaction & verified `.prev` fallback BEFORE touching live `Payloads/`.
    prev_snap: Optional[Dict[str, Optional[str]]] = None
    if plan.reuse_prev_kernel:
        if plan.pending_txn and isinstance(plan.pending_txn.get("prev_snapshot"), dict):
            prev_snap = plan.pending_txn["prev_snapshot"]
            if not _verify_snapshot_dir(prev_payloads, prev_snap):
                raise UpdateError("Payloads.prev failed SHA-256 verification against interrupted transaction")
        elif coherent_kernel_set_exists(prev_payloads):
            prev_snap = _snapshot_kernel_dir(prev_payloads)
        else:
            raise UpdateError("Payloads.prev is not a coherent fallback kernel set")
    elif plan.rotate_kernel_to_prev:
        prev_snap = _snapshot_kernel_dir(live_payloads)

    prev_loader_sha = (
        plan.pending_txn.get("prev_loader_sha")
        if (plan.pending_txn and plan.pending_txn.get("prev_loader_sha"))
        else (sha256_file(dst_dir / "UniXNU.efi") if plan.rotate_loader_to_prev else None)
    )
    prev_driver_sha = (
        plan.pending_txn.get("prev_driver_sha")
        if (plan.pending_txn and plan.pending_txn.get("prev_driver_sha"))
        else (sha256_file(dst_dir / "Drivers" / "DarwinBoot.efi") if plan.rotate_driver_to_prev else None)
    )

    txn_record = {
        "schema": 1,
        "state": "in_progress",
        "profile": plan.profile,
        "prev_snapshot": prev_snap,
        "prev_args": plan.prev_args,
        "prev_loader_sha": prev_loader_sha,
        "prev_driver_sha": prev_driver_sha,
    }
    atomic_write_verified(
        txn_path, (json.dumps(txn_record, indent=2, sort_keys=True) + "\n").encode("utf-8")
    )

    if plan.rotate_loader_to_prev:
        atomic_write_verified(
            dst_dir / "UniXNU.prev.efi", (dst_dir / "UniXNU.efi").read_bytes()
        )
    if plan.rotate_driver_to_prev:
        atomic_write_verified(
            dst_dir / "Drivers" / "DarwinBoot.prev.efi",
            (dst_dir / "Drivers" / "DarwinBoot.efi").read_bytes(),
        )
    if plan.rotate_kernel_to_prev:
        prev_payloads.mkdir(parents=True, exist_ok=True)
        for name in KERNEL_SIDECARS:
            src_f = live_payloads / name
            dst_f = prev_payloads / name
            if src_f.is_file():
                atomic_write_verified(dst_f, src_f.read_bytes())
            elif dst_f.exists():
                # Remove stale optional sidecars (e.g. .gpuaddon) so DarwinBoot never sees a mismatch.
                dst_f.unlink()
        if not _verify_snapshot_dir(prev_payloads, prev_snap):
            raise UpdateError("Payloads.prev verification failed after rotation")

    # 2. If `Payloads.prev/` is valid (`has_prev_kernel_after`), publish `unixnu.toml` (with `macos-prev`!)
    #    BEFORE mutating `Payloads/*`, so even an immediate interruption leaves `macos-prev` selectable in menu!
    config_item = next((it for it in plan.items if it.role == "config"), None)
    config_written_early = False
    if plan.has_prev_kernel_after and config_item is not None and config_item.new_bytes is not None:
        if config_item.action != "unchanged" or plan.kernel_round_active:
            got_cfg_sha = atomic_write_verified(dst_dir / config_item.rel_path, config_item.new_bytes)
            if got_cfg_sha != config_item.new_sha:
                raise UpdateError("unexpected digest after writing unixnu.toml")
            config_written_early = True

    # 3. Commit loader/driver and the coherent kernel round (`KC + ADT + trustcache + addon + menu`).
    for it in plan.items:
        if it.role == "config":
            continue
        in_round = plan.kernel_round_active and it.role in KERNEL_ROUND_ROLES
        if it.action == "unchanged" and not in_round:
            continue
        target = dst_dir / it.rel_path
        if it.action == "remove":
            target.unlink(missing_ok=True)
        elif it.new_bytes is not None:
            if it.action == "unchanged" and target.is_file() and sha256_file(target) == it.new_sha:
                continue
            got_sha = atomic_write_verified(target, it.new_bytes)
            if got_sha != it.new_sha:
                raise UpdateError(f"unexpected digest after writing {target}")

    if not config_written_early and config_item is not None and config_item.new_bytes is not None:
        if config_item.action != "unchanged" or plan.kernel_round_active:
            got_cfg_sha = atomic_write_verified(dst_dir / config_item.rel_path, config_item.new_bytes)
            if got_cfg_sha != config_item.new_sha:
                raise UpdateError("unexpected digest after writing unixnu.toml")

    # 4. Verify complete post-update kernel bundle coherence before closing the transaction.
    if not coherent_kernel_set_exists(live_payloads):
        raise UpdateError(f"post-update kernel bundle in {live_payloads} failed coherence verification")
    if config_item is not None and config_item.new_sha is not None:
        if sha256_file(dst_dir / "unixnu.toml") != config_item.new_sha:
            raise UpdateError("post-update unixnu.toml SHA-256 mismatch")

    txn_path.unlink(missing_ok=True)
    if hasattr(os, "sync"):
        os.sync()

    print(
        f"Updated {len(changed_items)} ESP component(s) atomically (SHA-256 verified). "
        "APFS Data and BootOrder were not touched."
    )
    if arm_bootnext:
        num = arm_linux_bootnext(plan.esp_root)
        if num:
            print(f"Armed one-shot BootNext={num} (BootOrder untouched).")
    return backup_dir


def rollback_esp(
    esp_root: Path,
    *,
    config_template: Path,
    from_backup: Optional[Path],
    execute: bool,
    arm_bootnext: bool,
) -> None:
    if not esp_root.is_dir():
        raise UpdateError(f"ESP path does not exist or is not a directory: {esp_root}")
    dst_dir = esp_root / "EFI" / "UniXNU"
    if from_backup is None and not dst_dir.is_dir():
        raise UpdateError(f"no UniXNU installation found at {dst_dir}")

    restores: List[Tuple[Path, str, bytes]] = []  # (base_dir, display_rel, data)
    removals: List[Tuple[Path, str]] = []
    kept: List[str] = []

    if from_backup is not None:
        manifest_path = from_backup / "MANIFEST.json"
        if not manifest_path.is_file():
            raise UpdateError(f"backup directory lacks MANIFEST.json: {from_backup}")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        files_map: Dict[str, str] = manifest.get("files", {})
        esp_tar = from_backup / "esp-files.tar"
        esp_files_map: Dict[str, str] = manifest.get("esp_files", {})
        if not files_map and not (esp_tar.is_file() and esp_files_map):
            raise UpdateError(f"backup MANIFEST.json contains no files to restore: {from_backup}")

        for rel, expected_sha in sorted(files_map.items()):
            bfile = from_backup / "files" / rel
            if not bfile.is_file():
                raise UpdateError(f"backup file missing: {bfile}")
            data = bfile.read_bytes()
            if sha256_bytes(data) != expected_sha:
                raise UpdateError(f"backup file corrupted (SHA-256 mismatch): {bfile}")
            restores.append((dst_dir / rel, rel, data))

        # Recover non-UniXNU ESP boot files (e.g. on a wiped/reformatted FAT32 volume) from `esp-files.tar`.
        if esp_tar.is_file() and esp_files_map:
            expected_tar_sha = manifest.get("artifacts", {}).get("esp-files.tar")
            if expected_tar_sha and sha256_file(esp_tar) != expected_tar_sha:
                raise UpdateError(f"backup archive corrupted (SHA-256 mismatch): {esp_tar}")
            with tarfile.open(esp_tar, "r") as tf:
                for rel_esp, want_sha in sorted(esp_files_map.items()):
                    if rel_esp.lower().startswith("efi/unixnu/"):
                        continue
                    target_f = esp_root / rel_esp
                    if target_f.is_file():
                        # Another system may have updated its own loader or kernel since this backup.
                        # Rolling back UniXNU must not undo that, so only missing files are recovered.
                        if sha256_file(target_f) != want_sha:
                            kept.append(rel_esp)
                        continue
                    try:
                        fobj = tf.extractfile(rel_esp)
                    except KeyError:
                        fobj = None
                    if fobj is None:
                        raise UpdateError(f"backup archive missing member {rel_esp}")
                    data = fobj.read()
                    if sha256_bytes(data) != want_sha:
                        raise UpdateError(f"backup archive member SHA-256 mismatch: {rel_esp}")
                    restores.append((target_f, f"../{rel_esp}", data))

        # Any currently installed managed file absent from the backup snapshot is removed.
        for candidate_rel in (
            "Payloads/kc-x1e.macho.gpuaddon",
            "Payloads.prev/kc-x1e.macho",
            "Payloads.prev/kc-x1e.macho.adt",
            "Payloads.prev/kc-x1e.macho.trustcache",
            "Payloads.prev/kc-x1e.macho.gpuaddon",
            "UniXNU.prev.efi",
            "Drivers/DarwinBoot.prev.efi",
        ):
            if candidate_rel not in files_map and (dst_dir / candidate_rel).is_file():
                removals.append((dst_dir / candidate_rel, candidate_rel))
        source_desc = f"backup snapshot {from_backup}"
    else:
        prev_payloads = dst_dir / "Payloads.prev"
        has_prev_kc = coherent_kernel_set_exists(prev_payloads)
        prev_loader = dst_dir / "UniXNU.prev.efi"
        prev_driver = dst_dir / "Drivers" / "DarwinBoot.prev.efi"
        if not (has_prev_kc or prev_loader.is_file() or prev_driver.is_file()):
            raise UpdateError(
                f"no on-ESP `.prev` rollback payloads found under {dst_dir}; "
                "pass --from-backup <build/update-backup/esp-...> instead"
            )
        if prev_loader.is_file():
            data = prev_loader.read_bytes()
            verify_pe_arm64(data, "UniXNU.prev.efi")
            restores.append((dst_dir / "UniXNU.efi", "UniXNU.efi", data))
        if prev_driver.is_file():
            data = prev_driver.read_bytes()
            verify_pe_arm64(data, "DarwinBoot.prev.efi")
            restores.append((dst_dir / "Drivers" / "DarwinBoot.efi", "Drivers/DarwinBoot.efi", data))
        if has_prev_kc:
            for name in KERNEL_SIDECARS:
                pfile = prev_payloads / name
                if pfile.is_file():
                    restores.append((dst_dir / "Payloads" / name, f"Payloads/{name}", pfile.read_bytes()))
                elif (dst_dir / "Payloads" / name).is_file():
                    removals.append((dst_dir / "Payloads" / name, f"Payloads/{name}"))
            # Refresh unixnu.toml preserving user entries/machine args and keeping `macos-prev` valid.
            installed_toml = (
                (dst_dir / "unixnu.toml").read_text(encoding="utf-8")
                if (dst_dir / "unixnu.toml").is_file()
                else None
            )
            template_text = (
                config_template.read_text(encoding="utf-8")
                if config_template.is_file()
                else (installed_toml or "")
            )
            prev_adt = prev_payloads / "kc-x1e.macho.adt"
            detected_cpus = adt_cpu_count(prev_adt.read_bytes()) if prev_adt.is_file() else None
            if template_text:
                existing_prev_args: Optional[str] = None
                if installed_toml:
                    _, iblks = _split_toml_preamble_and_entries(installed_toml)
                    pblk = next((b for b in iblks if b.entry_id == PREV_ENTRY_ID and b.args), None)
                    if pblk:
                        existing_prev_args = pblk.args
                toml_str = synthesize_unixnu_toml(
                    template_text,
                    installed_toml,
                    preserve_boot=True,
                    has_prev_kernel=True,
                    has_wifi_updater=wifi_updater_bundle_exists(dst_dir),
                    prev_args_override=existing_prev_args,
                    adt_cpus=detected_cpus,
                )
                restores.append((dst_dir / "unixnu.toml", "unixnu.toml", toml_str.encode("utf-8")))
        source_desc = f"on-ESP .prev fallback slots in {dst_dir}"

    print(f"ESP rollback source: {source_desc}")
    diffs = 0
    for target_p, disp_rel, data in restores:
        old_sha = sha256_file(target_p) if target_p.is_file() else None
        new_sha = sha256_bytes(data)
        state = "unchanged" if old_sha == new_sha else "restore"
        if state != "unchanged":
            diffs += 1
        print(f"  [{state:<9}] {disp_rel:<34} {short_sha(old_sha)} -> {short_sha(new_sha)}")
    for _, disp_rel in removals:
        diffs += 1
        print(f"  [{'remove':<9}] {disp_rel}")
    for rel_esp in kept:
        print(f"  [{'kept':<9}] ../{rel_esp} (changed by another system since the backup)")

    if not execute:
        print("\nRead-only rollback plan. Add --execute to apply rollback.")
        return

    txn_file = dst_dir / TXN_FILENAME
    if diffs == 0 and not txn_file.exists():
        print("\nESP already matches rollback target; nothing to write.")
        return

    dst_dir.mkdir(parents=True, exist_ok=True)
    for target_p, _, data in restores:
        if not target_p.is_file() or sha256_file(target_p) != sha256_bytes(data):
            atomic_write_verified(target_p, data)
    for target_p, _ in removals:
        target_p.unlink(missing_ok=True)
    # Clean up any leftover `.NEW` staging files and pending transaction marker after coherent restore.
    if dst_dir.is_dir():
        for stale_new in list(dst_dir.rglob("*.NEW")):
            stale_new.unlink(missing_ok=True)
    txn_file.unlink(missing_ok=True)
    if hasattr(os, "sync"):
        os.sync()
    print(f"\nRolled back {diffs} ESP component(s) atomically (SHA-256 verified).")
    if arm_bootnext:
        num = arm_linux_bootnext(esp_root)
        if num:
            print(f"Armed one-shot BootNext={num} (BootOrder untouched).")


# ---------------------------------------------------------------------------
# macOS userland incremental update & rollback (local `--root` or SSH `--target`)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class MacComponentSpec:
    name: str
    src_rel: str  # relative to repo ROOT
    dst_rel: str  # relative to macOS root `/`
    is_dir: bool
    mode: int
    codesign_id: Optional[str] = None
    codesign_4k: bool = False
    publish_touch_rel: Optional[str] = None


MACOS_COMPONENTS: Tuple[MacComponentSpec, ...] = (
    MacComponentSpec(
        name="native-metal",
        src_rel="build/stage4-native-metal/NativeAdrenoMetalV2.bundle",
        dst_rel="Library/GPUBundles/NativeAdrenoMetalV2.bundle",
        is_dir=True,
        mode=0o755,
        codesign_id="org.x1e.NativeAdrenoMetalV2",
        codesign_4k=True,
        publish_touch_rel="Library/GPUBundles/NativeAdrenoMetal.publish",
    ),
    MacComponentSpec(
        name="audio-hal",
        src_rel="build/stage5-audio/X1EAudio.driver",
        dst_rel="Library/Audio/Plug-Ins/HAL/X1EAudio.driver",
        is_dir=True,
        mode=0o755,
        codesign_id="org.x1e.X1EAudio",
    ),
    MacComponentSpec(
        name="vt-encoderd",
        src_rel="build/stage5-video/x1e-vt-encoderd",
        dst_rel="usr/local/libexec/x1e-vt-encoderd",
        is_dir=False,
        mode=0o755,
        codesign_id="org.x1e.vt-encoderd",
    ),
    MacComponentSpec(
        name="bluetool",
        src_rel="build/stage5-bt/x1e-bluetool",
        dst_rel="usr/local/libexec/x1e-bluetool",
        is_dir=False,
        mode=0o755,
        codesign_id="org.x1e.bluetool",
    ),
    MacComponentSpec(
        name="bluetool-plist",
        src_rel="tools/stage5-bt/org.x1e.bluetool.plist",
        dst_rel="Library/LaunchDaemons/org.x1e.bluetool.plist",
        is_dir=False,
        mode=0o644,
    ),
    MacComponentSpec(
        name="absentd",
        src_rel="build/stage4-absentd/x1e-absentd",
        dst_rel="usr/local/libexec/x1e-absentd",
        is_dir=False,
        mode=0o755,
        codesign_id="org.x1e.absentd",
    ),
    MacComponentSpec(
        name="dp0d",
        src_rel="build/stage1-kc/x1e-dp0d",
        dst_rel="usr/local/libexec/x1e-dp0d",
        is_dir=False,
        mode=0o755,
        codesign_id="org.x1e.dp0d",
    ),
)


def _copy_entry(src: Path, dst: Path, mode: int) -> None:
    if dst.exists() or dst.is_symlink():
        if dst.is_dir() and not dst.is_symlink():
            shutil.rmtree(dst)
        else:
            dst.unlink()
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        shutil.copytree(
            src,
            dst,
            symlinks=True,
            ignore=shutil.ignore_patterns(".DS_Store"),
        )
        for r, dirs, files in os.walk(dst):
            rp = Path(r)
            os.chmod(rp, 0o755)
            for d in dirs:
                dp = rp / d
                if not dp.is_symlink():
                    os.chmod(dp, 0o755)
            for f in files:
                fp = rp / f
                if not fp.is_symlink():
                    st = fp.stat()
                    os.chmod(fp, 0o755 if (st.st_mode & 0o111) else 0o644)
    else:
        shutil.copy2(src, dst)
        os.chmod(dst, mode)


def _maybe_codesign(path: Path, spec: MacComponentSpec, run_codesign: bool) -> None:
    if not run_codesign or not spec.codesign_id:
        return
    if platform.system() != "Darwin" or shutil.which("codesign") is None:
        return
    cmd = ["codesign", "--force", "--sign", "-", "--timestamp=none"]
    if spec.codesign_4k:
        cmd += ["--pagesize", "4096"]
    cmd += ["--identifier", spec.codesign_id, str(path)]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(
        ["codesign", "--verify", "--strict", str(path)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def update_macos_local(
    macos_root: Path,
    *,
    repo_root: Path,
    selected: Optional[Sequence[str]],
    execute: bool,
    run_codesign: bool,
) -> Optional[Path]:
    if not macos_root.is_dir():
        raise UpdateError(f"macOS root directory not found: {macos_root}")
    wanted = set(selected) if selected else {c.name for c in MACOS_COMPONENTS}
    unknown = wanted - {c.name for c in MACOS_COMPONENTS}
    if unknown:
        raise UpdateError(f"unknown macOS component(s): {', '.join(sorted(unknown))}")

    plan_rows: List[Tuple[MacComponentSpec, str, Optional[str], Optional[str], Optional[Path]]] = []
    # If running on Darwin with codesign enabled, prepare pre-signed copies in a temp dir so
    # candidate SHA-256 matches the installed post-codesign tree deterministically across reruns!
    with tempfile.TemporaryDirectory() as stage_tmp:
        stage_root = Path(stage_tmp)
        for spec in MACOS_COMPONENTS:
            if spec.name not in wanted:
                continue
            src = repo_root / spec.src_rel
            dst = macos_root / spec.dst_rel
            if not src.exists():
                plan_rows.append((spec, "not-built", None, None, None))
                continue
            prepared = stage_root / spec.name / src.name
            _copy_entry(src, prepared, spec.mode)
            _maybe_codesign(prepared, spec, run_codesign)
            new_sha = sha256_tree(prepared)
            old_sha = sha256_tree(dst) if dst.exists() else None
            if old_sha is None:
                action = "install"
            elif old_sha == new_sha:
                action = "unchanged"
            else:
                action = "update"
            plan_rows.append((spec, action, old_sha, new_sha, prepared))

        print(f"macOS userland target: {macos_root}")
        for spec, action, old_sha, new_sha, _ in plan_rows:
            print(
                f"  [{action:<9}] /{spec.dst_rel:<50} "
                f"{short_sha(old_sha)} -> {short_sha(new_sha)}"
            )

        actionable = [row for row in plan_rows if row[1] in ("install", "update")]
        if not execute:
            print(
                "\nRead-only macOS userland update plan. Add --execute to apply; "
                "user home directories and XnuCpuMetal.bundle are untouched."
            )
            return None

        if not actionable:
            print("\nAll built macOS userland components match SHA-256; nothing to write.")
            return None

        ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        backup_dir = macos_root / MACOS_BACKUP_BASE_REL / f"userland-{ts}"
        while backup_dir.exists():
            ts = f"{ts}-1"
            backup_dir = macos_root / MACOS_BACKUP_BASE_REL / f"userland-{ts}"
        backup_dir.mkdir(parents=True, exist_ok=True)

        manifest_entries: Dict[str, dict] = {}
        for spec, action, old_sha, new_sha, prepared in actionable:
            assert prepared is not None and new_sha is not None
            dst = macos_root / spec.dst_rel
            existed = dst.exists()
            if existed:
                bpath = backup_dir / "files" / spec.dst_rel
                _copy_entry(dst, bpath, spec.mode)
                if sha256_tree(bpath) != old_sha:
                    raise UpdateError(f"backup SHA-256 mismatch for /{spec.dst_rel}")
            manifest_entries[spec.name] = {
                "dst_rel": spec.dst_rel,
                "is_dir": spec.is_dir,
                "mode": spec.mode,
                "existed": existed,
                "old_sha": old_sha,
                "new_sha": new_sha,
                "codesign_id": spec.codesign_id,
                "codesign_4k": spec.codesign_4k,
            }

        manifest = {
            "schema": 1,
            "kind": "macos-userland",
            "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "components": manifest_entries,
        }
        atomic_write_verified(
            backup_dir / "MANIFEST.json",
            (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"),
        )

        # Stage `.NEW` in destination parent, verify SHA-256, then swap into place.
        for spec, action, _, new_sha, prepared in actionable:
            assert prepared is not None and new_sha is not None
            dst = macos_root / spec.dst_rel
            staged = dst.parent / f".{dst.name}.NEW"
            _copy_entry(prepared, staged, spec.mode)
            if os.geteuid() == 0 and macos_root == Path("/"):
                subprocess.run(["chown", "-R", "root:wheel", str(staged)], check=True)
            if sha256_tree(staged) != new_sha:
                shutil.rmtree(staged, ignore_errors=True) if staged.is_dir() else staged.unlink(missing_ok=True)
                raise UpdateError(f"staged SHA-256 mismatch for {staged}")
            if spec.is_dir and dst.exists():
                old_tmp = dst.parent / f".{dst.name}.OLD"
                shutil.rmtree(old_tmp, ignore_errors=True)
                os.replace(dst, old_tmp)
                try:
                    os.replace(staged, dst)
                except Exception:
                    if not dst.exists() and old_tmp.exists():
                        os.replace(old_tmp, dst)
                    raise
                shutil.rmtree(old_tmp, ignore_errors=True)
            else:
                os.replace(staged, dst)
            if sha256_tree(dst) != new_sha:
                raise UpdateError(f"post-install SHA-256 mismatch for {dst}")
            if spec.publish_touch_rel:
                pub = macos_root / spec.publish_touch_rel
                pub.parent.mkdir(parents=True, exist_ok=True)
                pub.touch()
                if os.geteuid() == 0 and macos_root == Path("/"):
                    subprocess.run(["chown", "root:wheel", str(pub)], check=True)
                os.chmod(pub, 0o644)

        print(f"\nBacked up previous userland snapshot -> {backup_dir}")
        print(f"Updated {len(actionable)} macOS userland component(s) atomically (SHA-256 verified).")
        return backup_dir


def rollback_macos_local(
    macos_root: Path,
    *,
    from_backup: Optional[Path],
    execute: bool,
    run_codesign: bool,
) -> None:
    if from_backup is None:
        base = macos_root / MACOS_BACKUP_BASE_REL
        candidates = (
            sorted([d for d in base.iterdir() if d.is_dir() and (d / "MANIFEST.json").is_file()])
            if base.is_dir()
            else []
        )
        if not candidates:
            raise UpdateError(f"no userland backup snapshots found under {base}")
        from_backup = candidates[-1]

    manifest_path = from_backup / "MANIFEST.json"
    if not manifest_path.is_file():
        raise UpdateError(f"missing MANIFEST.json in {from_backup}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    comps: Dict[str, dict] = manifest.get("components", {})
    if not comps:
        raise UpdateError(f"backup snapshot contains no components: {from_backup}")

    print(f"macOS userland rollback snapshot: {from_backup}")
    diffs = 0
    for name, info in sorted(comps.items()):
        dst = macos_root / info["dst_rel"]
        cur_sha = sha256_tree(dst) if dst.exists() else None
        if info["existed"]:
            want_sha = info["old_sha"]
            state = "unchanged" if cur_sha == want_sha else "restore"
            if state != "unchanged":
                diffs += 1
            print(f"  [{state:<9}] /{info['dst_rel']:<50} {short_sha(cur_sha)} -> {short_sha(want_sha)}")
        else:
            state = "remove" if dst.exists() else "unchanged"
            if state != "unchanged":
                diffs += 1
            print(f"  [{state:<9}] /{info['dst_rel']}")

    if not execute:
        print("\nRead-only userland rollback plan. Add --execute to apply rollback.")
        return
    if diffs == 0:
        print("\nTarget userland already matches snapshot; nothing to write.")
        return

    for name, info in sorted(comps.items()):
        dst = macos_root / info["dst_rel"]
        if not info["existed"]:
            if dst.is_dir() and not dst.is_symlink():
                shutil.rmtree(dst)
            else:
                dst.unlink(missing_ok=True)
            continue
        bsrc = from_backup / "files" / info["dst_rel"]
        if not bsrc.exists():
            raise UpdateError(f"backup payload missing: {bsrc}")
        if sha256_tree(bsrc) != info["old_sha"]:
            raise UpdateError(f"backup payload SHA-256 corrupted: {bsrc}")
        staged = dst.parent / f".{dst.name}.ROLLBACK"
        _copy_entry(bsrc, staged, int(info.get("mode", 0o755)))
        spec = MacComponentSpec(
            name=name,
            src_rel="",
            dst_rel=info["dst_rel"],
            is_dir=bool(info.get("is_dir", False)),
            mode=int(info.get("mode", 0o755)),
            codesign_id=info.get("codesign_id"),
            codesign_4k=bool(info.get("codesign_4k", False)),
        )
        if run_codesign and spec.codesign_id and platform.system() == "Darwin" and shutil.which("codesign"):
            subprocess.run(
                ["codesign", "--verify", "--strict", str(staged)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        if os.geteuid() == 0 and macos_root == Path("/"):
            subprocess.run(["chown", "-R", "root:wheel", str(staged)], check=True)
        if spec.is_dir and dst.exists():
            old_tmp = dst.parent / f".{dst.name}.OLD"
            shutil.rmtree(old_tmp, ignore_errors=True)
            os.replace(dst, old_tmp)
            os.replace(staged, dst)
            shutil.rmtree(old_tmp, ignore_errors=True)
        else:
            os.replace(staged, dst)
        if sha256_tree(dst) != info["old_sha"]:
            raise UpdateError(f"post-rollback SHA-256 mismatch for /{info['dst_rel']}")
    print(f"\nRolled back {diffs} macOS userland component(s) from {from_backup.name}.")


def run_macos_via_ssh(
    target: str,
    *,
    ssh_key: Optional[Path],
    ssh_opts: Sequence[str],
    selected: Optional[Sequence[str]],
    execute: bool,
    is_rollback: bool,
    from_backup: Optional[str],
) -> int:
    """Ship built userland artifacts + this script over SSH to a running Yoga macOS host."""
    common_opts = ["-o", "ConnectTimeout=8"]
    for opt in ssh_opts:
        common_opts += ["-o", opt]
    if ssh_key is not None:
        common_opts += ["-i", str(ssh_key), "-o", "IdentitiesOnly=yes"]
    ssh_base = ["ssh", *common_opts]
    scp_base = ["scp", "-rq", *common_opts]

    remote_stage = "/tmp/x1e-update-remote"
    try:
        subprocess.run(
            [*ssh_base, target, f"rm -rf {remote_stage} && mkdir -p {remote_stage}/tools"],
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        raise UpdateError(f"SSH connection to {target} failed (exit {exc.returncode})") from exc

    try:
        subprocess.run(
            [
                *scp_base,
                str(Path(__file__).resolve()),
                str(ROOT / "tools" / "check-bootargs-len.py"),
                f"{target}:{remote_stage}/tools/",
            ],
            check=True,
        )
        if not is_rollback:
            wanted = set(selected) if selected else {c.name for c in MACOS_COMPONENTS}
            for spec in MACOS_COMPONENTS:
                if spec.name not in wanted:
                    continue
                local_src = ROOT / spec.src_rel
                if not local_src.exists():
                    continue
                remote_parent = f"{remote_stage}/{Path(spec.src_rel).parent.as_posix()}"
                subprocess.run([*ssh_base, target, f"mkdir -p {shlex.quote(remote_parent)}"], check=True)
                subprocess.run([*scp_base, str(local_src), f"{target}:{remote_parent}/"], check=True)

        remote_cmd = ["python3", f"{remote_stage}/tools/update.py"]
        if is_rollback:
            remote_cmd += ["rollback", "macos", "--root", "/"]
            if from_backup:
                remote_cmd += ["--from-backup", from_backup]
        else:
            remote_cmd += ["macos", "--root", "/"]
            if selected:
                remote_cmd += ["--components", ",".join(selected)]
        if execute:
            remote_cmd.append("--execute")
        quoted = " ".join(shlex.quote(part) for part in remote_cmd)
        if not execute:
            res = subprocess.run([*ssh_base, target, quoted])
            return res.returncode

        # Use non-interactive `sudo -n` when NOPASSWD is configured; otherwise allocate a TTY for `sudo`.
        nopass = subprocess.run([*ssh_base, target, "sudo -n true"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if nopass.returncode == 0:
            res = subprocess.run([*ssh_base, target, f"sudo -n {quoted}"])
        else:
            tty_flag = ["-t"] if sys.stdin.isatty() else []
            res = subprocess.run(["ssh", *tty_flag, *common_opts, target, f"sudo {quoted}"])
        return res.returncode
    except subprocess.CalledProcessError as exc:
        raise UpdateError(f"remote macOS staging failed on {target} (exit {exc.returncode})") from exc
    finally:
        subprocess.run([*ssh_base, target, f"rm -rf {remote_stage}"], check=False)


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="subcommand")

    # 1. `esp` subcommand
    p_esp = sub.add_parser("esp", help="Incrementally update <ESP>/EFI/UniXNU/ (read-only plan by default)")
    p_esp.add_argument("--esp", type=Path, help="Mounted FAT32 ESP / XBOOTLDR path (auto-detected on Linux)")
    p_esp.add_argument(
        "--kc-profile",
        default="legacy",
        choices=("legacy", "26C60", "26C60-control"),
        help="Kernel collection profile (default: legacy)",
    )
    p_esp.add_argument("--efi-dir", type=Path, default=ROOT / "build" / "efi")
    p_esp.add_argument("--kc-dir", type=Path, default=None)
    p_esp.add_argument("--config", type=Path, default=ROOT / "config" / "unixnu.toml")
    p_esp.add_argument("--machine-env", type=Path, default=ROOT / "config" / "machine.env")
    p_esp.add_argument("--backup-dir", type=Path, default=ROOT / "build" / "update-backup")
    p_esp.add_argument(
        "--disk-device",
        type=Path,
        default=None,
        help="Optional parent GPT disk/image for pre-write GPT header backup (auto-detected when mounted)",
    )
    p_esp.add_argument(
        "--reset-config",
        action="store_true",
        help="Do not preserve installed [boot] timeout/default settings in unixnu.toml",
    )
    p_esp.add_argument(
        "--no-bootnext",
        action="store_true",
        help="Do not arm one-shot UEFI BootNext via efibootmgr on Linux",
    )
    p_esp.add_argument(
        "--execute",
        action="store_true",
        help="Apply the update plan (without --execute, runs a read-only preview)",
    )

    # 2. `macos` subcommand
    p_mac = sub.add_parser("macos", help="Incrementally update macOS userland components (local or SSH)")
    p_mac.add_argument("--root", type=Path, default=Path("/"), help="Local macOS root path (default: /)")
    p_mac.add_argument("--target", help="Remote running Yoga macOS SSH target (e.g. user@yoga.local)")
    p_mac.add_argument("--ssh-key", type=Path, default=None, help="Optional SSH identity file for --target")
    p_mac.add_argument(
        "--ssh-opt",
        action="append",
        default=[],
        help="Extra ssh/scp -o option for --target (repeatable, e.g. StrictHostKeyChecking=accept-new)",
    )
    p_mac.add_argument(
        "--components",
        help="Comma-separated subset of components: " + ",".join(c.name for c in MACOS_COMPONENTS),
    )
    p_mac.add_argument(
        "--no-codesign",
        action="store_true",
        help="Skip ad-hoc codesign step (for offline/non-Darwin staging tests)",
    )
    p_mac.add_argument(
        "--execute",
        action="store_true",
        help="Apply the update plan (without --execute, runs a read-only preview)",
    )

    # 3. `rollback` subcommand
    p_rb = sub.add_parser("rollback", help="Roll back ESP or macOS userland components")
    p_rb.add_argument("domain", nargs="?", default="esp", choices=("esp", "macos"))
    p_rb.add_argument("--esp", type=Path, help="Mounted FAT32 ESP / XBOOTLDR path (for `rollback esp`)")
    p_rb.add_argument("--config", type=Path, default=ROOT / "config" / "unixnu.toml")
    p_rb.add_argument("--from-backup", type=Path, default=None, help="Specific backup snapshot directory")
    p_rb.add_argument("--root", type=Path, default=Path("/"), help="Local macOS root path (for `rollback macos`)")
    p_rb.add_argument("--target", help="Remote running Yoga macOS SSH target (for `rollback macos`)")
    p_rb.add_argument("--ssh-key", type=Path, default=None)
    p_rb.add_argument("--ssh-opt", action="append", default=[])
    p_rb.add_argument("--no-codesign", action="store_true")
    p_rb.add_argument("--no-bootnext", action="store_true")
    p_rb.add_argument(
        "--execute",
        action="store_true",
        help="Apply the rollback (without --execute, runs a read-only preview)",
    )
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw_args = list(argv if argv is not None else sys.argv[1:])
    if not raw_args or (raw_args[0].startswith("-") and raw_args[0] not in ("-h", "--help")):
        raw_args = ["esp", *raw_args]

    parser = build_parser()
    args = parser.parse_args(raw_args)
    if not args.subcommand:
        parser.print_help()
        return 2

    try:
        if args.subcommand == "esp":
            esp = args.esp or detect_esp_mount()
            if esp is None:
                raise UpdateError("ESP mountpoint not found; pass --esp <mountpoint>")
            kc_dir = args.kc_dir or resolve_kc_dir(args.efi_dir, args.kc_profile)
            plan = build_esp_plan(
                esp,
                efi_dir=args.efi_dir,
                kc_dir=kc_dir,
                config_path=args.config,
                machine_env_path=args.machine_env,
                profile=args.kc_profile,
                reset_config=args.reset_config,
            )
            print_esp_plan(plan)
            if not args.execute:
                print(
                    "\nRead-only update plan. Add --execute to apply updates; "
                    "APFS Data and other OS partitions are untouched."
                )
                return 0
            execute_esp_plan(
                plan,
                backup_root=args.backup_dir,
                arm_bootnext=not args.no_bootnext,
                disk_device=args.disk_device,
            )
            return 0

        if args.subcommand == "macos":
            selected = [s.strip() for s in args.components.split(",") if s.strip()] if args.components else None
            if args.target:
                key = args.ssh_key
                if key is None and "X1E_LAB_KEY" in os.environ:
                    key = Path(os.environ["X1E_LAB_KEY"])
                return run_macos_via_ssh(
                    args.target,
                    ssh_key=key,
                    ssh_opts=args.ssh_opt,
                    selected=selected,
                    execute=args.execute,
                    is_rollback=False,
                    from_backup=None,
                )
            update_macos_local(
                args.root,
                repo_root=ROOT,
                selected=selected,
                execute=args.execute,
                run_codesign=not args.no_codesign,
            )
            return 0

        if args.subcommand == "rollback":
            if args.domain == "esp":
                esp = args.esp or detect_esp_mount()
                if esp is None:
                    raise UpdateError("ESP mountpoint not found; pass --esp <mountpoint>")
                rollback_esp(
                    esp,
                    config_template=args.config,
                    from_backup=args.from_backup,
                    execute=args.execute,
                    arm_bootnext=not args.no_bootnext,
                )
                return 0

            if args.target:
                key = args.ssh_key
                if key is None and "X1E_LAB_KEY" in os.environ:
                    key = Path(os.environ["X1E_LAB_KEY"])
                return run_macos_via_ssh(
                    args.target,
                    ssh_key=key,
                    ssh_opts=args.ssh_opt,
                    selected=None,
                    execute=args.execute,
                    is_rollback=True,
                    from_backup=str(args.from_backup) if args.from_backup else None,
                )
            rollback_macos_local(
                args.root,
                from_backup=args.from_backup,
                execute=args.execute,
                run_codesign=not args.no_codesign,
            )
            return 0

    except UpdateError as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
