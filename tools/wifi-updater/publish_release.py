#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Package, serve on LAN, or publish to GitHub Releases an X1E OTA update bundle.

The Yoga on-ESP RAM Wi-Fi Updater & Recovery (`x1e_updater_ui.py`) and in-macOS Online
Updater (`remote_ota.py`) fetch `update-manifest.json` and download/apply only changed
components on `<ESP>/EFI/UniXNU/`.

Privacy & licensing safety by default:
- `kc-x1e.macho.adt` (contains per-machine serial/MLB/ECID/UUIDs) and
  `kc-x1e.macho.trustcache` (Apple IPSW trust cache) are **excluded by default** so
  bundles uploaded to a public GitHub Release never leak machine secrets or Apple files.
  The on-device updater automatically preserves the device's existing `.adt` and
  `.trustcache` on the ESP when those sidecars are absent from `update-manifest.json`.
- For private LAN serving (`serve --include-local-sidecars`), you may optionally include
  your local `.adt` and `.trustcache` when pushing directly from your own Mac/PC over Wi-Fi.

Usage:
  # 1. Pack `build/efi/` into `build/ota-release/` (stable or dev channel)
  python3 tools/wifi-updater/publish_release.py pack [--channel stable|dev] [--kc-profile legacy|26C60]

  # 2. Serve instantly on LAN for Yoga's boot-menu Wi-Fi Updater or remote_ota.py
  python3 tools/wifi-updater/publish_release.py serve [--port 8765] [--include-local-sidecars]

  # 3. Publish Stable Release or Rolling Dev Preview (`main`/`dev` branch) to GitHub Releases
  python3 tools/wifi-updater/publish_release.py github --tag v2026.12.24
  python3 tools/wifi-updater/publish_release.py github --channel dev [--tag dev-latest] [--branch dev]
"""
from __future__ import annotations

import argparse
import functools
import http.server
import importlib.util
import json
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("x1e_update", ROOT / "tools" / "update.py")
assert SPEC is not None and SPEC.loader is not None
UPDATE_MOD = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = UPDATE_MOD
SPEC.loader.exec_module(UPDATE_MOD)

ISC_SPEC = importlib.util.spec_from_file_location("x1e_isc_ota", Path(__file__).resolve().parent / "x1e_isc_ota.py")
assert ISC_SPEC is not None and ISC_SPEC.loader is not None
ISC_MOD = importlib.util.module_from_spec(ISC_SPEC)
sys.modules[ISC_SPEC.name] = ISC_MOD
ISC_SPEC.loader.exec_module(ISC_MOD)

SIGN_SPEC = importlib.util.spec_from_file_location("x1e_ota_sign", Path(__file__).resolve().parent / "x1e_ota_sign.py")
assert SIGN_SPEC is not None and SIGN_SPEC.loader is not None
SIGN_MOD = importlib.util.module_from_spec(SIGN_SPEC)
sys.modules[SIGN_SPEC.name] = SIGN_MOD
SIGN_SPEC.loader.exec_module(SIGN_MOD)

DEFAULT_GITHUB_REPO = "sqlsec/Snapdragon-Hackintosh"
OTA_CHANNELS = ("stable", "dev")

# Strict allowlist for public GitHub Releases (never upload Apple/Qualcomm/Lenovo blobs or machine secrets)
PUBLIC_GITHUB_ALLOWLIST = frozenset(
    {
        "UniXNU.efi",
        "DarwinBoot.efi",
        "unixnu.toml",
        "update-manifest.json",
        "update-manifest.json.sig",
        "SHA256SUMS",
    }
)


def validate_public_github_assets(asset_names: Sequence[str]) -> None:
    """Enforce strict open-source-only allowlist before any public GitHub Release upload."""
    forbidden = sorted(name for name in asset_names if name not in PUBLIC_GITHUB_ALLOWLIST)
    if forbidden:
        raise UPDATE_MOD.UpdateError(
            "Refusing to publish non-allowlisted / proprietary / firmware asset(s) to GitHub Releases: "
            + ", ".join(forbidden)
            + " (only open-source allowlisted files may be published publicly; use local/LAN `serve` for full bundles)."
        )


def detect_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def pack_ota_bundle(
    out_dir: Path,
    *,
    efi_dir: Path,
    kc_dir: Path,
    config_path: Path,
    profile: str,
    version_tag: str,
    include_local_sidecars: bool,
    include_gpuaddon: bool = False,
    public_opensource_only: bool = False,
    updater_dir: Optional[Path] = None,
    requires_trustcache_sha256: Optional[str] = None,
    channel: str = "stable",
    branch: Optional[str] = None,
    sign_key: Optional[Path] = None,
    release_seq: Optional[int] = None,
) -> Path:
    if channel not in OTA_CHANNELS:
        raise UPDATE_MOD.UpdateError(f"unsupported OTA channel {channel!r} (expected one of {OTA_CHANNELS})")
    if public_opensource_only and (include_local_sidecars or include_gpuaddon or updater_dir is not None):
        raise UPDATE_MOD.UpdateError(
            "public_opensource_only=True forbids including .adt, .trustcache, .gpuaddon, or updater firmware images"
        )
    out_dir.mkdir(parents=True, exist_ok=True)
    loader = efi_dir / "UniXNU.efi"
    driver = efi_dir / "DarwinBoot.efi"
    kc = kc_dir / "kc-x1e.macho"
    addon = kc_dir / "kc-x1e.macho.gpuaddon"
    adt = kc_dir / "kc-x1e.macho.adt"
    tc = kc_dir / "kc-x1e.macho.trustcache"

    req_files = (loader, driver, config_path) if public_opensource_only else (loader, driver, kc, config_path)
    for req in req_files:
        if not req.is_file() or req.stat().st_size == 0:
            raise UPDATE_MOD.UpdateError(f"missing or empty artifact: {req}")

    UPDATE_MOD.verify_pe_arm64(loader.read_bytes(), "UniXNU.efi")
    UPDATE_MOD.verify_pe_arm64(driver.read_bytes(), "DarwinBoot.efi")
    if not public_opensource_only:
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

    entries: List[tuple[str, str, Path]] = [
        ("UniXNU.efi", "UniXNU.efi", loader),
        ("DarwinBoot.efi", "Drivers/DarwinBoot.efi", driver),
        ("unixnu.toml", "unixnu.toml", config_path),
    ]
    if not public_opensource_only:
        entries.append(("kc-x1e.macho", "Payloads/kc-x1e.macho", kc))
        if include_gpuaddon and addon.is_file():
            entries.append(("kc-x1e.macho.gpuaddon", "Payloads/kc-x1e.macho.gpuaddon", addon))
        if include_local_sidecars:
            if adt.is_file():
                entries.append(("kc-x1e.macho.adt", "Payloads/kc-x1e.macho.adt", adt))
            if tc.is_file():
                entries.append(("kc-x1e.macho.trustcache", "Payloads/kc-x1e.macho.trustcache", tc))
        if updater_dir is not None:
            for u_asset, u_name in (
                ("updater-vmlinuz", "vmlinuz"),
                ("updater-initramfs.img", "initramfs.img"),
                ("updater-x1e80100-lenovo-yoga-slim7x.dtb", "x1e80100-lenovo-yoga-slim7x.dtb"),
            ):
                up = updater_dir / u_name
                if up.is_file() and up.stat().st_size > 0:
                    entries.append((u_asset, f"Updater/{u_name}", up))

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
    git_branch = (branch or "").strip()
    try:
        git_rev = (
            subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "--short=12", "HEAD"], text=True)
            .strip()
        )
        if not git_branch:
            git_branch = (
                subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "--abbrev-ref", "HEAD"], text=True)
                .strip()
            )
    except Exception:
        pass
    if not git_branch:
        git_branch = "dev" if channel == "dev" else "main"

    kernel_uuid = None if public_opensource_only else ISC_MOD.extract_kc_kernel_uuid(kc.read_bytes())
    eff_release_seq = int(release_seq) if release_seq is not None else int(time.time())
    if eff_release_seq <= 0:
        raise UPDATE_MOD.UpdateError(f"release_seq must be a positive integer (got {eff_release_seq})")
    manifest = {
        "schema": 1,
        "project": "Snapdragon-Hackintosh",
        "board": "LENOVO-83ED",
        "channel": channel,
        "branch": git_branch,
        "version": version_tag,
        "release_seq": eff_release_seq,
        "commit": git_rev,
        "profile": profile,
        "kernel_uuid": kernel_uuid,
        "public_opensource_only": public_opensource_only,
        "includes_private_sidecars": include_local_sidecars,
        "includes_gpuaddon": bool(include_gpuaddon and not public_opensource_only and addon.is_file()),
        "requires_trustcache_sha256": requires_trustcache_sha256.strip().lower() if requires_trustcache_sha256 else None,
        "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "files": files_meta,
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    UPDATE_MOD.atomic_write_verified(out_dir / "update-manifest.json", manifest_bytes)
    sha_lines.append(f"{UPDATE_MOD.sha256_bytes(manifest_bytes)}  update-manifest.json")
    if sign_key is not None:
        sig_bytes = SIGN_MOD.sign_manifest_bytes(manifest_bytes, sign_key)
        UPDATE_MOD.atomic_write_verified(out_dir / SIGN_MOD.SIG_FILENAME, sig_bytes)
        sha_lines.append(f"{UPDATE_MOD.sha256_bytes(sig_bytes)}  {SIGN_MOD.SIG_FILENAME}")
    UPDATE_MOD.atomic_write_verified(
        out_dir / "SHA256SUMS", ("\n".join(sha_lines) + "\n").encode("utf-8")
    )
    if public_opensource_only:
        validate_public_github_assets([p.name for p in out_dir.iterdir() if p.is_file()])
    print(f"Packed {len(files_meta)} OTA assets into {out_dir} (version={version_tag}, release_seq={eff_release_seq}, commit={git_rev})")
    if public_opensource_only:
        print("Public allowlist check: ONLY open-source files packed (no kc-x1e.macho, .gpuaddon, .adt, .trustcache, or updater firmware).")
    elif not include_local_sidecars:
        print("Privacy check: private .adt, Apple .trustcache, and local .gpuaddon omitted by default (local/LAN use only).")
    return out_dir / "update-manifest.json"


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--efi-dir", type=Path, default=ROOT / "build" / "efi")
        sp.add_argument("--kc-dir", type=Path, default=None)
        sp.add_argument("--kc-profile", default="legacy", choices=("legacy", "26C60", "26C60-control"))
        sp.add_argument("--config", type=Path, default=ROOT / "config" / "unixnu.toml")
        sp.add_argument("--updater-dir", type=Path, default=None, help="Optional EFI/UniXNU/Updater dir to self-update Recovery")
        sp.add_argument(
            "--require-trustcache-sha256",
            default=None,
            help="Optional required SHA-256 of kc-x1e.macho.trustcache on target ESP (for static TrustCache linkage)",
        )
        sp.add_argument("--out-dir", type=Path, default=ROOT / "build" / "ota-release")
        sp.add_argument("--version", default=time.strftime("v%Y.%m.%d-%H%M", time.gmtime()))
        sp.add_argument(
            "--channel",
            default="stable",
            choices=OTA_CHANNELS,
            help="Release channel: 'stable' (official release) or 'dev' (main/dev branch preview, may contain bugs)",
        )
        sp.add_argument("--branch", default=None, help="Source git branch recorded in manifest (e.g. main or dev)")
        sp.add_argument("--sign-key", type=Path, default=None, help="Ed25519 private key JSON to sign update-manifest.json")
        sp.add_argument("--release-seq", type=int, default=None, help="Strictly monotonic anti-rollback release_seq (default: UTC epoch)")

    p_kg = sub.add_parser("keygen", help="Generate an Ed25519 signing keypair for X1E OTA manifest authentication")
    p_kg.add_argument("--priv-out", type=Path, default=ROOT / "config" / "ota-signing-key.json")
    p_kg.add_argument("--pub-out", type=Path, default=ROOT / "config" / "trusted_pubkeys.json")
    p_kg.add_argument("--label", default="x1e-ota-owner")

    p_pack = sub.add_parser("pack", help="Validate and package local/LAN OTA release directory")
    add_common(p_pack)
    p_pack.add_argument("--include-local-sidecars", action="store_true")
    p_pack.add_argument("--include-gpuaddon", action="store_true", help="Explicitly include kc-x1e.macho.gpuaddon (omitted by default to preserve device Wi-Fi config)")

    p_serve = sub.add_parser("serve", help="Pack and serve local/LAN OTA directory over HTTP")
    add_common(p_serve)
    p_serve.add_argument("--port", type=int, default=8765)
    p_serve.add_argument("--include-local-sidecars", action="store_true")
    p_serve.add_argument("--include-gpuaddon", action="store_true", help="Explicitly include kc-x1e.macho.gpuaddon (omitted by default)")
    p_serve.add_argument("--no-pack", action="store_true", help="Serve existing --out-dir without repacking")

    p_gh = sub.add_parser("github", help="Pack (STRICT open-source allowlist only) and publish to GitHub Releases via gh")
    add_common(p_gh)
    p_gh.add_argument(
        "--repo",
        default=DEFAULT_GITHUB_REPO,
        help=f"Target GitHub owner/repo (default: {DEFAULT_GITHUB_REPO})",
    )
    p_gh.add_argument(
        "--tag",
        default=None,
        help="Release tag name (required for --channel stable; defaults to 'dev-latest' for --channel dev)",
    )
    p_gh.add_argument("--notes", default=None)

    args = p.parse_args(argv)
    try:
        if args.cmd == "keygen":
            info = SIGN_MOD.generate_keypair(args.priv_out, args.pub_out, label=args.label)
            print(json.dumps(info, indent=2))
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
                include_gpuaddon=args.include_gpuaddon,
                updater_dir=args.updater_dir,
                requires_trustcache_sha256=args.require_trustcache_sha256,
                channel=args.channel,
                branch=args.branch,
                sign_key=args.sign_key,
                release_seq=args.release_seq,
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
                    include_gpuaddon=args.include_gpuaddon,
                    updater_dir=args.updater_dir,
                    requires_trustcache_sha256=args.require_trustcache_sha256,
                    channel=args.channel,
                    branch=args.branch,
                    sign_key=args.sign_key,
                    release_seq=args.release_seq,
                )
            ip = detect_lan_ip()
            print("\nLAN OTA Server ready! Set LAN URL to:")
            print(f"  http://{ip}:{args.port}\n")
            handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(args.out_dir))
            with http.server.ThreadingHTTPServer(("0.0.0.0", args.port), handler) as httpd:
                httpd.serve_forever()
            return 0

        if args.cmd == "github":
            tag = (args.tag or ("dev-latest" if args.channel == "dev" else "")).strip()
            if not tag:
                raise UPDATE_MOD.UpdateError("--tag is required when publishing --channel stable")
            version_label = args.version if (args.channel == "dev" and tag == "dev-latest") else tag
            manifest_p = pack_ota_bundle(
                args.out_dir,
                efi_dir=args.efi_dir,
                kc_dir=kc_dir,
                config_path=args.config,
                profile=args.kc_profile,
                version_tag=version_label,
                include_local_sidecars=False,
                include_gpuaddon=False,
                public_opensource_only=True,
                updater_dir=None,
                requires_trustcache_sha256=args.require_trustcache_sha256,
                channel=args.channel,
                branch=args.branch,
                sign_key=args.sign_key,
                release_seq=args.release_seq,
            )
            manifest_doc = json.loads(manifest_p.read_text(encoding="utf-8"))
            assets = sorted(str(p) for p in args.out_dir.iterdir() if p.is_file())
            validate_public_github_assets([Path(a).name for a in assets])
            is_dev = args.channel == "dev"
            title = (
                f"X1E OTA Dev Preview ({manifest_doc.get('branch')} @ {manifest_doc.get('commit')})"
                if is_dev
                else f"X1E OTA {tag}"
            )
            notes = args.notes or (
                f"Experimental X1E OTA dev preview from `{manifest_doc.get('branch')}` "
                f"(`{manifest_doc.get('commit')}`). Early preview build; may contain bugs."
                if is_dev
                else "X1E OTA boot/kernel incremental update bundle"
            )
            exists = (
                subprocess.run(
                    ["gh", "release", "view", tag, "--repo", args.repo],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                ).returncode
                == 0
            )
            if exists and is_dev:
                subprocess.run(["gh", "release", "upload", tag, *assets, "--clobber", "--repo", args.repo], check=True)
                subprocess.run(
                    [
                        "gh",
                        "release",
                        "edit",
                        tag,
                        "--repo",
                        args.repo,
                        "--prerelease",
                        "--title",
                        title,
                        "--notes",
                        notes,
                    ],
                    check=True,
                )
            else:
                create_cmd = [
                    "gh",
                    "release",
                    "create",
                    tag,
                    *assets,
                    "--repo",
                    args.repo,
                    "--title",
                    title,
                    "--notes",
                    notes,
                ]
                if is_dev:
                    create_cmd.append("--prerelease")
                subprocess.run(create_cmd, check=True)
            return 0
    except UPDATE_MOD.UpdateError as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
