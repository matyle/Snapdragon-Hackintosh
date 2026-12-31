#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Zero-dependency RFC 8032 Ed25519 manifest signing, verification, and anti-rollback for X1E OTA.

Pure-Python implementation using only `hashlib.sha512` so it runs identically on macOS,
Linux, and minimal `initramfs.img` RAM Recovery environments without pip or OpenSSL CLI
dependencies. Validated against RFC 8032 Section 7.1 test vectors in `test_wifi_updater.py`.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# Ed25519 curve constants (RFC 8032 Section 5.1)
_P = (1 << 255) - 19
_L = (1 << 252) + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _P - 2, _P)) % _P
_I = pow(2, (_P - 1) // 4, _P)

SIG_FILENAME = "update-manifest.json.sig"
TRUSTED_PUBKEYS_FILENAME = "trusted_pubkeys.json"
SECURITY_STATE_FILENAME = "ota_security_state.json"


class OtaSignatureError(RuntimeError):
    """Raised when Ed25519 manifest signature or anti-rollback verification fails."""


def _sha512(data: bytes) -> bytes:
    return hashlib.sha512(data).digest()


def _xrecover(y: int) -> int:
    xx = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P != 0:
        x = (x * _I) % _P
    if x % 2 != 0:
        x = _P - x
    return x


_BY = (4 * pow(5, _P - 2, _P)) % _P
_BX = _xrecover(_BY)
_B = (_BX % _P, _BY % _P, 1, (_BX * _BY) % _P)


def _point_add(p1: Tuple[int, int, int, int], p2: Tuple[int, int, int, int]) -> Tuple[int, int, int, int]:
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = ((y1 - x1) * (y2 - x2)) % _P
    b = ((y1 + x1) * (y2 + x2)) % _P
    c = (2 * _D * t1 * t2) % _P
    d = (2 * z1 * z2) % _P
    e = (b - a) % _P
    f = (d - c) % _P
    g = (d + c) % _P
    h = (b + a) % _P
    return ((e * f) % _P, (g * h) % _P, (f * g) % _P, (e * h) % _P)


def _scalar_mult(s: int, pt: Tuple[int, int, int, int]) -> Tuple[int, int, int, int]:
    res = (0, 1, 1, 0)
    addend = pt
    while s > 0:
        if s & 1:
            res = _point_add(res, addend)
        addend = _point_add(addend, addend)
        s >>= 1
    return res


def _point_encode(pt: Tuple[int, int, int, int]) -> bytes:
    x, y, z, _ = pt
    zi = pow(z, _P - 2, _P)
    x = (x * zi) % _P
    y = (y * zi) % _P
    bits = y | ((x & 1) << 255)
    return bits.to_bytes(32, "little")


def _point_decode(enc: bytes) -> Tuple[int, int, int, int]:
    if len(enc) != 32:
        raise OtaSignatureError("invalid Ed25519 point length")
    y = int.from_bytes(enc, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    if y >= _P:
        raise OtaSignatureError("invalid Ed25519 y coordinate")
    xx = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P != 0:
        x = (x * _I) % _P
    if (x * x - xx) % _P != 0:
        raise OtaSignatureError("invalid Ed25519 curve point")
    if x == 0 and sign == 1:
        raise OtaSignatureError("non-canonical Ed25519 point")
    if (x & 1) != sign:
        x = _P - x
    return (x, y, 1, (x * y) % _P)


def _clamp_scalar(h_lo: bytes) -> int:
    a = int.from_bytes(h_lo, "little")
    a &= ~7
    a &= ~(1 << 255)
    a |= 1 << 254
    return a


def ed25519_public_from_seed(seed: bytes) -> bytes:
    if len(seed) != 32:
        raise ValueError("Ed25519 seed must be 32 bytes")
    h = _sha512(seed)
    a = _clamp_scalar(h[:32])
    return _point_encode(_scalar_mult(a, _B))


def ed25519_sign(seed: bytes, message: bytes) -> bytes:
    if len(seed) != 32:
        raise ValueError("Ed25519 seed must be 32 bytes")
    h = _sha512(seed)
    a = _clamp_scalar(h[:32])
    prefix = h[32:]
    pk = _point_encode(_scalar_mult(a, _B))
    r = int.from_bytes(_sha512(prefix + message), "little") % _L
    r_enc = _point_encode(_scalar_mult(r, _B))
    k = int.from_bytes(_sha512(r_enc + pk + message), "little") % _L
    s = (r + k * a) % _L
    return r_enc + s.to_bytes(32, "little")


def ed25519_verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    if len(public_key) != 32 or len(signature) != 64:
        return False
    r_enc = signature[:32]
    s = int.from_bytes(signature[32:], "little")
    if s >= _L:
        return False
    try:
        a_pt = _point_decode(public_key)
        r_pt = _point_decode(r_enc)
    except OtaSignatureError:
        return False
    k = int.from_bytes(_sha512(r_enc + public_key + message), "little") % _L
    lhs = _scalar_mult(s, _B)
    rhs = _point_add(r_pt, _scalar_mult(k, a_pt))
    return _point_encode(lhs) == _point_encode(rhs)


# ---------------------------------------------------------------------------
# Keypair & Manifest Signature File Helpers
# ---------------------------------------------------------------------------

def key_id_from_pubkey(pubkey: bytes) -> str:
    return hashlib.sha256(pubkey).hexdigest()[:16]


def generate_keypair(priv_path: Path, pub_path: Path, *, label: str = "x1e-ota-owner") -> dict:
    seed = secrets.token_bytes(32)
    pub = ed25519_public_from_seed(seed)
    kid = key_id_from_pubkey(pub)
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    priv_doc = {
        "schema": 1,
        "alg": "Ed25519",
        "key_id": kid,
        "label": label,
        "created_utc": now,
        "seed_hex": seed.hex(),
        "pubkey_hex": pub.hex(),
    }
    pub_doc = {
        "schema": 1,
        "keys": [
            {
                "alg": "Ed25519",
                "key_id": kid,
                "label": label,
                "created_utc": now,
                "pubkey_hex": pub.hex(),
            }
        ],
    }
    priv_path.parent.mkdir(parents=True, exist_ok=True)
    pub_path.parent.mkdir(parents=True, exist_ok=True)
    priv_path.write_text(json.dumps(priv_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    try:
        os.chmod(priv_path, 0o600)
    except OSError:
        pass
    pub_path.write_text(json.dumps(pub_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {"key_id": kid, "pubkey_hex": pub.hex(), "priv_path": str(priv_path), "pub_path": str(pub_path)}


def load_private_seed(priv_path: Path) -> Tuple[bytes, bytes, str]:
    doc = json.loads(priv_path.read_text(encoding="utf-8"))
    if doc.get("alg") != "Ed25519" or not doc.get("seed_hex"):
        raise OtaSignatureError(f"invalid Ed25519 private key file: {priv_path}")
    seed = bytes.fromhex(str(doc["seed_hex"]))
    pub = ed25519_public_from_seed(seed)
    return seed, pub, key_id_from_pubkey(pub)


def load_trusted_pubkeys(paths: Sequence[Path]) -> Dict[str, bytes]:
    """Load trusted Ed25519 public keys from one or more `trusted_pubkeys.json` files."""
    keys: Dict[str, bytes] = {}
    for p in paths:
        if not p.is_file():
            continue
        doc = json.loads(p.read_text(encoding="utf-8"))
        entries = doc.get("keys") if isinstance(doc, dict) else None
        if isinstance(entries, list):
            for item in entries:
                if not isinstance(item, dict) or item.get("alg") != "Ed25519":
                    continue
                raw = bytes.fromhex(str(item.get("pubkey_hex") or ""))
                if len(raw) == 32:
                    keys[key_id_from_pubkey(raw)] = raw
        elif isinstance(doc, dict) and doc.get("alg") == "Ed25519" and doc.get("pubkey_hex"):
            raw = bytes.fromhex(str(doc["pubkey_hex"]))
            if len(raw) == 32:
                keys[key_id_from_pubkey(raw)] = raw
    return keys


def sign_manifest_bytes(manifest_bytes: bytes, priv_path: Path) -> bytes:
    seed, pub, kid = load_private_seed(priv_path)
    sig = ed25519_sign(seed, manifest_bytes)
    doc = {
        "schema": 1,
        "alg": "Ed25519",
        "key_id": kid,
        "pubkey_hex": pub.hex(),
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "signature_hex": sig.hex(),
        "signed_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    return (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode("utf-8")


def verify_manifest_signature(
    manifest_bytes: bytes,
    sig_bytes: Optional[bytes],
    trusted_pubkeys: Dict[str, bytes],
) -> str:
    """Verify detached Ed25519 signature over raw `update-manifest.json` bytes. Returns matched `key_id`."""
    if not trusted_pubkeys:
        raise OtaSignatureError(
            "no trusted Ed25519 public keys configured on ESP/Updater "
            "(install trusted_pubkeys.json before applying unattended OTA)"
        )
    if not sig_bytes:
        raise OtaSignatureError(f"missing {SIG_FILENAME} (unsigned OTA rejected)")
    try:
        doc = json.loads(sig_bytes.decode("utf-8"))
        if not isinstance(doc, dict) or doc.get("alg") != "Ed25519":
            raise OtaSignatureError("unsupported signature algorithm (expected Ed25519)")
        kid = str(doc.get("key_id") or "")
        sig = bytes.fromhex(str(doc.get("signature_hex") or ""))
    except OtaSignatureError:
        raise
    except Exception as exc:
        raise OtaSignatureError(f"malformed {SIG_FILENAME}: {exc}") from exc

    if kid not in trusted_pubkeys:
        raise OtaSignatureError(f"untrusted Ed25519 signing key_id={kid!r}")
    pub = trusted_pubkeys[kid]
    if not ed25519_verify(pub, manifest_bytes, sig):
        raise OtaSignatureError(f"Ed25519 signature verification FAILED for key_id={kid!r}")
    return kid


def verify_anti_rollback(
    manifest: dict,
    *,
    last_applied_release_seq: int,
    allow_same_seq: bool = False,
) -> int:
    """Enforce strictly monotonic `release_seq` in signed manifests to block downgrade replays."""
    raw_seq = manifest.get("release_seq")
    if not isinstance(raw_seq, int) or isinstance(raw_seq, bool) or raw_seq <= 0:
        raise OtaSignatureError("manifest missing positive integer `release_seq` required for anti-rollback")
    if last_applied_release_seq > 0:
        if raw_seq < last_applied_release_seq or (not allow_same_seq and raw_seq == last_applied_release_seq):
            raise OtaSignatureError(
                f"anti-rollback rejected manifest release_seq={raw_seq} "
                f"(must be {'>=' if allow_same_seq else '>'} last applied release_seq={last_applied_release_seq})"
            )
    return raw_seq
