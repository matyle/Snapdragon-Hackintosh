#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""iSC one-shot boot mailbox and 4 KiB self-indexing OTA chunk staging for macOS online updates.

Enables Apple-style zero-external-OS closed-loop ESP boot/kernel updates from inside macOS:
1. On macOS, normal unprivileged files are written to `/System/Volumes/iSCPreboot/.x1e-ota/`
   (or `/Volumes/iSCBase/.x1e-ota/`):
   - `.x1e-ota-payload.chunks`: sequence of 4 KiB `X1EOTAC2` self-indexing blocks carrying the
     verified OTA tar bundle (`(request_id, chunk_crc32, chunk_index, payload_len, data[4060])`),
     immune to APFS file block fragmentation and stale Copy-on-Write block corruption.
   - `.x1e-ota-mailbox.bin`: 4 KiB `X1EMBOX1` request block (replicated 4x = 16 KiB) pointing
     `UniXNU.efi` to `x1e-updater` (`mode=2`: apply staged OTA once), any menu entry (`mode=1`:
     one-shot OS/entry switch, e.g. `macos-prev`), or `mode=0` (`DISARMED` monotonic tombstone
     written during cleanup to neutralize unlinked APFS Copy-on-Write blocks).
2. At next boot, `UniXNU.efi` scans `Apple_APFS_ISC` (`69646961-...`) strictly read-only in
   4 MiB DMA windows (only when `x1e-updater` or `Updater\\mailbox.enable` is present), records
   `(Seq, RequestId)` into alternating dual-slot A/B files (`last_mailbox_a.bin` /
   `last_mailbox_b.bin`, 40-byte `X1ECNSM1` + IEEE CRC32) on its FAT32 ESP (`Flush()` before
   booting so an interrupted write or reboot can never loop), and boots `x1e-updater`.
3. Inside RAM Linux, `x1e_updater_ui.py` scans `iSC` read-only (`O_RDONLY`), validates per-chunk
   CRC32 on every `X1EOTAC2` block matching `request_id`, verifies full 256-bit `SHA-256` +
   `DarwinBoot` structural preflight, atomically updates ESP (preserving machine `.adt`/
   `.trustcache`, rotating `Payloads.prev`, and storing a persistent rollback backup under
   `EFI/UniXNU/Updater/backups/`), records `last_applied_ota.json` + dual-slot `last_mailbox_*.bin`,
   arms partition-matched one-shot `BootNext`, cleanly unmounts ESP, and reboots into macOS.

Neither `UniXNU.efi` nor RAM Linux ever writes a single byte to `iSC` or APFS.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import secrets
import struct
import sys
import tarfile
import time
import uuid
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

ISC_PART_GUID = uuid.UUID("69646961-6700-11AA-AA11-00306543ECAC")
ISC_MOUNT_CANDIDATES: Tuple[Path, ...] = (
    Path("/System/Volumes/iSCPreboot"),
    Path("/Volumes/iSCBase"),
)

BLOCK_SIZE = 4096
SCAN_WINDOW = 4 * 1024 * 1024  # 4 MiB streaming scan window

MBOX_MAGIC = b"X1EMBOX1"
MBOX_VERSION = 1
MBOX_MODE_DISARMED = 0
MBOX_MODE_BOOT_ONCE = 1
MBOX_MODE_APPLY_OTA_ONCE = 2
MBOX_MODE_CONFIRM_HEALTHY = 3

# Matches `UNIXNU_ISC_MAILBOX` in `patches/efi/unixnu-isc-boot-mailbox.patch` (152 bytes)
MBOX_HDR_FMT = "<8sIIQ16sIIQ32s64s"
MBOX_HDR_SIZE = struct.calcsize(MBOX_HDR_FMT)
assert MBOX_HDR_SIZE == 152

# Matches `UNIXNU_ISC_CONSUMED_SLOT` in `patches/efi/unixnu-isc-boot-mailbox.patch` (40 bytes)
CONSUMED_MAGIC = b"X1ECNSM1"
CONSUMED_VERSION = 1
CONSUMED_SLOT_FMT = "<8sIIQ16s"
CONSUMED_SLOT_SIZE = struct.calcsize(CONSUMED_SLOT_FMT)
assert CONSUMED_SLOT_SIZE == 40
CONSUMED_SLOT_NAMES: Tuple[str, str] = ("last_mailbox_a.bin", "last_mailbox_b.bin")

# Matches `UNIXNU_ISC_BOOT_HEALTH_SLOT` in `patches/efi/unixnu-isc-boot-mailbox.patch` (176 bytes)
HEALTH_MAGIC = b"X1EHLTH1"
HEALTH_VERSION = 1
HEALTH_STATE_CONFIRMED = 0
HEALTH_STATE_PENDING = 1
HEALTH_STATE_FALLBACK = 2
HEALTH_SLOT_FMT = "<8sIIQ16sII64s64s"
HEALTH_SLOT_SIZE = struct.calcsize(HEALTH_SLOT_FMT)
assert HEALTH_SLOT_SIZE == 176
HEALTH_SLOT_NAMES: Tuple[str, str] = ("boot_health_a.bin", "boot_health_b.bin")

# 36-byte chunk header with per-4KiB IEEE CRC32 (`chunk_crc32` at offset 24..28 zeroed during CRC)
CHUNK_MAGIC = b"X1EOTAC2"
CHUNK_HDR_FMT = "<8s16sIIHH"
CHUNK_HDR_SIZE = struct.calcsize(CHUNK_HDR_FMT)
assert CHUNK_HDR_SIZE == 36
CHUNK_DATA_CAP = BLOCK_SIZE - CHUNK_HDR_SIZE
assert CHUNK_DATA_CAP == 4060

MAILBOX_FILENAME = ".x1e-ota-mailbox.bin"
PAYLOAD_CHUNKS_FILENAME = ".x1e-ota-payload.chunks"
STAGE_META_FILENAME = ".x1e-ota-meta.json"
STAGE_SUBDIR_NAME = ".x1e-ota"


class IscOtaError(RuntimeError):
    """Raised when staging, scanning, reassembly, or manifest verification fails."""


def discover_macos_isc_mount(preferred: Optional[Path] = None) -> Path:
    """Auto-detect the mounted `Apple_APFS_ISC` volume on macOS.

    Standard macOS mounts `iSCPreboot` at `/System/Volumes/iSCPreboot` (`root:wheel`, `0755`);
    custom multi-volume setups may also mount `/Volumes/iSCBase`. Prefer whichever candidate
    already has a writable `.x1e-ota` staging directory, falling back to `/System/Volumes/iSCPreboot`.
    """
    if preferred is not None:
        return preferred
    existing: List[Path] = [p for p in ISC_MOUNT_CANDIDATES if p.is_dir()]
    for cand in existing:
        sub = cand / STAGE_SUBDIR_NAME
        if sub.is_dir() and os.access(sub, os.W_OK | os.X_OK):
            return cand
    for cand in existing:
        if os.access(cand, os.W_OK | os.X_OK):
            return cand
    if existing:
        return existing[0]
    return ISC_MOUNT_CANDIDATES[0]


def extract_kc_kernel_uuid(data: bytes) -> Optional[str]:
    """Extract the uppercase `LC_UUID` string of `com.apple.kernel` from an `MH_FILESET` Mach-O KC."""
    if len(data) < 32:
        return None
    magic, _cpu, _sub, filetype, ncmds, _sz, _fl, _rsv = struct.unpack_from("<IIIIIIII", data, 0)
    if magic != 0xFEEDFACF:
        return None

    def _find_lc_uuid(off_hdr: int) -> Optional[str]:
        if off_hdr + 32 > len(data):
            return None
        mg, _, _, _, nc, _, _, _ = struct.unpack_from("<IIIIIIII", data, off_hdr)
        if mg != 0xFEEDFACF:
            return None
        pos = off_hdr + 32
        for _ in range(nc):
            if pos + 8 > len(data):
                break
            cmd, cmdsz = struct.unpack_from("<II", data, pos)
            if cmdsz < 8 or pos + cmdsz > len(data):
                break
            if cmd == 0x1B and cmdsz >= 24:  # LC_UUID
                return str(uuid.UUID(bytes=data[pos + 8 : pos + 24])).upper()
            pos += cmdsz
        return None

    if filetype == 0x0C:  # MH_FILESET
        pos = 32
        for _ in range(ncmds):
            if pos + 8 > len(data):
                break
            cmd, cmdsz = struct.unpack_from("<II", data, pos)
            if cmdsz < 8 or pos + cmdsz > len(data):
                break
            if cmd == 0x80000035 and cmdsz >= 32:  # LC_FILESET_ENTRY
                _vmaddr, fileoff, str_off, _r = struct.unpack_from("<QQII", data, pos + 8)
                if str_off < cmdsz:
                    end_s = data.find(b"\x00", pos + str_off, pos + cmdsz)
                    raw_id = data[pos + str_off : (end_s if end_s != -1 else pos + cmdsz)]
                    if raw_id == b"com.apple.kernel":
                        found = _find_lc_uuid(fileoff)
                        if found:
                            return found
            pos += cmdsz
    return _find_lc_uuid(0)


@dataclass(frozen=True)
class IscMailbox:
    seq: int
    request_id: bytes  # 16 bytes
    mode: int
    total_chunks: int
    total_bytes: int
    payload_sha256: bytes  # 32 bytes
    target_entry_id: str

    @property
    def request_id_hex(self) -> str:
        return self.request_id.hex()

    @property
    def payload_sha256_hex(self) -> str:
        return self.payload_sha256.hex()


# ---------------------------------------------------------------------------
# 4 KiB Mailbox, Dual-Slot Consumed State & Per-Chunk CRC32 Payload Codec
# ---------------------------------------------------------------------------

def pack_mailbox_block(mbox: IscMailbox) -> bytes:
    if len(mbox.request_id) != 16:
        raise ValueError("request_id must be 16 bytes")
    if len(mbox.payload_sha256) != 32:
        raise ValueError("payload_sha256 must be 32 bytes")
    entry_raw = mbox.target_entry_id.encode("ascii")
    if not entry_raw or len(entry_raw) >= 64:
        raise ValueError("target_entry_id must be 1..63 ASCII bytes")
    entry_padded = entry_raw.ljust(64, b"\x00")

    hdr_zero_crc = struct.pack(
        MBOX_HDR_FMT,
        MBOX_MAGIC,
        MBOX_VERSION,
        0,
        mbox.seq,
        mbox.request_id,
        mbox.mode,
        mbox.total_chunks,
        mbox.total_bytes,
        mbox.payload_sha256,
        entry_padded,
    )
    zero_tail = b"\x00" * (BLOCK_SIZE - MBOX_HDR_SIZE)
    crc = zlib.crc32(hdr_zero_crc + zero_tail) & 0xFFFFFFFF
    hdr = struct.pack(
        MBOX_HDR_FMT,
        MBOX_MAGIC,
        MBOX_VERSION,
        crc,
        mbox.seq,
        mbox.request_id,
        mbox.mode,
        mbox.total_chunks,
        mbox.total_bytes,
        mbox.payload_sha256,
        entry_padded,
    )
    return hdr + zero_tail


def unpack_mailbox_block(block: bytes) -> Optional[IscMailbox]:
    if len(block) != BLOCK_SIZE or block[:8] != MBOX_MAGIC:
        return None
    (
        _magic,
        ver,
        saved_crc,
        seq,
        req_id,
        mode,
        total_chunks,
        total_bytes,
        sha_raw,
        entry_padded,
    ) = struct.unpack_from(MBOX_HDR_FMT, block, 0)
    if ver != MBOX_VERSION or seq == 0:
        return None
    scratch = bytearray(block)
    struct.pack_into("<I", scratch, 12, 0)
    calc_crc = zlib.crc32(scratch) & 0xFFFFFFFF
    if calc_crc != saved_crc:
        return None
    target_id = entry_padded.split(b"\x00", 1)[0].decode("ascii", errors="ignore")
    if not target_id:
        return None
    return IscMailbox(
        seq=seq,
        request_id=req_id,
        mode=mode,
        total_chunks=total_chunks,
        total_bytes=total_bytes,
        payload_sha256=sha_raw,
        target_entry_id=target_id,
    )


def pack_consumed_slot(seq: int, request_id: bytes) -> bytes:
    """Pack a 40-byte `UNIXNU_ISC_CONSUMED_SLOT` (`X1ECNSM1` + IEEE CRC32)."""
    if len(request_id) != 16:
        raise ValueError("request_id must be 16 bytes")
    if seq <= 0:
        raise ValueError("seq must be > 0")
    zero_crc = struct.pack(CONSUMED_SLOT_FMT, CONSUMED_MAGIC, CONSUMED_VERSION, 0, seq, request_id)
    crc = zlib.crc32(zero_crc) & 0xFFFFFFFF
    return struct.pack(CONSUMED_SLOT_FMT, CONSUMED_MAGIC, CONSUMED_VERSION, crc, seq, request_id)


def unpack_consumed_slot(raw: bytes) -> Optional[Tuple[int, bytes]]:
    """Validate and unpack a 40-byte `UNIXNU_ISC_CONSUMED_SLOT`; returns `None` if truncated/corrupt."""
    if len(raw) != CONSUMED_SLOT_SIZE:
        return None
    magic, ver, saved_crc, seq, req_id = struct.unpack_from(CONSUMED_SLOT_FMT, raw, 0)
    if magic != CONSUMED_MAGIC or ver != CONSUMED_VERSION or seq == 0:
        return None
    zero_crc = struct.pack(CONSUMED_SLOT_FMT, magic, ver, 0, seq, req_id)
    if (zlib.crc32(zero_crc) & 0xFFFFFFFF) != saved_crc:
        return None
    return seq, req_id


def read_dual_consumed_slots(updater_dir: Path) -> Tuple[int, bytes, int, bool]:
    """Read `last_mailbox_{a,b}.bin` and return `(best_seq, best_req_id, active_slot, corrupt_without_valid)`."""
    best_seq = 0
    best_req = b"\x00" * 16
    active_slot = 1  # When neither exists, next write targets slot 0 ('a')
    have_valid = False
    saw_any = False
    for idx, fname in enumerate(CONSUMED_SLOT_NAMES):
        p = updater_dir / fname
        if not p.is_file():
            continue
        saw_any = True
        try:
            parsed = unpack_consumed_slot(p.read_bytes())
        except OSError:
            parsed = None
        if parsed is not None:
            seq, req_id = parsed
            if not have_valid or seq >= best_seq:
                best_seq = seq
                best_req = req_id
                active_slot = idx
                have_valid = True
    return best_seq, best_req, active_slot, (saw_any and not have_valid)


def write_dual_consumed_slot(
    updater_dir: Path,
    seq: int,
    request_id: bytes,
    *,
    writer: Optional[Callable[[Path, bytes], object]] = None,
) -> Path:
    """Write `(seq, request_id)` into the inactive A/B consumed-state slot without touching the active slot."""
    best_seq, _best_req, active_slot, _corrupt = read_dual_consumed_slots(updater_dir)
    if seq < best_seq:
        return updater_dir / CONSUMED_SLOT_NAMES[active_slot]
    next_slot = 1 if active_slot == 0 else 0
    dst = updater_dir / CONSUMED_SLOT_NAMES[next_slot]
    blob = pack_consumed_slot(seq, request_id)
    if writer is not None:
        writer(dst, blob)
    else:
        _fsync_write_atomic(dst, blob)
    return dst


def encode_payload_chunks(payload: bytes, request_id: bytes) -> Tuple[bytes, int]:
    """Split `payload` into 4,096-byte `X1EOTAC2` self-indexing blocks with per-block IEEE CRC32."""
    if len(request_id) != 16:
        raise ValueError("request_id must be 16 bytes")
    out = io.BytesIO()
    total_chunks = 0
    for off in range(0, len(payload), CHUNK_DATA_CAP):
        piece = payload[off : off + CHUNK_DATA_CAP]
        padded = piece if len(piece) == CHUNK_DATA_CAP else piece.ljust(CHUNK_DATA_CAP, b"\x00")
        hdr_zero = struct.pack(CHUNK_HDR_FMT, CHUNK_MAGIC, request_id, 0, total_chunks, len(piece), 0)
        crc = zlib.crc32(hdr_zero + padded) & 0xFFFFFFFF
        hdr = struct.pack(CHUNK_HDR_FMT, CHUNK_MAGIC, request_id, crc, total_chunks, len(piece), 0)
        out.write(hdr + padded)
        total_chunks += 1
    return out.getvalue(), total_chunks


def verify_and_extract_chunk_block(block: bytes, expected_request_id: bytes) -> Optional[Tuple[int, bytes]]:
    """Verify a 4,096-byte `X1EOTAC2` block's header and IEEE CRC32; return `(chunk_index, data)` or `None`."""
    if len(block) != BLOCK_SIZE or block[:8] != CHUNK_MAGIC or block[8:24] != expected_request_id:
        return None
    _mg, _rid, saved_crc, cidx, plen, _rsv = struct.unpack_from(CHUNK_HDR_FMT, block, 0)
    if plen == 0 or plen > CHUNK_DATA_CAP:
        return None
    scratch = bytearray(block)
    struct.pack_into("<I", scratch, 24, 0)
    if (zlib.crc32(scratch) & 0xFFFFFFFF) != saved_crc:
        return None
    return cidx, bytes(block[CHUNK_HDR_SIZE : CHUNK_HDR_SIZE + plen])


# ---------------------------------------------------------------------------
# macOS Userland Staging into `/System/Volumes/iSCPreboot/` or `/Volumes/iSCBase/`
# ---------------------------------------------------------------------------

def resolve_isc_writable_dir(isc_dir: Path) -> Path:
    """Use `<isc_dir>/.x1e-ota/` when present so daily macOS OTA writes need zero root privileges."""
    sub = isc_dir / STAGE_SUBDIR_NAME
    if sub.is_dir():
        return sub
    return isc_dir


def _fsync_write_atomic(dst: Path, data: bytes) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f"{dst.name}.tmp.{os.getpid()}"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
        if sys.platform == "darwin":
            try:
                import fcntl

                fcntl.fcntl(f.fileno(), getattr(fcntl, "F_FULLFSYNC", 51))
            except OSError:
                pass
    os.replace(tmp, dst)
    try:
        dfd = os.open(str(dst.parent), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def _next_monotonic_seq(isc_dir: Path) -> int:
    prev_seq = 0
    for d in (isc_dir, isc_dir / STAGE_SUBDIR_NAME):
        mbox_p = d / MAILBOX_FILENAME
        if mbox_p.is_file():
            try:
                parsed = unpack_mailbox_block(mbox_p.read_bytes()[:BLOCK_SIZE])
                if parsed and parsed.seq > prev_seq:
                    prev_seq = parsed.seq
            except OSError:
                pass
    now_us = time.time_ns() // 1_000
    return max(prev_seq + 1, now_us)


def cleanup_isc_dir(isc_dir: Path, *, write_tombstone: bool = True) -> List[str]:
    """Remove staged payload/meta files and write a higher-Seq `Mode = 0` (`DISARMED`) tombstone
    block so freed APFS Copy-on-Write extents can never remain the highest-Seq armed mailbox on disk.
    """
    next_seq = _next_monotonic_seq(isc_dir)
    removed: List[str] = []
    saw_mailbox = False
    for d in (isc_dir, isc_dir / STAGE_SUBDIR_NAME):
        if not d.is_dir():
            continue
        for name in (PAYLOAD_CHUNKS_FILENAME, STAGE_META_FILENAME, MAILBOX_FILENAME):
            p = d / name
            if p.exists() or p.is_symlink():
                if name == MAILBOX_FILENAME:
                    saw_mailbox = True
                p.unlink()
                removed.append(str(p.relative_to(isc_dir)))
    if write_tombstone and saw_mailbox and isc_dir.is_dir():
        wdir = resolve_isc_writable_dir(isc_dir)
        tombstone = IscMailbox(
            seq=next_seq,
            request_id=secrets.token_bytes(16),
            mode=MBOX_MODE_DISARMED,
            total_chunks=0,
            total_bytes=0,
            payload_sha256=b"\x00" * 32,
            target_entry_id="disarmed",
        )
        _fsync_write_atomic(wdir / MAILBOX_FILENAME, pack_mailbox_block(tombstone) * 4)
    return removed


def pack_ota_release_dir_to_tar(ota_dir: Path) -> bytes:
    """Pack a validated `publish_release.py` directory (`update-manifest.json` + assets)
    into an uncompressed deterministic tar archive for 4 KiB `X1EOTAC2` chunking.
    """
    manifest_p = ota_dir / "update-manifest.json"
    if not manifest_p.is_file():
        raise IscOtaError(f"missing {manifest_p}")
    manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
    names = ["update-manifest.json"]
    if (ota_dir / "update-manifest.json.sig").is_file():
        names.append("update-manifest.json.sig")
    for asset_name in sorted(manifest.get("files", {}).keys()):
        ap = ota_dir / asset_name
        if not ap.is_file():
            raise IscOtaError(f"OTA release directory missing asset {asset_name!r}")
        names.append(asset_name)

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for name in names:
            raw = (ota_dir / name).read_bytes()
            ti = tarfile.TarInfo(name=name)
            ti.size = len(raw)
            ti.mtime = 0
            ti.mode = 0o644
            ti.uid = 0
            ti.gid = 0
            tf.addfile(ti, io.BytesIO(raw))
    return buf.getvalue()


def stage_ota_tar_to_isc_dir(
    isc_dir: Path,
    ota_tar_bytes: bytes,
    *,
    target_entry_id: str = "x1e-updater",
    meta_extra: Optional[dict] = None,
) -> IscMailbox:
    """Write `X1EOTAC2` chunks first, fsync, and then publish `X1EMBOX1` into `isc_dir`."""
    if not isc_dir.is_dir():
        raise IscOtaError(f"iSC staging mount directory does not exist: {isc_dir}")
    if not ota_tar_bytes:
        raise IscOtaError("OTA tar archive cannot be empty")

    seq = _next_monotonic_seq(isc_dir)
    req_id = secrets.token_bytes(16)
    payload_sha = hashlib.sha256(ota_tar_bytes).digest()
    chunks_blob, total_chunks = encode_payload_chunks(ota_tar_bytes, req_id)

    st = os.statvfs(isc_dir)
    avail = st.f_bavail * st.f_frsize
    needed = len(chunks_blob) + 64 * 1024
    if avail < needed:
        raise IscOtaError(
            f"insufficient free space on {isc_dir}: need {needed / (1024 * 1024):.1f} MiB, "
            f"have {avail / (1024 * 1024):.1f} MiB"
        )

    wdir = resolve_isc_writable_dir(isc_dir)
    cleanup_isc_dir(isc_dir, write_tombstone=False)
    _fsync_write_atomic(wdir / PAYLOAD_CHUNKS_FILENAME, chunks_blob)

    mbox = IscMailbox(
        seq=seq,
        request_id=req_id,
        mode=MBOX_MODE_APPLY_OTA_ONCE,
        total_chunks=total_chunks,
        total_bytes=len(ota_tar_bytes),
        payload_sha256=payload_sha,
        target_entry_id=target_entry_id,
    )
    # Write 4 identical 4 KiB blocks (16 KiB) to ensure multi-block physical APFS extent allocation
    _fsync_write_atomic(wdir / MAILBOX_FILENAME, pack_mailbox_block(mbox) * 4)

    meta = {
        "seq": mbox.seq,
        "request_id": mbox.request_id_hex,
        "mode": mbox.mode,
        "target_entry_id": mbox.target_entry_id,
        "total_chunks": mbox.total_chunks,
        "total_bytes": mbox.total_bytes,
        "payload_sha256": mbox.payload_sha256_hex,
        "staged_epoch": int(time.time()),
        "staged_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        **(meta_extra or {}),
    }
    _fsync_write_atomic(
        wdir / STAGE_META_FILENAME,
        (json.dumps(meta, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )
    if hasattr(os, "sync"):
        os.sync()
    return mbox


def stage_boot_once_to_isc_dir(isc_dir: Path, target_entry_id: str) -> IscMailbox:
    """Arm a lightweight one-shot boot entry switch (e.g. `macos-prev` or `x1e-updater`) via `X1EMBOX1`."""
    if not isc_dir.is_dir():
        raise IscOtaError(f"iSC staging mount directory does not exist: {isc_dir}")
    seq = _next_monotonic_seq(isc_dir)
    req_id = secrets.token_bytes(16)
    wdir = resolve_isc_writable_dir(isc_dir)
    cleanup_isc_dir(isc_dir, write_tombstone=False)
    mbox = IscMailbox(
        seq=seq,
        request_id=req_id,
        mode=MBOX_MODE_BOOT_ONCE,
        total_chunks=0,
        total_bytes=0,
        payload_sha256=b"\x00" * 32,
        target_entry_id=target_entry_id,
    )
    _fsync_write_atomic(wdir / MAILBOX_FILENAME, pack_mailbox_block(mbox) * 4)
    meta = {
        "seq": mbox.seq,
        "request_id": mbox.request_id_hex,
        "mode": mbox.mode,
        "target_entry_id": mbox.target_entry_id,
        "staged_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    _fsync_write_atomic(
        wdir / STAGE_META_FILENAME,
        (json.dumps(meta, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )
    return mbox


@dataclass(frozen=True)
class BootHealthSlot:
    seq: int
    pending_request_id: bytes  # 16 bytes
    state: int
    remaining_attempts: int
    target_entry_id: str
    fallback_entry_id: str


def pack_boot_health_slot(slot: BootHealthSlot) -> bytes:
    if len(slot.pending_request_id) != 16:
        raise ValueError("pending_request_id must be 16 bytes")
    tgt = slot.target_entry_id.encode("ascii")[:63].ljust(64, b"\x00")
    fb = slot.fallback_entry_id.encode("ascii")[:63].ljust(64, b"\x00")
    zero_crc = struct.pack(
        HEALTH_SLOT_FMT,
        HEALTH_MAGIC,
        HEALTH_VERSION,
        0,
        slot.seq,
        slot.pending_request_id,
        slot.state,
        slot.remaining_attempts,
        tgt,
        fb,
    )
    crc = zlib.crc32(zero_crc) & 0xFFFFFFFF
    return struct.pack(
        HEALTH_SLOT_FMT,
        HEALTH_MAGIC,
        HEALTH_VERSION,
        crc,
        slot.seq,
        slot.pending_request_id,
        slot.state,
        slot.remaining_attempts,
        tgt,
        fb,
    )


def unpack_boot_health_slot(raw: bytes) -> Optional[BootHealthSlot]:
    if len(raw) != HEALTH_SLOT_SIZE or raw[:8] != HEALTH_MAGIC:
        return None
    magic, ver, saved_crc, seq, rid, state, rem, tgt_raw, fb_raw = struct.unpack(HEALTH_SLOT_FMT, raw)
    if magic != HEALTH_MAGIC or ver != HEALTH_VERSION or seq == 0:
        return None
    scratch = bytearray(raw)
    struct.pack_into("<I", scratch, 12, 0)
    if (zlib.crc32(scratch) & 0xFFFFFFFF) != saved_crc:
        return None
    tgt = tgt_raw.split(b"\x00", 1)[0].decode("ascii", errors="ignore")
    fb = fb_raw.split(b"\x00", 1)[0].decode("ascii", errors="ignore")
    return BootHealthSlot(
        seq=seq,
        pending_request_id=rid,
        state=state,
        remaining_attempts=rem,
        target_entry_id=tgt,
        fallback_entry_id=fb,
    )


def read_boot_health_state(updater_dir: Path) -> Tuple[Optional[BootHealthSlot], int]:
    """Read dual-slot A/B boot-health state from `<ESP>/EFI/UniXNU/Updater/boot_health_{a,b}.bin`."""
    best: Optional[BootHealthSlot] = None
    active_slot = 1
    for idx, name in enumerate(HEALTH_SLOT_NAMES):
        p = updater_dir / name
        if not p.is_file():
            continue
        try:
            cand = unpack_boot_health_slot(p.read_bytes())
        except OSError:
            cand = None
        if cand is not None and (best is None or cand.seq >= best.seq):
            best = cand
            active_slot = idx
    return best, active_slot


def arm_boot_health_trial(
    updater_dir: Path,
    *,
    seq: int,
    pending_request_id: bytes,
    attempts: int = 2,
    target_entry_id: str = "macos",
    fallback_entry_id: str = "macos-prev",
) -> BootHealthSlot:
    """Arm dual-slot `X1EHLTH1` boot-health guard after flashing a new kernelcache to ESP."""
    prev, active_slot = read_boot_health_state(updater_dir)
    next_seq = max(seq, (prev.seq + 1) if prev else 1)
    next_slot_idx = 1 if active_slot == 0 else 0
    rec = BootHealthSlot(
        seq=next_seq,
        pending_request_id=pending_request_id,
        state=HEALTH_STATE_PENDING,
        remaining_attempts=max(1, int(attempts)),
        target_entry_id=target_entry_id,
        fallback_entry_id=fallback_entry_id,
    )
    _fsync_write_atomic(updater_dir / HEALTH_SLOT_NAMES[next_slot_idx], pack_boot_health_slot(rec))
    return rec


def stage_confirm_healthy_to_isc_dir(
    isc_dir: Path,
    *,
    request_id: Optional[bytes] = None,
    target_entry_id: str = "macos",
) -> IscMailbox:
    """Write a monotonic `Mode = 3` (`CONFIRM_HEALTHY`) `X1EMBOX1` block on `iSC` so `UniXNU.efi`
    marks the pending trial boot as `CONFIRMED` on the next reboot (no ESP write from macOS).
    """
    if not isc_dir.is_dir():
        raise IscOtaError(f"iSC staging mount directory does not exist: {isc_dir}")
    seq = _next_monotonic_seq(isc_dir)
    rid = request_id if (request_id is not None and len(request_id) == 16) else secrets.token_bytes(16)
    wdir = resolve_isc_writable_dir(isc_dir)
    mbox = IscMailbox(
        seq=seq,
        request_id=rid,
        mode=MBOX_MODE_CONFIRM_HEALTHY,
        total_chunks=0,
        total_bytes=0,
        payload_sha256=b"\x00" * 32,
        target_entry_id=target_entry_id,
    )
    _fsync_write_atomic(wdir / MAILBOX_FILENAME, pack_mailbox_block(mbox) * 4)
    return mbox


# ---------------------------------------------------------------------------
# Read-Only (`O_RDONLY`) Raw iSC Partition Scanner & Payload Reassembler
# ---------------------------------------------------------------------------

def locate_isc_byte_range(source: Path) -> Tuple[Path, int, int]:
    """Return `(device_or_image_path, start_byte, length_bytes)` for the Apple_APFS_ISC partition."""
    with open(source, "rb") as f:
        f.seek(0)
        head = f.read(1024)
        if len(head) >= 1024 and head[512:520] == b"EFI PART":
            hdr = head[512:1024]
            part_lba, count, esize = struct.unpack_from("<QII", hdr, 72)
            f.seek(part_lba * 512)
            table = f.read(((count * esize + 511) // 512) * 512)
            for idx in range(count):
                ent = table[idx * esize : (idx + 1) * esize]
                if len(ent) < 56:
                    break
                if uuid.UUID(bytes_le=ent[:16]) == ISC_PART_GUID:
                    first_lba, last_lba = struct.unpack_from("<QQ", ent, 32)
                    return source, first_lba * 512, (last_lba - first_lba + 1) * 512
            raise IscOtaError(f"{source}: GPT does not contain an Apple_APFS_ISC partition ({ISC_PART_GUID})")

        try:
            end = f.seek(0, os.SEEK_END)
        except OSError:
            end = 0
        # On Darwin raw/block devices (`/dev/rdiskXsY`), SEEK_END returns 0 -> -1 signals streaming until EOF
        return source, 0, (end if end > 0 else -1)


def scan_isc_best_mailbox(source: Path) -> Optional[IscMailbox]:
    """Scan `source` strictly read-only on 4 KiB boundaries for the highest-sequence valid `X1EMBOX1`."""
    dev_path, start_byte, length_bytes = locate_isc_byte_range(source)
    best: Optional[IscMailbox] = None
    with open(dev_path, "rb") as f:
        if start_byte > 0:
            f.seek(start_byte)
        rem = (length_bytes - (length_bytes % BLOCK_SIZE)) if length_bytes >= 0 else None
        while rem is None or rem >= BLOCK_SIZE:
            to_read = SCAN_WINDOW if rem is None else min(SCAN_WINDOW, rem)
            buf = f.read(to_read)
            if len(buf) < BLOCK_SIZE:
                break
            if rem is not None:
                rem -= len(buf)
            search_pos = 0
            while True:
                hit = buf.find(MBOX_MAGIC, search_pos)
                if hit == -1:
                    break
                search_pos = hit + 8
                if (hit % BLOCK_SIZE) != 0 or hit + BLOCK_SIZE > len(buf):
                    continue
                cand = unpack_mailbox_block(buf[hit : hit + BLOCK_SIZE])
                if cand is not None and (best is None or cand.seq > best.seq):
                    best = cand
    return best


def reassemble_ota_tar_from_isc(source: Path, mbox: IscMailbox) -> bytes:
    """Scan `source` strictly read-only for all `X1EOTAC2` chunks matching `mbox.request_id`,
    verify each 4 KiB block's IEEE CRC32 before accepting it, reassemble in `chunk_index` order,
    and verify `len == mbox.total_bytes` and full `SHA-256`!
    """
    if mbox.mode != MBOX_MODE_APPLY_OTA_ONCE or mbox.total_chunks == 0 or mbox.total_bytes == 0:
        raise IscOtaError("mailbox does not carry a staged OTA payload")
    if mbox.total_bytes > 512 * 1024 * 1024 or mbox.total_chunks > 131072:
        raise IscOtaError(f"staged OTA payload exceeds safety cap ({mbox.total_bytes} bytes)")

    dev_path, start_byte, length_bytes = locate_isc_byte_range(source)
    found_chunks: Dict[int, bytes] = {}
    crc_failures = 0
    needle = CHUNK_MAGIC + mbox.request_id  # 24-byte exact prefix filter

    with open(dev_path, "rb") as f:
        if start_byte > 0:
            f.seek(start_byte)
        rem = (length_bytes - (length_bytes % BLOCK_SIZE)) if length_bytes >= 0 else None
        while (rem is None or rem >= BLOCK_SIZE) and len(found_chunks) < mbox.total_chunks:
            to_read = SCAN_WINDOW if rem is None else min(SCAN_WINDOW, rem)
            buf = f.read(to_read)
            if len(buf) < BLOCK_SIZE:
                break
            if rem is not None:
                rem -= len(buf)
            search_pos = 0
            while True:
                hit = buf.find(needle, search_pos)
                if hit == -1:
                    break
                search_pos = hit + 24
                if (hit % BLOCK_SIZE) != 0 or hit + BLOCK_SIZE > len(buf):
                    continue
                verified = verify_and_extract_chunk_block(buf[hit : hit + BLOCK_SIZE], mbox.request_id)
                if verified is None:
                    crc_failures += 1
                    continue
                cidx, piece = verified
                if cidx < mbox.total_chunks and cidx not in found_chunks:
                    found_chunks[cidx] = piece

    if len(found_chunks) != mbox.total_chunks:
        missing = sorted(set(range(mbox.total_chunks)) - set(found_chunks.keys()))
        crc_note = f", rejected {crc_failures} CRC32-corrupt block(s)" if crc_failures else ""
        raise IscOtaError(
            f"incomplete staged OTA payload on iSC: found {len(found_chunks)}/{mbox.total_chunks} valid chunks "
            f"(first missing: {missing[:8]}{crc_note})"
        )

    assembled = b"".join(found_chunks[i] for i in range(mbox.total_chunks))
    if len(assembled) != mbox.total_bytes:
        raise IscOtaError(f"reassembled payload size mismatch: got {len(assembled)}, expected {mbox.total_bytes}")
    got_sha = hashlib.sha256(assembled).digest()
    if not secrets.compare_digest(got_sha, mbox.payload_sha256):
        raise IscOtaError(
            f"reassembled payload SHA-256 mismatch: got {got_sha.hex()[:16]}, "
            f"expected {mbox.payload_sha256_hex[:16]}"
        )
    return assembled


def extract_and_verify_ota_tar(ota_tar_bytes: bytes, dest_dir: Path) -> dict:
    """Safely extract `ota_tar_bytes` into `dest_dir` and verify every asset's exact size
    and SHA-256 against `update-manifest.json`.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(ota_tar_bytes), mode="r:*") as tf:
        for member in tf.getmembers():
            name = member.name
            if not member.isfile() or "/" in name or "\\" in name or name in ("", ".", "..") or name.startswith("."):
                raise IscOtaError(f"unsafe tar entry rejected in staged OTA archive: {name!r}")
            fobj = tf.extractfile(member)
            assert fobj is not None
            (dest_dir / name).write_bytes(fobj.read())

    manifest_p = dest_dir / "update-manifest.json"
    if not manifest_p.is_file():
        raise IscOtaError("staged OTA archive missing update-manifest.json")
    manifest = json.loads(manifest_p.read_text(encoding="utf-8"))

    files_map = manifest.get("files", {})
    if not isinstance(files_map, dict) or not files_map:
        raise IscOtaError("update-manifest.json contains no files")

    for asset_name, meta in files_map.items():
        if "/" in asset_name or "\\" in asset_name or asset_name.startswith("."):
            raise IscOtaError(f"invalid asset filename in manifest: {asset_name!r}")
        ap = dest_dir / asset_name
        if not ap.is_file():
            raise IscOtaError(f"staged OTA archive missing asset {asset_name!r}")
        raw = ap.read_bytes()
        if len(raw) != int(meta["size"]):
            raise IscOtaError(f"{asset_name}: size mismatch ({len(raw)} != {meta['size']})")
        got_sha = hashlib.sha256(raw).hexdigest()
        if got_sha != meta["sha256"]:
            raise IscOtaError(f"{asset_name}: SHA-256 mismatch ({got_sha[:12]} != {meta['sha256'][:12]})")
    return manifest
