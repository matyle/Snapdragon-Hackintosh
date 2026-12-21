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
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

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
UPDATER_CMDLINE = (
    "rdinit=/init console=tty0 clk_ignore_unused pd_ignore_unused "
    "arm64.nopauth iommu.passthrough=0 deferred_probe_timeout=30"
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


# ---------------------------------------------------------------------------
# unixnu.toml synthesis (user [boot] preservation + automatic macos-prev entry)
# ---------------------------------------------------------------------------

def _extract_boot_settings(toml_text: str) -> Dict[str, str]:
    """Extract simple single-line scalar settings from `[boot]` in an installed unixnu.toml."""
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
        if key in ("timeout", "fallback_timeout", "default", "connect_all", "rotate"):
            val = rhs.split("#", 1)[0].strip()
            if val:
                found[key] = val
    return found


def _apply_boot_settings(template_text: str, settings: Dict[str, str]) -> str:
    if not settings:
        return template_text
    out: List[str] = []
    in_boot = False
    for line in template_text.splitlines():
        stripped = line.strip()
        if re.fullmatch(r"\[\s*boot\s*\]\s*(?:#.*)?", stripped):
            in_boot = True
            out.append(line)
            continue
        if stripped.startswith("["):
            in_boot = False
            out.append(line)
            continue
        if in_boot and "=" in stripped and not stripped.startswith("#"):
            key = stripped.split("=", 1)[0].strip()
            if key in settings:
                out.append(f"{key} = {settings[key]}")
                continue
        out.append(line)
    return "\n".join(out) + "\n"


def _strip_entry_by_id(toml_text: str, target_id: str) -> str:
    """Remove any existing `[[entry]]` block whose `id` equals `target_id`."""
    lines = toml_text.splitlines()
    blocks: List[Tuple[bool, List[str]]] = []
    cur: List[str] = []
    in_entry = False
    for line in lines:
        stripped = line.strip()
        if re.fullmatch(r"\[\[\s*entry\s*\]\]\s*(?:#.*)?", stripped):
            if cur:
                blocks.append((in_entry, cur))
            cur = [line]
            in_entry = True
        elif stripped.startswith("[") and not stripped.startswith("[[entry.") and not stripped.startswith("[entry."):
            if cur:
                blocks.append((in_entry, cur))
            cur = [line]
            in_entry = False
        else:
            cur.append(line)
    if cur:
        blocks.append((in_entry, cur))

    kept: List[str] = []
    for is_entry, blk in blocks:
        if is_entry:
            blk_id = None
            for bline in blk:
                m = re.match(r'^\s*id\s*=\s*"([^"]*)"', bline)
                if m:
                    blk_id = m.group(1)
                    break
            if blk_id == target_id:
                while kept and kept[-1].strip() == "":
                    kept.pop()
                continue
        kept.extend(blk)
    return "\n".join(kept).rstrip() + "\n"


def _find_entry_args(toml_text: str, preferred_id: str = "macos") -> Optional[str]:
    entries = BOOTARGS_MOD.parse_entries(toml_text)
    for eid, args in entries:
        if eid == preferred_id:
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
) -> str:
    text = _strip_entry_by_id(template_text, PREV_ENTRY_ID)
    text = _strip_entry_by_id(text, UPDATER_ENTRY_ID)
    if preserve_boot and installed_text:
        saved = _extract_boot_settings(installed_text)
        # Do not keep default = "macos-prev" if Payloads.prev will not exist.
        if not has_prev_kernel and saved.get("default") == f'"{PREV_ENTRY_ID}"':
            saved.pop("default", None)
        if not has_wifi_updater and saved.get("default") == f'"{UPDATER_ENTRY_ID}"':
            saved.pop("default", None)
        text = _apply_boot_settings(text, saved)

    extra_blocks: List[str] = []
    if has_prev_kernel:
        prev_args = prev_args_override
        if not prev_args and installed_text:
            try:
                prev_args = _find_entry_args(installed_text, "macos")
            except ValueError:
                prev_args = None
        if not prev_args:
            prev_args = _find_entry_args(text, "macos")
        if not prev_args:
            raise UpdateError("cannot determine boot-args for macos-prev fallback entry")

        extra_blocks.extend(
            [
                "# Automatic fallback to the previous working kernel snapshot rotated by tools/update.py.",
                "[[entry]]",
                f'id = "{PREV_ENTRY_ID}"',
                f'title = "{PREV_ENTRY_TITLE}"',
                'type = "xnu"',
                f'path = "{PREV_KERNEL_REL}"',
                f'args = "{prev_args}"',
                "enabled = true",
                "",
            ]
        )

    if has_wifi_updater:
        extra_blocks.extend(
            [
                "# On-ESP RAM Linux Wi-Fi Updater & Recovery environment.",
                "[[entry]]",
                f'id = "{UPDATER_ENTRY_ID}"',
                f'title = "{UPDATER_ENTRY_TITLE}"',
                'type = "linux"',
                f'path = "{UPDATER_KERNEL_REL}"',
                f'initrd = "{UPDATER_INITRD_REL}"',
                f'dtb = "{UPDATER_DTB_REL}"',
                f'args = "{UPDATER_CMDLINE}"',
                "enabled = true",
                "",
            ]
        )

    if extra_blocks:
        # Insert right before the first `type = "action"` entry (`exit` / `reset`) if present.
        lines = text.splitlines()
        insert_at = len(lines)
        entry_starts = [
            idx
            for idx, ln in enumerate(lines)
            if re.fullmatch(r"\[\[\s*entry\s*\]\]\s*(?:#.*)?", ln.strip())
        ]
        for pos, start_idx in enumerate(entry_starts):
            end_idx = entry_starts[pos + 1] if pos + 1 < len(entry_starts) else len(lines)
            if any(re.match(r'^\s*type\s*=\s*"action"', lines[i]) for i in range(start_idx, end_idx)):
                insert_at = start_idx
                break
        merged = lines[:insert_at] + extra_blocks + lines[insert_at:]
        text = "\n".join(merged).rstrip() + "\n"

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
    rotate_loader_to_prev: bool
    rotate_driver_to_prev: bool
    has_prev_kernel_after: bool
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

    dst_dir = esp_root / "EFI" / "UniXNU"
    live_payloads = dst_dir / "Payloads"
    prev_payloads = dst_dir / "Payloads.prev"
    installed_toml_path = dst_dir / "unixnu.toml"
    installed_toml = (
        installed_toml_path.read_text(encoding="utf-8") if installed_toml_path.is_file() else None
    )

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
            continue
        new_sha = sha256_bytes(new_data)
        new_size = len(new_data)
        if not live_exists:
            action = "install"
        elif old_sha == new_sha:
            action = "unchanged"
        else:
            action = "update"
        if action != "unchanged":
            if rel.startswith("Payloads/"):
                payload_changing = True
            elif role == "loader":
                loader_changing = live_exists
            elif role == "driver":
                driver_changing = live_exists
        items.append(EspPlanItem(role, rel, action, old_sha, new_sha, old_size, new_size, new_data))

    live_kernel_coherent = coherent_kernel_set_exists(live_payloads)
    prev_kernel_coherent = coherent_kernel_set_exists(prev_payloads)
    rotate_kernel_to_prev = payload_changing and live_kernel_coherent
    has_prev_kernel_after = rotate_kernel_to_prev or prev_kernel_coherent
    has_wifi_updater = all(
        (dst_dir / rel).is_file()
        for rel in (UPDATER_KERNEL_REL, UPDATER_INITRD_REL, UPDATER_DTB_REL)
    )

    synthesized_toml = synthesize_unixnu_toml(
        config_path.read_text(encoding="utf-8"),
        installed_toml,
        preserve_boot=not reset_config,
        has_prev_kernel=has_prev_kernel_after,
        has_wifi_updater=has_wifi_updater,
    )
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
            for name in (
                "kc-x1e.macho",
                "kc-x1e.macho.adt",
                "kc-x1e.macho.trustcache",
                "kc-x1e.macho.gpuaddon",
            )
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
        rotate_loader_to_prev=loader_changing,
        rotate_driver_to_prev=driver_changing,
        has_prev_kernel_after=has_prev_kernel_after,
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
    if plan.rotate_kernel_to_prev:
        print("  [rotate   ] Payloads/kc-x1e.macho*             -> Payloads.prev/kc-x1e.macho*")
    if plan.rotate_loader_to_prev:
        print("  [rotate   ] UniXNU.efi                         -> UniXNU.prev.efi")
    if plan.rotate_driver_to_prev:
        print("  [rotate   ] Drivers/DarwinBoot.efi             -> Drivers/DarwinBoot.prev.efi")
    if plan.has_prev_kernel_after:
        print(f"  [fallback ] unixnu.toml entry '{PREV_ENTRY_ID}' -> {PREV_KERNEL_REL}")


def _backup_directory_verified(src_dir: Path, backup_dir: Path, meta: dict) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    files_manifest: Dict[str, str] = {}
    if src_dir.is_dir():
        bkp_resolved = backup_dir.resolve()
        for root, dirs, files in os.walk(src_dir):
            root_p = Path(root)
            dirs[:] = sorted(
                d
                for d in dirs
                if not (root_p == src_dir and d == "Updater")
                and (root_p / d).resolve() != bkp_resolved
            )
            files.sort()
            for name in files:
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
    manifest = {
        "schema": 1,
        "kind": "esp",
        "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "files": files_manifest,
        **meta,
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    atomic_write_verified(backup_dir / "MANIFEST.json", manifest_bytes)
    return backup_dir


def arm_linux_bootnext(esp_root: Path) -> Optional[str]:
    """Arm one-shot UEFI BootNext on native Linux without ever modifying BootOrder."""
    if platform.system() != "Linux" or shutil.which("efibootmgr") is None:
        return None
    out = subprocess.check_output(["efibootmgr", "-v"], text=True, stderr=subprocess.STDOUT)
    boot_num = None
    for line in out.splitlines():
        if r"\efi\unixnu\unixnu.efi" in line.lower():
            m = re.match(r"^Boot([0-9A-Fa-f]{4})", line)
            if m:
                boot_num = m.group(1)
                break
    if not boot_num and shutil.which("findmnt") and shutil.which("lsblk"):
        src = subprocess.check_output(
            ["findmnt", "-no", "SOURCE", str(esp_root)], text=True
        ).strip()
        pkname = subprocess.check_output(["lsblk", "-no", "PKNAME", src], text=True).strip()
        part_file = Path("/sys/class/block") / Path(src).name / "partition"
        if pkname and part_file.is_file():
            part = part_file.read_text(encoding="utf-8").strip()
            subprocess.run(
                [
                    "efibootmgr",
                    "--create-only",
                    "--disk",
                    f"/dev/{pkname}",
                    "--part",
                    part,
                    "--label",
                    "UniXNU (macOS)",
                    "--loader",
                    r"\EFI\UniXNU\UniXNU.efi",
                ],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            out = subprocess.check_output(["efibootmgr", "-v"], text=True)
            for line in out.splitlines():
                if r"\efi\unixnu\unixnu.efi" in line.lower():
                    m = re.match(r"^Boot([0-9A-Fa-f]{4})", line)
                    if m:
                        boot_num = m.group(1)
                        break
    if not boot_num:
        raise UpdateError("could not find or create 'UniXNU (macOS)' UEFI boot entry")
    subprocess.run(["efibootmgr", "--bootnext", boot_num], check=True, stdout=subprocess.DEVNULL)
    return boot_num


def execute_esp_plan(
    plan: EspUpdatePlan,
    *,
    backup_root: Path,
    arm_bootnext: bool,
) -> Optional[Path]:
    if plan.free_bytes < plan.required_bytes:
        raise UpdateError(
            f"insufficient free space on ESP ({fmt_mib(plan.free_bytes)} free, "
            f"need {fmt_mib(plan.required_bytes)} incl. staging & 8 MiB headroom)"
        )

    changed_items = [it for it in plan.items if it.action != "unchanged"]
    if not changed_items:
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
    _backup_directory_verified(plan.unixnu_dir, backup_dir, {"profile": plan.profile})
    print(f"\nBacked up existing EFI/UniXNU -> {backup_dir}")

    dst_dir = plan.unixnu_dir
    # 1. Rotate `.prev` fallback snapshots BEFORE overwriting live payloads.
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
        live_payloads = dst_dir / "Payloads"
        prev_payloads = dst_dir / "Payloads.prev"
        prev_payloads.mkdir(parents=True, exist_ok=True)
        sidecars = (
            "kc-x1e.macho",
            "kc-x1e.macho.adt",
            "kc-x1e.macho.trustcache",
            "kc-x1e.macho.gpuaddon",
        )
        for name in sidecars:
            src_f = live_payloads / name
            dst_f = prev_payloads / name
            if src_f.is_file():
                atomic_write_verified(dst_f, src_f.read_bytes())
            elif dst_f.exists():
                # Remove stale optional sidecars (e.g. .gpuaddon) so DarwinBoot never sees a mismatch.
                dst_f.unlink()

    # 2. Stage and atomically commit changed files; write unixnu.toml last after payloads settle.
    ordered = sorted(changed_items, key=lambda it: 1 if it.role == "config" else 0)
    for it in ordered:
        target = dst_dir / it.rel_path
        if it.action == "remove":
            target.unlink(missing_ok=True)
        elif it.new_bytes is not None:
            got_sha = atomic_write_verified(target, it.new_bytes)
            if got_sha != it.new_sha:
                raise UpdateError(f"unexpected digest after writing {target}")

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
    dst_dir = esp_root / "EFI" / "UniXNU"
    if not dst_dir.is_dir():
        raise UpdateError(f"no UniXNU installation found at {dst_dir}")

    restores: List[Tuple[str, bytes]] = []
    removals: List[str] = []

    if from_backup is not None:
        manifest_path = from_backup / "MANIFEST.json"
        if not manifest_path.is_file():
            raise UpdateError(f"backup directory lacks MANIFEST.json: {from_backup}")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        files_map: Dict[str, str] = manifest.get("files", {})
        if not files_map:
            raise UpdateError(f"backup MANIFEST.json contains no files to restore: {from_backup}")
        for rel, expected_sha in sorted(files_map.items()):
            bfile = from_backup / "files" / rel
            if not bfile.is_file():
                raise UpdateError(f"backup file missing: {bfile}")
            data = bfile.read_bytes()
            if sha256_bytes(data) != expected_sha:
                raise UpdateError(f"backup file corrupted (SHA-256 mismatch): {bfile}")
            restores.append((rel, data))
        # Any currently installed managed file absent from the backup snapshot is removed.
        for candidate_rel in (
            "Payloads/kc-x1e.macho.gpuaddon",
            "Payloads.prev/kc-x1e.macho",
            "Payloads.prev/kc-x1e.macho.adt",
            "Payloads.prev/kc-x1e.macho.trustcache",
            "Payloads.prev/kc-x1e.macho.gpuaddon",
        ):
            if candidate_rel not in files_map and (dst_dir / candidate_rel).is_file():
                removals.append(candidate_rel)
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
            restores.append(("UniXNU.efi", data))
        if prev_driver.is_file():
            data = prev_driver.read_bytes()
            verify_pe_arm64(data, "DarwinBoot.prev.efi")
            restores.append(("Drivers/DarwinBoot.efi", data))
        if has_prev_kc:
            for name in (
                "kc-x1e.macho",
                "kc-x1e.macho.adt",
                "kc-x1e.macho.trustcache",
                "kc-x1e.macho.gpuaddon",
            ):
                pfile = prev_payloads / name
                if pfile.is_file():
                    restores.append((f"Payloads/{name}", pfile.read_bytes()))
                elif (dst_dir / "Payloads" / name).is_file():
                    removals.append(f"Payloads/{name}")
            # Refresh unixnu.toml so `Payloads/kc-x1e.macho` and `Payloads.prev/kc-x1e.macho` stay valid.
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
            if template_text:
                has_wifi_updater = all(
                    (dst_dir / rel).is_file()
                    for rel in (UPDATER_KERNEL_REL, UPDATER_INITRD_REL, UPDATER_DTB_REL)
                )
                toml_str = synthesize_unixnu_toml(
                    template_text,
                    installed_toml,
                    preserve_boot=True,
                    has_prev_kernel=True,
                    has_wifi_updater=has_wifi_updater,
                )
                restores.append(("unixnu.toml", toml_str.encode("utf-8")))
        source_desc = f"on-ESP .prev fallback slots in {dst_dir}"

    print(f"ESP rollback source: {source_desc}")
    diffs = 0
    for rel, data in restores:
        cur = dst_dir / rel
        old_sha = sha256_file(cur) if cur.is_file() else None
        new_sha = sha256_bytes(data)
        state = "unchanged" if old_sha == new_sha else "restore"
        if state != "unchanged":
            diffs += 1
        print(f"  [{state:<9}] {rel:<34} {short_sha(old_sha)} -> {short_sha(new_sha)}")
    for rel in removals:
        diffs += 1
        print(f"  [{'remove':<9}] {rel}")

    if not execute:
        print("\nRead-only rollback plan. Add --execute to apply rollback.")
        return

    if diffs == 0:
        print("\nESP already matches rollback target; nothing to write.")
        return

    for rel, data in restores:
        cur = dst_dir / rel
        if not cur.is_file() or sha256_file(cur) != sha256_bytes(data):
            atomic_write_verified(cur, data)
    for rel in removals:
        (dst_dir / rel).unlink(missing_ok=True)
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
