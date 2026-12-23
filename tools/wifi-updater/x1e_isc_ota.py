#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""iSC one-shot boot mailbox, 4 KiB self-indexing OTA chunk staging, and Ed25519 signing.

Enables Apple-style zero-external-OS closed-loop updates from inside macOS (including over SSH):
1. On macOS, normal unprivileged files are written to `/Volumes/iSCBase/`:
   - `.x1e-ota-payload.chunks`: sequence of 4 KiB `X1EOTAC1` self-indexing blocks carrying the
     verified OTA tar bundle (`(request_id, chunk_index, payload_len, data[4064])`), immune to
     APFS file block fragmentation.
   - `.x1e-ota-mailbox.bin`: 4 KiB `X1EMBOX1` request block (replicated 4x = 16 KiB) pointing
     `UniXNU.efi` to `x1e-updater` (mode 2: apply staged OTA once) or any menu entry (mode 1:
     one-shot OS/entry switch, e.g. `macos-prev`).
2. At next boot, `UniXNU.efi` scans the `Apple_APFS_ISC` GPT partition (`69646961-...`) strictly
   read-only (`EFI_BLOCK_IO_PROTOCOL.ReadBlocks`), records `(Seq, RequestId)` into
   `\\EFI\\UniXNU\\Updater\\last_mailbox.bin` on its own FAT32 ESP (`Flush()` before booting so an
   interrupted boot can never loop), and boots `x1e-updater` with zero keypresses.
3. Inside RAM Linux, `x1e_updater_ui.py` scans `iSC` read-only (`O_RDONLY`), reassembles all
   `X1EOTAC1` chunks matching `request_id`, verifies full 256-bit `SHA-256` + optional owner
   `Ed25519` signature + `DarwinBoot` structural preflight, atomically updates ESP (preserving
   machine `.adt`/`.trustcache` and rotating `Payloads.prev`), records `last_applied_ota.json`,
   arms one-shot `BootNext`, and reboots straight back into macOS.

Neither `UniXNU.efi` nor RAM Linux ever writes a single byte to `iSC` or APFS.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import secrets
import struct
import tarfile
import time
import uuid
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ISC_PART_GUID = uuid.UUID("69646961-6700-11AA-AA11-00306543ECAC")

BLOCK_SIZE = 4096
SCAN_WINDOW = 1024 * 1024  # 1 MiB streaming scan window

MBOX_MAGIC = b"X1EMBOX1"
MBOX_VERSION = 1
MBOX_MODE_BOOT_ONCE = 1
MBOX_MODE_APPLY_OTA_ONCE = 2

# Matches `UNIXNU_ISC_MAILBOX` in `patches/efi/unixnu-isc-boot-mailbox.patch` (152 bytes)
MBOX_HDR_FMT = "<8sIIQ16sIIQ32s64s"
MBOX_HDR_SIZE = struct.calcsize(MBOX_HDR_FMT)
assert MBOX_HDR_SIZE == 152

# Matches `UNIXNU_ISC_CONSUMED` in `patches/efi/unixnu-isc-boot-mailbox.patch` (24 bytes)
CONSUMED_FMT = "<Q16s"
CONSUMED_SIZE = struct.calcsize(CONSUMED_FMT)
assert CONSUMED_SIZE == 24

CHUNK_MAGIC = b"X1EOTAC1"
CHUNK_HDR_FMT = "<8s16sIHH"
CHUNK_HDR_SIZE = struct.calcsize(CHUNK_HDR_FMT)
assert CHUNK_HDR_SIZE == 32
CHUNK_DATA_CAP = BLOCK_SIZE - CHUNK_HDR_SIZE
assert CHUNK_DATA_CAP == 4064

MAILBOX_FILENAME = ".x1e-ota-mailbox.bin"
PAYLOAD_CHUNKS_FILENAME = ".x1e-ota-payload.chunks"
STAGE_META_FILENAME = ".x1e-ota-meta.json"
MANIFEST_SIG_CONTEXT = b"X1E-OTA-MANIFEST-v1\n"


class IscOtaError(RuntimeError):
    """Raised when staging, scanning, reassembly, or signature verification fails."""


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
# Pure-Python RFC 8032 Ed25519 (zero C dependencies for minimal initramfs)
# ---------------------------------------------------------------------------

_ED_P = (1 << 255) - 19
_ED_L = (1 << 252) + 27742317777372353535851937790883648493
_ED_D = (-121665 * pow(121666, _ED_P - 2, _ED_P)) % _ED_P
_ED_I = pow(2, (_ED_P - 1) // 4, _ED_P)


def _ed_recover_x(y: int, sign: int) -> Optional[int]:
    if y >= _ED_P:
        return None
    x2 = ((y * y - 1) * pow(_ED_D * y * y + 1, _ED_P - 2, _ED_P)) % _ED_P
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_ED_P + 3) // 8, _ED_P)
    if (x * x - x2) % _ED_P != 0:
        x = (x * _ED_I) % _ED_P
    if (x * x - x2) % _ED_P != 0:
        return None
    if (x & 1) != sign:
        x = _ED_P - x
    return x


_BY = (4 * pow(5, _ED_P - 2, _ED_P)) % _ED_P
_BX = _ed_recover_x(_BY, 0)
assert _BX is not None
_ED_B = (_BX, _BY, 1, (_BX * _BY) % _ED_P)


def _ed_add(
    p1: Tuple[int, int, int, int],
    p2: Tuple[int, int, int, int],
) -> Tuple[int, int, int, int]:
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = ((y1 - x1) * (y2 - x2)) % _ED_P
    b = ((y1 + x1) * (y2 + x2)) % _ED_P
    c = (t1 * 2 * _ED_D * t2) % _ED_P
    d = (z1 * 2 * z2) % _ED_P
    e = (b - a) % _ED_P
    f = (d - c) % _ED_P
    g = (d + c) % _ED_P
    h = (b + a) % _ED_P
    return (e * f) % _ED_P, (g * h) % _ED_P, (f * g) % _ED_P, (e * h) % _ED_P


def _ed_mul(pt: Tuple[int, int, int, int], scalar: int) -> Tuple[int, int, int, int]:
    acc = (0, 1, 1, 0)
    addend = pt
    k = scalar
    while k > 0:
        if k & 1:
            acc = _ed_add(acc, addend)
        addend = _ed_add(addend, addend)
        k >>= 1
    return acc


def _ed_encode_point(pt: Tuple[int, int, int, int]) -> bytes:
    x, y, z, _ = pt
    zi = pow(z, _ED_P - 2, _ED_P)
    ax = (x * zi) % _ED_P
    ay = (y * zi) % _ED_P
    enc = bytearray(ay.to_bytes(32, "little"))
    enc[31] |= (ax & 1) << 7
    return bytes(enc)


def _ed_decode_point(raw: bytes) -> Optional[Tuple[int, int, int, int]]:
    if len(raw) != 32:
        return None
    y_bytes = bytearray(raw)
    sign = (y_bytes[31] >> 7) & 1
    y_bytes[31] &= 0x7F
    y = int.from_bytes(y_bytes, "little")
    x = _ed_recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, (x * y) % _ED_P)


def _ed_secret_expand(seed32: bytes) -> Tuple[int, bytes]:
    if len(seed32) != 32:
        raise ValueError("Ed25519 private seed must be 32 bytes")
    h = bytearray(hashlib.sha512(seed32).digest())
    h[0] &= 248
    h[31] &= 127
    h[31] |= 64
    s = int.from_bytes(h[:32], "little")
    return s, bytes(h[32:])


def ed25519_public_from_seed(seed32: bytes) -> bytes:
    s, _ = _ed_secret_expand(seed32)
    return _ed_encode_point(_ed_mul(_ED_B, s))


def ed25519_keygen() -> Tuple[bytes, bytes]:
    """Return `(private_seed_32B, public_key_32B)`."""
    seed = secrets.token_bytes(32)
    return seed, ed25519_public_from_seed(seed)


def ed25519_sign(seed32: bytes, message: bytes) -> bytes:
    """Sign `message` using a 32-byte RFC 8032 Ed25519 private seed; returns 64-byte signature."""
    s, prefix = _ed_secret_expand(seed32)
    pub = _ed_encode_point(_ed_mul(_ED_B, s))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _ED_L
    r_enc = _ed_encode_point(_ed_mul(_ED_B, r))
    k = int.from_bytes(hashlib.sha512(r_enc + pub + message).digest(), "little") % _ED_L
    s_scalar = (r + k * s) % _ED_L
    return r_enc + s_scalar.to_bytes(32, "little")


def ed25519_verify(pubkey32: bytes, message: bytes, signature64: bytes) -> bool:
    """Verify a 64-byte RFC 8032 Ed25519 signature against a 32-byte public key."""
    if len(pubkey32) != 32 or len(signature64) != 64:
        return False
    a_pt = _ed_decode_point(pubkey32)
    r_pt = _ed_decode_point(signature64[:32])
    if a_pt is None or r_pt is None:
        return False
    s_scalar = int.from_bytes(signature64[32:], "little")
    if s_scalar >= _ED_L:
        return False
    k = int.from_bytes(hashlib.sha512(signature64[:32] + pubkey32 + message).digest(), "little") % _ED_L
    lhs = _ed_encode_point(_ed_mul(_ED_B, s_scalar))
    rhs = _ed_encode_point(_ed_add(r_pt, _ed_mul(a_pt, k)))
    return secrets.compare_digest(lhs, rhs)


def parse_hex_key(text: str, expected_bytes: int, label: str) -> bytes:
    cleaned = "".join(
        ln.strip() for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")
    )
    try:
        raw = bytes.fromhex(cleaned)
    except ValueError as exc:
        raise IscOtaError(f"invalid hex in {label}: {exc}") from exc
    if len(raw) != expected_bytes:
        raise IscOtaError(f"{label} must be {expected_bytes} bytes ({expected_bytes * 2} hex chars)")
    return raw


def sign_manifest_bytes(manifest_bytes: bytes, seed32: bytes) -> dict:
    pub = ed25519_public_from_seed(seed32)
    sig = ed25519_sign(seed32, MANIFEST_SIG_CONTEXT + manifest_bytes)
    return {
        "alg": "ed25519",
        "context": "X1E-OTA-MANIFEST-v1",
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "pubkey": pub.hex(),
        "sig": sig.hex(),
    }


def verify_manifest_signature(manifest_bytes: bytes, sig_doc: dict, trusted_pubkey32: bytes) -> None:
    if not isinstance(sig_doc, dict) or sig_doc.get("alg") != "ed25519":
        raise IscOtaError("update-manifest.sig missing or unsupported algorithm (expected ed25519)")
    if sig_doc.get("context") != "X1E-OTA-MANIFEST-v1":
        raise IscOtaError(f"unexpected signature context: {sig_doc.get('context')!r}")
    want_sha = hashlib.sha256(manifest_bytes).hexdigest()
    if sig_doc.get("manifest_sha256") != want_sha:
        raise IscOtaError("update-manifest.sig manifest_sha256 mismatch")
    try:
        doc_pub = bytes.fromhex(str(sig_doc.get("pubkey", "")))
        sig_raw = bytes.fromhex(str(sig_doc.get("sig", "")))
    except ValueError as exc:
        raise IscOtaError(f"malformed hex in update-manifest.sig: {exc}") from exc
    if not secrets.compare_digest(doc_pub, trusted_pubkey32):
        raise IscOtaError(
            f"OTA bundle signed by untrusted public key {doc_pub.hex()[:16]}... "
            f"(expected owner key {trusted_pubkey32.hex()[:16]}...)"
        )
    if not ed25519_verify(trusted_pubkey32, MANIFEST_SIG_CONTEXT + manifest_bytes, sig_raw):
        raise IscOtaError("Ed25519 signature verification FAILED for update-manifest.json")


# ---------------------------------------------------------------------------
# 4 KiB Mailbox & Self-Indexing Payload Chunk Codec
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


def pack_consumed_state(seq: int, request_id: bytes) -> bytes:
    if len(request_id) != 16:
        raise ValueError("request_id must be 16 bytes")
    return struct.pack(CONSUMED_FMT, seq, request_id)


def unpack_consumed_state(raw: bytes) -> Tuple[int, bytes]:
    if len(raw) < CONSUMED_SIZE:
        return 0, b"\x00" * 16
    return struct.unpack_from(CONSUMED_FMT, raw, 0)


def encode_payload_chunks(payload: bytes, request_id: bytes) -> Tuple[bytes, int]:
    """Split `payload` into 4,096-byte `X1EOTAC1` self-indexing blocks."""
    if len(request_id) != 16:
        raise ValueError("request_id must be 16 bytes")
    out = io.BytesIO()
    total_chunks = 0
    for off in range(0, len(payload), CHUNK_DATA_CAP):
        piece = payload[off : off + CHUNK_DATA_CAP]
        hdr = struct.pack(CHUNK_HDR_FMT, CHUNK_MAGIC, request_id, total_chunks, len(piece), 0)
        padded = piece if len(piece) == CHUNK_DATA_CAP else piece.ljust(CHUNK_DATA_CAP, b"\x00")
        out.write(hdr + padded)
        total_chunks += 1
    return out.getvalue(), total_chunks


# ---------------------------------------------------------------------------
# macOS Userland Staging into `/Volumes/iSCBase/`
# ---------------------------------------------------------------------------

def _fsync_write_atomic(dst: Path, data: bytes) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f"{dst.name}.tmp.{os.getpid()}"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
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
    mbox_p = isc_dir / MAILBOX_FILENAME
    if mbox_p.is_file():
        try:
            parsed = unpack_mailbox_block(mbox_p.read_bytes()[:BLOCK_SIZE])
            if parsed:
                prev_seq = parsed.seq
        except OSError:
            pass
    now_us = time.time_ns() // 1_000
    return max(prev_seq + 1, now_us)


def cleanup_isc_dir(isc_dir: Path) -> List[str]:
    removed: List[str] = []
    for name in (MAILBOX_FILENAME, PAYLOAD_CHUNKS_FILENAME, STAGE_META_FILENAME):
        p = isc_dir / name
        if p.exists() or p.is_symlink():
            p.unlink()
            removed.append(name)
    return removed


def pack_ota_release_dir_to_tar(ota_dir: Path) -> bytes:
    """Pack a validated `publish_release.py` directory (`update-manifest.json` + assets + optional `.sig`)
    into an uncompressed deterministic tar archive for 4 KiB `X1EOTAC1` chunking.
    """
    manifest_p = ota_dir / "update-manifest.json"
    if not manifest_p.is_file():
        raise IscOtaError(f"missing {manifest_p}")
    manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
    names = ["update-manifest.json"]
    if (ota_dir / "update-manifest.sig").is_file():
        names.append("update-manifest.sig")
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
    """Write `X1EOTAC1` chunks first, fsync, and then publish `X1EMBOX1` into `isc_dir`."""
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

    cleanup_isc_dir(isc_dir)
    _fsync_write_atomic(isc_dir / PAYLOAD_CHUNKS_FILENAME, chunks_blob)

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
    _fsync_write_atomic(isc_dir / MAILBOX_FILENAME, pack_mailbox_block(mbox) * 4)

    meta = {
        "seq": mbox.seq,
        "request_id": mbox.request_id_hex,
        "mode": mbox.mode,
        "target_entry_id": mbox.target_entry_id,
        "total_chunks": mbox.total_chunks,
        "total_bytes": mbox.total_bytes,
        "payload_sha256": mbox.payload_sha256_hex,
        "staged_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        **(meta_extra or {}),
    }
    _fsync_write_atomic(
        isc_dir / STAGE_META_FILENAME,
        (json.dumps(meta, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )
    return mbox


def stage_boot_once_to_isc_dir(isc_dir: Path, target_entry_id: str) -> IscMailbox:
    """Arm a lightweight one-shot boot entry switch (e.g. `macos-prev` or `x1e-updater`) via `X1EMBOX1`."""
    if not isc_dir.is_dir():
        raise IscOtaError(f"iSC staging mount directory does not exist: {isc_dir}")
    seq = _next_monotonic_seq(isc_dir)
    req_id = secrets.token_bytes(16)
    cleanup_isc_dir(isc_dir)
    mbox = IscMailbox(
        seq=seq,
        request_id=req_id,
        mode=MBOX_MODE_BOOT_ONCE,
        total_chunks=0,
        total_bytes=0,
        payload_sha256=b"\x00" * 32,
        target_entry_id=target_entry_id,
    )
    _fsync_write_atomic(isc_dir / MAILBOX_FILENAME, pack_mailbox_block(mbox) * 4)
    meta = {
        "seq": mbox.seq,
        "request_id": mbox.request_id_hex,
        "mode": mbox.mode,
        "target_entry_id": mbox.target_entry_id,
        "staged_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    _fsync_write_atomic(
        isc_dir / STAGE_META_FILENAME,
        (json.dumps(meta, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )
    return mbox


# ---------------------------------------------------------------------------
# Read-Only (`O_RDONLY`) Raw iSC Partition Scanner & Payload Reassembler
# ---------------------------------------------------------------------------

def locate_isc_byte_range(source: Path) -> Tuple[Path, int, int]:
    """Return `(device_or_image_path, start_byte, length_bytes)` for the Apple_APFS_ISC partition.

    Accepts either:
    - A whole-disk block device or GPT disk image (e.g. `/dev/nvme0n1`): parses LBA 1 GPT for `69646961-...`.
    - A partition block device or raw partition image (e.g. `/dev/nvme0n1p8` or `isc.img`): returns `(source, 0, size)`.
    """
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

        end = f.seek(0, os.SEEK_END)
        return source, 0, end


def scan_isc_best_mailbox(source: Path) -> Optional[IscMailbox]:
    """Scan `source` strictly read-only on 4 KiB boundaries for the highest-sequence valid `X1EMBOX1`."""
    dev_path, start_byte, length_bytes = locate_isc_byte_range(source)
    best: Optional[IscMailbox] = None
    with open(dev_path, "rb") as f:
        f.seek(start_byte)
        rem = length_bytes - (length_bytes % BLOCK_SIZE)
        while rem >= BLOCK_SIZE:
            to_read = min(SCAN_WINDOW, rem)
            buf = f.read(to_read)
            if len(buf) < BLOCK_SIZE:
                break
            rem -= len(buf)
            # Fast substring hop over 1 MiB buffer instead of Python loop over every 4 KiB page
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
    """Scan `source` strictly read-only for all `X1EOTAC1` chunks matching `mbox.request_id`,
    reassemble in `chunk_index` order, and verify `len == mbox.total_bytes` and full `SHA-256`!
    """
    if mbox.mode != MBOX_MODE_APPLY_OTA_ONCE or mbox.total_chunks == 0 or mbox.total_bytes == 0:
        raise IscOtaError("mailbox does not carry a staged OTA payload")
    if mbox.total_bytes > 512 * 1024 * 1024 or mbox.total_chunks > 131072:
        raise IscOtaError(f"staged OTA payload exceeds safety cap ({mbox.total_bytes} bytes)")

    dev_path, start_byte, length_bytes = locate_isc_byte_range(source)
    found_chunks: Dict[int, bytes] = {}
    needle = CHUNK_MAGIC + mbox.request_id  # 24-byte exact prefix filter!

    with open(dev_path, "rb") as f:
        f.seek(start_byte)
        rem = length_bytes - (length_bytes % BLOCK_SIZE)
        while rem >= BLOCK_SIZE and len(found_chunks) < mbox.total_chunks:
            to_read = min(SCAN_WINDOW, rem)
            buf = f.read(to_read)
            if len(buf) < BLOCK_SIZE:
                break
            rem -= len(buf)
            search_pos = 0
            while True:
                hit = buf.find(needle, search_pos)
                if hit == -1:
                    break
                search_pos = hit + 24
                if (hit % BLOCK_SIZE) != 0 or hit + BLOCK_SIZE > len(buf):
                    continue
                _mg, _rid, cidx, plen, _rsv = struct.unpack_from(CHUNK_HDR_FMT, buf, hit)
                if cidx >= mbox.total_chunks or plen == 0 or plen > CHUNK_DATA_CAP:
                    continue
                if cidx not in found_chunks:
                    found_chunks[cidx] = buf[hit + CHUNK_HDR_SIZE : hit + CHUNK_HDR_SIZE + plen]

    if len(found_chunks) != mbox.total_chunks:
        missing = sorted(set(range(mbox.total_chunks)) - set(found_chunks.keys()))
        raise IscOtaError(
            f"incomplete staged OTA payload on iSC: found {len(found_chunks)}/{mbox.total_chunks} chunks "
            f"(first missing: {missing[:8]})"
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


def extract_and_verify_ota_tar(
    ota_tar_bytes: bytes,
    dest_dir: Path,
    *,
    trusted_pubkey32: Optional[bytes] = None,
) -> dict:
    """Safely extract `ota_tar_bytes` into `dest_dir`, verify optional owner Ed25519 signature,
    and verify every asset's exact size and SHA-256 against `update-manifest.json`.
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
    manifest_bytes = manifest_p.read_bytes()
    manifest = json.loads(manifest_bytes.decode("utf-8"))

    sig_p = dest_dir / "update-manifest.sig"
    if trusted_pubkey32 is not None:
        if not sig_p.is_file():
            raise IscOtaError(
                "owner_ed25519.pub is configured on ESP, so unsigned OTA bundles (missing update-manifest.sig) are rejected"
            )
        sig_doc = json.loads(sig_p.read_text(encoding="utf-8"))
        verify_manifest_signature(manifest_bytes, sig_doc, trusted_pubkey32)
    elif sig_p.is_file():
        # Even without a pinned owner key on ESP, verify self-consistency of an attached signature
        sig_doc = json.loads(sig_p.read_text(encoding="utf-8"))
        doc_pub = parse_hex_key(str(sig_doc.get("pubkey", "")), 32, "update-manifest.sig pubkey")
        verify_manifest_signature(manifest_bytes, sig_doc, doc_pub)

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
