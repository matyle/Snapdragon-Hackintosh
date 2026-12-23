#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Package, sign, serve on LAN, or publish to GitHub Releases an X1E OTA update bundle.

The Yoga on-ESP RAM Wi-Fi Updater (`x1e_updater_ui.py`) and in-macOS/SSH Closed-Loop
Remote Updater (`remote_ota.py`) consume `update-manifest.json` (plus optional Ed25519
owner signature `update-manifest.sig`) and update only changed components on `<ESP>/EFI/UniXNU/`.

Privacy & licensing safety by default:
- `kc-x1e.macho.adt` (contains per-machine serial/MLB/ECID/UUIDs) and
  `kc-x1e.macho.trustcache` (Apple IPSW trust cache) are **excluded by default** so
  bundles uploaded to a public GitHub Release never leak machine secrets or Apple files.
  The on-device updater automatically preserves the device's existing `.adt` and
  `.trustcache` on the ESP when those sidecars are absent from `update-manifest.json`.
- For private LAN serving (`serve --include-local-sidecars`), you may optionally include
  your local `.adt` and `.trustcache` when pushing directly from your own Mac/PC.

Usage:
  # 0. (Optional) Generate an Ed25519 owner signing keypair for cryptographic OTA verification
  python3 tools/wifi-updater/publish_release.py keygen --out-prefix ~/.config/x1e-ota/owner_ed25519

  # 1. Pack `build/efi/` into `build/ota-release/` (optionally signed with --sign-key)
  python3 tools/wifi-updater/publish_release.py pack [--sign-key ~/.config/x1e-ota/owner_ed25519.key]

  # 2. Serve instantly on LAN for Yoga's boot-menu Wi-Fi Updater or remote_ota.py
  python3 tools/wifi-updater/publish_release.py serve [--port 8765]

  # 3. Publish to your own GitHub Fork Release
  python3 tools/wifi-updater/publish_release.py github --repo <owner>/Snapdragon-Hackintosh --tag v2026.12.23
"""
from __future__ import annotations

import argparse
import functools
import http.server
import importlib.util
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]

SPEC = importlib.util.spec_from_file_location("x1e_update", ROOT / "tools" / "update.py")
assert SPEC is not None and SPEC.loader is not None
UPDATE_MOD = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = UPDATE_MOD
SPEC.loader.exec_module(UPDATE_MOD)

ISC_SPEC = importlib.util.spec_from_file_location("x1e_isc_ota", HERE / "x1e_isc_ota.py")
assert ISC_SPEC is not None and ISC_SPEC.loader is not None
ISC_MOD = importlib.util.module_from_spec(ISC_SPEC)
sys.modules[ISC_SPEC.name] = ISC_MOD
ISC_SPEC.loader.exec_module(ISC_MOD)


def detect_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def generate_owner_keypair(out_prefix: Path, *, force: bool = False) -> tuple[Path, Path]:
    key_path = Path(f"{out_prefix}.key")
    pub_path = Path(f"{out_prefix}.pub")
    if not force and (key_path.exists() or pub_path.exists()):
        raise UPDATE_MOD.UpdateError(f"key files already exist at {key_path} / {pub_path} (pass --force to overwrite)")
    seed, pub = ISC_MOD.ed25519_keygen()
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key_text = (
        "# X1E OTA Owner Ed25519 Private Seed (KEEP SECRET — NEVER COMMIT TO GIT)\n"
        f"{seed.hex()}\n"
    )
    pub_text = (
        "# X1E OTA Owner Ed25519 Public Key (install to <ESP>/EFI/UniXNU/Updater/owner_ed25519.pub)\n"
        f"{pub.hex()}\n"
    )
    UPDATE_MOD.atomic_write_verified(key_path, key_text.encode("utf-8"), mode=0o600)
    UPDATE_MOD.atomic_write_verified(pub_path, pub_text.encode("utf-8"), mode=0o644)
    return key_path, pub_path


def pack_ota_bundle(
    out_dir: Path,
    *,
    efi_dir: Path,
    kc_dir: Path,
    config_path: Path,
    profile: str,
    version_tag: str,
    include_local_sidecars: bool,
    sign_key_path: Optional[Path] = None,
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    loader = efi_dir / "UniXNU.efi"
    driver = efi_dir / "DarwinBoot.efi"
    kc = kc_dir / "kc-x1e.macho"
    addon = kc_dir / "kc-x1e.macho.gpuaddon"
    adt = kc_dir / "kc-x1e.macho.adt"
    tc = kc_dir / "kc-x1e.macho.trustcache"

    for req in (loader, driver, kc, config_path):
        if not req.is_file() or req.stat().st_size == 0:
            raise UPDATE_MOD.UpdateError(f"missing or empty artifact: {req}")

    UPDATE_MOD.verify_pe_arm64(loader.read_bytes(), "UniXNU.efi")
    UPDATE_MOD.verify_pe_arm64(driver.read_bytes(), "DarwinBoot.efi")
    UPDATE_MOD.verify_kc_fileset(kc.read_bytes(), "kc-x1e.macho")
    if adt.is_file():
        UPDATE_MOD.verify_adt_and_addon(
            adt.read_bytes(),
            addon.read_bytes() if addon.is_file() else None,
            label="kc-x1e.macho.adt",
        )
    if tc.is_file():
        UPDATE_MOD.verify_trustcache_bundle(tc.read_bytes(), "kc-x1e.macho.trustcache")
    _, _, errs = UPDATE_MOD.BOOTARGS_MOD.check_file(config_path)
    if errs:
        raise UPDATE_MOD.UpdateError("unixnu.toml invalid:\n  " + "\n  ".join(errs))

    seed32: Optional[bytes] = None
    if sign_key_path is not None:
        if not sign_key_path.is_file():
            raise UPDATE_MOD.UpdateError(f"signing key not found: {sign_key_path}")
        seed32 = ISC_MOD.parse_hex_key(sign_key_path.read_text(encoding="utf-8"), 32, str(sign_key_path))

    entries: List[tuple[str, str, Path]] = [
        ("UniXNU.efi", "UniXNU.efi", loader),
        ("DarwinBoot.efi", "Drivers/DarwinBoot.efi", driver),
        ("kc-x1e.macho", "Payloads/kc-x1e.macho", kc),
        ("unixnu.toml", "unixnu.toml", config_path),
    ]
    if addon.is_file():
        entries.append(("kc-x1e.macho.gpuaddon", "Payloads/kc-x1e.macho.gpuaddon", addon))
    if include_local_sidecars:
        if adt.is_file():
            entries.append(("kc-x1e.macho.adt", "Payloads/kc-x1e.macho.adt", adt))
        if tc.is_file():
            entries.append(("kc-x1e.macho.trustcache", "Payloads/kc-x1e.macho.trustcache", tc))

    files_meta: Dict[str, dict] = {}
    sha_lines: List[str] = []
    for old in out_dir.iterdir():
        if old.is_file():
            old.unlink()

    for asset_name, esp_rel, src_path in entries:
        data = src_path.read_bytes()
        digest = UPDATE_MOD.sha256_bytes(data)
        UPDATE_MOD.atomic_write_verified(out_dir / asset_name, data)
        files_meta[asset_name] = {
            "esp_rel": esp_rel,
            "sha256": digest,
            "size": len(data),
        }
        sha_lines.append(f"{digest}  {asset_name}")

    git_rev = "unknown"
    try:
        git_rev = (
            subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "--short=12", "HEAD"], text=True)
            .strip()
        )
    except Exception:
        pass

    manifest = {
        "schema": 1,
        "project": "Snapdragon-Hackintosh",
        "board": "LENOVO-83ED",
        "version": version_tag,
        "commit": git_rev,
        "profile": profile,
        "includes_private_sidecars": include_local_sidecars,
        "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "files": files_meta,
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    UPDATE_MOD.atomic_write_verified(out_dir / "update-manifest.json", manifest_bytes)
    sha_lines.append(f"{UPDATE_MOD.sha256_bytes(manifest_bytes)}  update-manifest.json")

    if seed32 is not None:
        sig_doc = ISC_MOD.sign_manifest_bytes(manifest_bytes, seed32)
        sig_bytes = (json.dumps(sig_doc, indent=2, sort_keys=True) + "\n").encode("utf-8")
        UPDATE_MOD.atomic_write_verified(out_dir / "update-manifest.sig", sig_bytes)
        sha_lines.append(f"{UPDATE_MOD.sha256_bytes(sig_bytes)}  update-manifest.sig")

    UPDATE_MOD.atomic_write_verified(
        out_dir / "SHA256SUMS", ("\n".join(sha_lines) + "\n").encode("utf-8")
    )
    print(f"Packed {len(files_meta)} OTA assets into {out_dir} (version={version_tag}, commit={git_rev})")
    if seed32 is not None:
        print(f"Signed update-manifest.sig with Ed25519 pubkey {ISC_MOD.ed25519_public_from_seed(seed32).hex()[:16]}...")
    if not include_local_sidecars:
        print("Privacy check: private .adt and Apple .trustcache omitted (safe for GitHub Release).")
    return out_dir / "update-manifest.json"


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    p_kg = sub.add_parser("keygen", help="Generate an Ed25519 owner signing keypair (.key + .pub)")
    p_kg.add_argument(
        "--out-prefix",
        type=Path,
        default=ROOT / "build" / "owner_ed25519",
        help="Output path prefix (<prefix>.key and <prefix>.pub)",
    )
    p_kg.add_argument("--force", action="store_true", help="Overwrite existing key files")

    def add_common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--efi-dir", type=Path, default=ROOT / "build" / "efi")
        sp.add_argument("--kc-dir", type=Path, default=None)
        sp.add_argument("--kc-profile", default="legacy", choices=("legacy", "26C60", "26C60-control"))
        sp.add_argument("--config", type=Path, default=ROOT / "config" / "unixnu.toml")
        sp.add_argument("--out-dir", type=Path, default=ROOT / "build" / "ota-release")
        sp.add_argument("--version", default=time.strftime("v%Y.%m.%d-%H%M", time.gmtime()))
        env_key = os.environ.get("X1E_OTA_SIGN_KEY")
        sp.add_argument(
            "--sign-key",
            type=Path,
            default=Path(env_key) if env_key else None,
            help="Optional Ed25519 private key (.key) to emit update-manifest.sig",
        )

    p_pack = sub.add_parser("pack", help="Validate and package OTA release directory")
    add_common(p_pack)
    p_pack.add_argument("--include-local-sidecars", action="store_true")

    p_serve = sub.add_parser("serve", help="Pack and serve OTA directory over HTTP on LAN")
    add_common(p_serve)
    p_serve.add_argument("--port", type=int, default=8765)
    p_serve.add_argument("--include-local-sidecars", action="store_true")
    p_serve.add_argument("--no-pack", action="store_true", help="Serve existing --out-dir without repacking")

    p_gh = sub.add_parser("github", help="Pack (privacy-safe) and publish to GitHub Releases via gh")
    add_common(p_gh)
    p_gh.add_argument("--repo", required=True, help="Target GitHub owner/repo (e.g. owner/Snapdragon-Hackintosh)")
    p_gh.add_argument("--tag", required=True, help="Release tag name (e.g. v2026.12.23)")
    p_gh.add_argument("--notes", default="X1E OTA boot/kernel incremental update bundle")

    args = p.parse_args(argv)
    try:
        if args.cmd == "keygen":
            key_p, pub_p = generate_owner_keypair(args.out_prefix, force=args.force)
            print(f"Generated Ed25519 private key : {key_p} (keep secret)")
            print(f"Generated Ed25519 public key  : {pub_p}")
            return 0

        kc_dir = args.kc_dir or UPDATE_MOD.resolve_kc_dir(args.efi_dir, args.kc_profile)
        if args.cmd == "pack":
            pack_ota_bundle(
                args.out_dir,
                efi_dir=args.efi_dir,
                kc_dir=kc_dir,
                config_path=args.config,
                profile=args.kc_profile,
                version_tag=args.version,
                include_local_sidecars=args.include_local_sidecars,
                sign_key_path=args.sign_key,
            )
            return 0

        if args.cmd == "serve":
            if not args.no_pack:
                pack_ota_bundle(
                    args.out_dir,
                    efi_dir=args.efi_dir,
                    kc_dir=kc_dir,
                    config_path=args.config,
                    profile=args.kc_profile,
                    version_tag=args.version,
                    include_local_sidecars=args.include_local_sidecars,
                    sign_key_path=args.sign_key,
                )
            ip = detect_lan_ip()
            print("\nLAN OTA Server ready! Set LAN URL to:")
            print(f"  http://{ip}:{args.port}\n")
            handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(args.out_dir))
            with http.server.ThreadingHTTPServer(("0.0.0.0", args.port), handler) as httpd:
                httpd.serve_forever()
            return 0

        if args.cmd == "github":
            pack_ota_bundle(
                args.out_dir,
                efi_dir=args.efi_dir,
                kc_dir=kc_dir,
                config_path=args.config,
                profile=args.kc_profile,
                version_tag=args.tag,
                include_local_sidecars=False,
                sign_key_path=args.sign_key,
            )
            assets = sorted(str(p) for p in args.out_dir.iterdir() if p.is_file())
            subprocess.run(
                [
                    "gh",
                    "release",
                    "create",
                    args.tag,
                    *assets,
                    "--repo",
                    args.repo,
                    "--title",
                    f"X1E OTA {args.tag}",
                    "--notes",
                    args.notes,
                ],
                check=True,
            )
            return 0
    except (UPDATE_MOD.UpdateError, ISC_MOD.IscOtaError) as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
