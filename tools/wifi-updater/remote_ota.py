#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""macOS Online & SSH Closed-Loop OTA Updater for Snapdragon Hackintosh (`remote_ota.py`).

Enables Apple-style zero-external-OS online updates on Lenovo Yoga Slim 7x (`83ED`) — either
run directly inside Yoga's own macOS Terminal OR triggered remotely over SSH from another Mac/PC:

1. `check` : Lightweight online check against GitHub Releases (`--github-repo`) or a LAN server
             (`--lan-url`) — downloads only `update-manifest.json` (~2 KB) and displays remote
             version, commit, asset list, and target `/Volumes/iSCBase` status.
2. `update` (or `stage`):
   - Fetches and SHA-256-verifies an OTA bundle from GitHub Releases (`--github-repo`), a LAN
     server (`--lan-url`), a pre-packed release dir (`--from-ota-dir`), or packs a local build
     (`--from-local-build`).
   - Runs offline `DarwinBoot` binary preflight (`PE32+`, `MH_FILESET`, `NGPUADD2`,
     `unixnu.toml <= 1023 B`) before writing a single byte.
   - Stages 4 KiB self-indexing `X1EOTAC1` payload chunks + a 4 KiB `X1EMBOX1` one-shot boot
     mailbox as normal unprivileged files in `/Volumes/iSCBase/` (locally or over SSH).
   - With `--reboot`, restarts macOS into the unattended closed loop:
     `macOS -> UniXNU.efi (reads iSC mailbox once, records last_mailbox.bin) -> RAM Updater`
     `(reassembles & SHA-256/DarwinBoot-verifies in RAM, atomically updates ESP, preserves`
     `local .adt/.trustcache, rotates Payloads.prev, arms BootNext) -> macOS`!
3. `boot-once` : Arm a one-shot boot entry switch (e.g. `macos-prev` to roll back kernel, or
                 `x1e-updater` to open the Recovery TUI) via `/Volumes/iSCBase`.

Examples:
  # Check online for updates from inside Yoga macOS (or add `--target user@yoga.local` via SSH)
  python3 tools/wifi-updater/remote_ota.py check --github-repo <owner>/Snapdragon-Hackintosh

  # Run online update directly inside Yoga's macOS Terminal (dry-run without --execute)
  python3 tools/wifi-updater/remote_ota.py update --github-repo <owner>/Snapdragon-Hackintosh --execute --reboot

  # Push a freshly compiled build over SSH from another Mac/PC and auto-reboot
  python3 tools/wifi-updater/remote_ota.py update --from-local-build --efi-dir build/efi --kc-dir build/kc \
    --target user@yoga.local --execute --reboot

  # One-shot boot into previous kernel (`macos-prev`) or Recovery TUI (`x1e-updater`)
  python3 tools/wifi-updater/remote_ota.py boot-once macos-prev --execute --reboot
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import json
import shlex
import shutil
import ssl
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]

UPD_SPEC = importlib.util.spec_from_file_location("x1e_update", ROOT / "tools" / "update.py")
assert UPD_SPEC is not None and UPD_SPEC.loader is not None
UPDATE_MOD = importlib.util.module_from_spec(UPD_SPEC)
sys.modules[UPD_SPEC.name] = UPDATE_MOD
UPD_SPEC.loader.exec_module(UPDATE_MOD)

ISC_SPEC = importlib.util.spec_from_file_location("x1e_isc_ota", HERE / "x1e_isc_ota.py")
assert ISC_SPEC is not None and ISC_SPEC.loader is not None
ISC_MOD = importlib.util.module_from_spec(ISC_SPEC)
sys.modules[ISC_SPEC.name] = ISC_MOD
ISC_SPEC.loader.exec_module(ISC_MOD)

PUB_SPEC = importlib.util.spec_from_file_location("x1e_publish", HERE / "publish_release.py")
assert PUB_SPEC is not None and PUB_SPEC.loader is not None
PUB_MOD = importlib.util.module_from_spec(PUB_SPEC)
sys.modules[PUB_SPEC.name] = PUB_MOD
PUB_SPEC.loader.exec_module(PUB_MOD)

DEFAULT_ISC_MOUNT = Path("/Volumes/iSCBase")


def _http_get(url: str, timeout: float = 30.0) -> bytes:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "X1E-macOS-Online-Updater/1.0", "Accept": "application/json, application/octet-stream"},
    )
    if url.startswith("http://"):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    else:
        ctx = ssl.create_default_context()
        opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx))
    with opener.open(req, timeout=timeout) as resp:
        return resp.read()


def _ssh_base_cmd(target: str, ssh_key: Optional[Path], ssh_port: Optional[int]) -> List[str]:
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
    if ssh_key is not None:
        cmd.extend(["-i", str(ssh_key)])
    if ssh_port is not None:
        cmd.extend(["-p", str(ssh_port)])
    cmd.append(target)
    return cmd


def _run_remote_python(
    target: str,
    ssh_key: Optional[Path],
    ssh_port: Optional[int],
    script_code: str,
    stdin_bytes: bytes = b"",
) -> bytes:
    framed_script = (
        "import sys\n"
        f"_code_len = {len(script_code.encode('utf-8'))}\n"
        "_code = sys.stdin.buffer.read(_code_len).decode('utf-8')\n"
        "exec(compile(_code, '<remote_ota>', 'exec'), {'__name__': '__main__'})\n"
    )
    cmd = [*_ssh_base_cmd(target, ssh_key, ssh_port), f"python3 -c {shlex.quote(framed_script)}"]
    proc = subprocess.run(
        cmd,
        input=script_code.encode("utf-8") + stdin_bytes,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err_msg = proc.stderr.decode("utf-8", errors="replace").strip() or f"exit code {proc.returncode}"
        raise RuntimeError(f"remote SSH execution failed on {target}: {err_msg}")
    return proc.stdout


def query_target_status(
    *,
    target: Optional[str],
    ssh_key: Optional[Path],
    ssh_port: Optional[int],
    isc_mount: Path,
) -> dict:
    probe_py = f"""
import hashlib, json, os, platform
from pathlib import Path

isc = Path({str(isc_mount)!r})
info = {{
    "hostname": platform.node(),
    "system": platform.system(),
    "machine": platform.machine(),
    "kernel_version": platform.version(),
    "isc_mount": str(isc),
    "isc_mounted": isc.is_dir(),
    "isc_free_mib": None,
    "staged_meta": None,
    "metal_bundle_sha256": None,
}}
if isc.is_dir():
    st = os.statvfs(isc)
    info["isc_free_mib"] = round((st.f_bavail * st.f_frsize) / (1024 * 1024), 2)
    mp = isc / {ISC_MOD.STAGE_META_FILENAME!r}
    if mp.is_file():
        try:
            info["staged_meta"] = json.loads(mp.read_text(encoding="utf-8"))
        except Exception:
            info["staged_meta"] = {{"raw": "unreadable"}}
for gp in (
    Path("/Library/GPUBundles/NativeAdrenoMetalV2.bundle/Contents/MacOS/NativeAdrenoMetalV2"),
    Path("/Library/Application Support/SnapdragonHackintosh/NativeAdrenoMetalV2.bundle/Contents/MacOS/NativeAdrenoMetalV2"),
):
    if gp.is_file():
        info["metal_bundle_sha256"] = hashlib.sha256(gp.read_bytes()).hexdigest()
        break
print(json.dumps(info))
"""
    if target:
        out = _run_remote_python(target, ssh_key, ssh_port, probe_py)
    else:
        out = subprocess.check_output([sys.executable, "-c", probe_py])
    return json.loads(out.decode("utf-8"))


def fetch_online_manifest_only(
    *,
    github_repo: Optional[str],
    github_tag: Optional[str],
    lan_url: Optional[str],
) -> Tuple[dict, Dict[str, str], str, str]:
    """Fetch only `update-manifest.json` (~2 KB) for lightweight online `check`."""
    if lan_url:
        base = lan_url.rstrip("/")
        manifest = json.loads(_http_get(f"{base}/update-manifest.json").decode("utf-8"))
        urls = {name: f"{base}/{name}" for name in manifest.get("files", {})}
        return manifest, urls, f"LAN ({base})", ""
    if github_repo:
        api_url = (
            f"https://api.github.com/repos/{github_repo}/releases/tags/{github_tag}"
            if github_tag
            else f"https://api.github.com/repos/{github_repo}/releases/latest"
        )
        rel = json.loads(_http_get(api_url).decode("utf-8"))
        assets = {a["name"]: a["browser_download_url"] for a in rel.get("assets", []) if "name" in a}
        if "update-manifest.json" not in assets:
            raise RuntimeError(f"GitHub Release {rel.get('tag_name', '?')} in {github_repo} has no update-manifest.json")
        manifest = json.loads(_http_get(assets["update-manifest.json"]).decode("utf-8"))
        urls = {}
        for name in manifest.get("files", {}):
            if name not in assets:
                raise RuntimeError(f"Release {rel.get('tag_name')} missing asset {name!r}")
            urls[name] = assets[name]
        notes = str(rel.get("body") or "").strip()
        return manifest, urls, f"GitHub ({github_repo} @ {rel.get('tag_name', '?')})", notes
    raise RuntimeError("specify --github-repo or --lan-url")


def fetch_ota_bundle_to_dir(
    dest_dir: Path,
    *,
    from_local_build: bool,
    from_ota_dir: Optional[Path],
    github_repo: Optional[str],
    github_tag: Optional[str],
    lan_url: Optional[str],
    efi_dir: Path,
    kc_dir: Optional[Path],
    kc_profile: str,
    config_path: Path,
    version_tag: Optional[str],
) -> Tuple[dict, str]:
    """Assemble and verify an OTA release directory into `dest_dir`; returns `(manifest, source_label)`."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    if from_local_build:
        resolved_kc = kc_dir or UPDATE_MOD.resolve_kc_dir(efi_dir, kc_profile)
        PUB_MOD.pack_ota_bundle(
            dest_dir,
            efi_dir=efi_dir,
            kc_dir=resolved_kc,
            config_path=config_path,
            profile=kc_profile,
            version_tag=version_tag or PUB_MOD.time.strftime("v%Y.%m.%d-%H%M", PUB_MOD.time.gmtime()),
            include_local_sidecars=False,
        )
        src_label = f"local-build ({efi_dir})"
    elif from_ota_dir is not None:
        if not (from_ota_dir / "update-manifest.json").is_file():
            raise RuntimeError(f"missing update-manifest.json in {from_ota_dir}")
        for item in from_ota_dir.iterdir():
            if item.is_file():
                shutil.copy2(item, dest_dir / item.name)
        src_label = f"ota-dir ({from_ota_dir})"
    elif lan_url or github_repo:
        manifest, urls, src_label, _ = fetch_online_manifest_only(
            github_repo=github_repo,
            github_tag=github_tag,
            lan_url=lan_url,
        )
        (dest_dir / "update-manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        for asset_name, url in urls.items():
            (dest_dir / asset_name).write_bytes(_http_get(url))
    else:
        raise RuntimeError("specify one of --github-repo, --lan-url, --from-local-build, or --from-ota-dir")

    # Run full SHA-256 & DarwinBoot structural preflight before staging!
    tar_bytes = ISC_MOD.pack_ota_release_dir_to_tar(dest_dir)
    with tempfile.TemporaryDirectory(prefix="x1e-ota-preflight-") as check_td:
        chk = Path(check_td)
        manifest = ISC_MOD.extract_and_verify_ota_tar(tar_bytes, chk)
        UPDATE_MOD.verify_pe_arm64((chk / "UniXNU.efi").read_bytes(), "UniXNU.efi")
        UPDATE_MOD.verify_pe_arm64((chk / "DarwinBoot.efi").read_bytes(), "DarwinBoot.efi")
        UPDATE_MOD.verify_kc_fileset((chk / "kc-x1e.macho").read_bytes(), "kc-x1e.macho")
        _, _, errs = UPDATE_MOD.BOOTARGS_MOD.check_file(chk / "unixnu.toml")
        if errs:
            raise RuntimeError("unixnu.toml preflight failed: " + "; ".join(errs))

    return manifest, src_label


def _stage_tar_on_target(
    *,
    target: Optional[str],
    ssh_key: Optional[Path],
    ssh_port: Optional[int],
    isc_mount: Path,
    ota_tar_bytes: bytes,
    target_entry_id: str,
    meta_extra: dict,
) -> dict:
    if not target:
        mbox = ISC_MOD.stage_ota_tar_to_isc_dir(
            isc_mount,
            ota_tar_bytes,
            target_entry_id=target_entry_id,
            meta_extra=meta_extra,
        )
        got_mbox = ISC_MOD.scan_isc_best_mailbox(isc_mount / ISC_MOD.MAILBOX_FILENAME)
        got_tar = ISC_MOD.reassemble_ota_tar_from_isc(isc_mount / ISC_MOD.PAYLOAD_CHUNKS_FILENAME, mbox)
        if got_mbox is None or got_mbox.seq != mbox.seq or hashlib.sha256(got_tar).digest() != mbox.payload_sha256:
            raise RuntimeError("local iSC staging read-back verification failed")
        return json.loads((isc_mount / ISC_MOD.STAGE_META_FILENAME).read_text(encoding="utf-8"))

    isc_mod_b64 = base64.b64encode((HERE / "x1e_isc_ota.py").read_bytes()).decode("ascii")
    meta_json = json.dumps(meta_extra)
    remote_py = f"""
import base64, hashlib, json, sys, types
from pathlib import Path

mod_src = base64.b64decode({isc_mod_b64!r}).decode("utf-8")
isc_mod = types.ModuleType("x1e_isc_ota")
exec(compile(mod_src, "x1e_isc_ota.py", "exec"), isc_mod.__dict__)

tar_bytes = sys.stdin.buffer.read()
isc_dir = Path({str(isc_mount)!r})
mbox = isc_mod.stage_ota_tar_to_isc_dir(
    isc_dir,
    tar_bytes,
    target_entry_id={target_entry_id!r},
    meta_extra=json.loads({meta_json!r}),
)
got_mbox = isc_mod.scan_isc_best_mailbox(isc_dir / isc_mod.MAILBOX_FILENAME)
got_tar = isc_mod.reassemble_ota_tar_from_isc(isc_dir / isc_mod.PAYLOAD_CHUNKS_FILENAME, mbox)
if got_mbox is None or got_mbox.seq != mbox.seq or hashlib.sha256(got_tar).digest() != mbox.payload_sha256:
    raise RuntimeError("remote iSC staging read-back verification failed")
print((isc_dir / isc_mod.STAGE_META_FILENAME).read_text(encoding="utf-8"))
"""
    out = _run_remote_python(target, ssh_key, ssh_port, remote_py, stdin_bytes=ota_tar_bytes)
    return json.loads(out.decode("utf-8"))


def _stage_boot_once_on_target(
    *,
    target: Optional[str],
    ssh_key: Optional[Path],
    ssh_port: Optional[int],
    isc_mount: Path,
    entry_id: str,
) -> dict:
    if not target:
        ISC_MOD.stage_boot_once_to_isc_dir(isc_mount, entry_id)
        return json.loads((isc_mount / ISC_MOD.STAGE_META_FILENAME).read_text(encoding="utf-8"))

    isc_mod_b64 = base64.b64encode((HERE / "x1e_isc_ota.py").read_bytes()).decode("ascii")
    remote_py = f"""
import base64, types
from pathlib import Path

mod_src = base64.b64decode({isc_mod_b64!r}).decode("utf-8")
isc_mod = types.ModuleType("x1e_isc_ota")
exec(compile(mod_src, "x1e_isc_ota.py", "exec"), isc_mod.__dict__)

isc_dir = Path({str(isc_mount)!r})
isc_mod.stage_boot_once_to_isc_dir(isc_dir, {entry_id!r})
print((isc_dir / isc_mod.STAGE_META_FILENAME).read_text(encoding="utf-8"))
"""
    out = _run_remote_python(target, ssh_key, ssh_port, remote_py)
    return json.loads(out.decode("utf-8"))


def _cleanup_on_target(
    *,
    target: Optional[str],
    ssh_key: Optional[Path],
    ssh_port: Optional[int],
    isc_mount: Path,
) -> List[str]:
    if not target:
        return ISC_MOD.cleanup_isc_dir(isc_mount)
    isc_mod_b64 = base64.b64encode((HERE / "x1e_isc_ota.py").read_bytes()).decode("ascii")
    remote_py = f"""
import base64, json, types
from pathlib import Path

mod_src = base64.b64decode({isc_mod_b64!r}).decode("utf-8")
isc_mod = types.ModuleType("x1e_isc_ota")
exec(compile(mod_src, "x1e_isc_ota.py", "exec"), isc_mod.__dict__)

print(json.dumps(isc_mod.cleanup_isc_dir(Path({str(isc_mount)!r}))))
"""
    out = _run_remote_python(target, ssh_key, ssh_port, remote_py)
    return json.loads(out.decode("utf-8"))


def _trigger_reboot(
    *,
    target: Optional[str],
    ssh_key: Optional[Path],
    ssh_port: Optional[int],
) -> None:
    reboot_script = (
        "osascript -e 'tell application \"System Events\" to restart' >/dev/null 2>&1 "
        "|| sudo -n shutdown -r now >/dev/null 2>&1"
    )
    if target:
        cmd = [*_ssh_base_cmd(target, ssh_key, ssh_port), reboot_script]
        res = subprocess.run(cmd, check=False)
        if res.returncode not in (0, 255):
            raise RuntimeError(
                f"staged OTA ready on {target}, but non-interactive reboot needed privileges; "
                f"restart macOS from GUI or run `ssh {target} 'sudo shutdown -r now'`"
            )
    else:
        res = subprocess.run(["sh", "-c", reboot_script], check=False)
        if res.returncode != 0:
            raise RuntimeError("staged OTA ready; restart macOS or run `sudo shutdown -r now` to apply")


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add_target_opts(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--target", default=None, help="Optional SSH user@host for remote execution (omit on local Yoga)")
        sp.add_argument("--ssh-key", type=Path, default=None, help="Optional SSH private key path")
        sp.add_argument("--ssh-port", type=int, default=None, help="Optional SSH port")
        sp.add_argument("--isc-mount", type=Path, default=DEFAULT_ISC_MOUNT, help="Mounted iSC volume path (default: /Volumes/iSCBase)")

    p_st = sub.add_parser("status", help="Inspect live macOS & /Volumes/iSCBase staging status (read-only)")
    add_target_opts(p_st)

    p_chk = sub.add_parser("check", help="Check online (GitHub Releases or LAN) for available updates without downloading payloads")
    add_target_opts(p_chk)
    p_chk.add_argument("--github-repo", default="sqlsec/Snapdragon-Hackintosh", help="GitHub owner/repo to query")
    p_chk.add_argument("--tag", default=None, help="Optional specific GitHub Release tag (defaults to latest)")
    p_chk.add_argument("--lan-url", default=None, help="Optional LAN update server URL (overrides --github-repo)")

    def add_update_parser(name: str, help_text: str) -> None:
        sp = sub.add_parser(name, help=help_text)
        add_target_opts(sp)
        sp.add_argument("--from-local-build", action="store_true", help="Pack local --efi-dir / --kc-dir build")
        sp.add_argument("--from-ota-dir", type=Path, default=None, help="Use pre-packed OTA release directory")
        sp.add_argument("--github-repo", default=None, help="Pull latest (or --tag) OTA release from GitHub owner/repo")
        sp.add_argument("--tag", default=None, help="Specific GitHub Release tag (defaults to latest)")
        sp.add_argument("--lan-url", default=None, help="Pull OTA release from LAN HTTP server (e.g. http://host:8765)")
        sp.add_argument("--efi-dir", type=Path, default=ROOT / "build" / "efi")
        sp.add_argument("--kc-dir", type=Path, default=None)
        sp.add_argument("--kc-profile", default="legacy", choices=("legacy", "26C60", "26C60-control"))
        sp.add_argument("--config", type=Path, default=ROOT / "config" / "unixnu.toml")
        sp.add_argument("--version", default=None)
        sp.add_argument("--target-entry", default="x1e-updater", help="Boot entry id for UniXNU mailbox (default: x1e-updater)")
        sp.add_argument("--execute", action="store_true", help="Write verified OTA chunks + mailbox to /Volumes/iSCBase")
        sp.add_argument("--reboot", action="store_true", help="Trigger macOS reboot immediately after --execute")

    add_update_parser("update", "Download/verify online OTA & stage closed-loop update into /Volumes/iSCBase")
    add_update_parser("stage", "Alias for `update`")

    p_boot = sub.add_parser("boot-once", help="Arm one-shot UniXNU boot entry switch via iSC mailbox (e.g. macos-prev or x1e-updater)")
    p_boot.add_argument("entry_id", help="Target unixnu.toml [[entry]] id (e.g. macos-prev, x1e-updater, macos)")
    add_target_opts(p_boot)
    p_boot.add_argument("--execute", action="store_true", help="Write one-shot mailbox to /Volumes/iSCBase")
    p_boot.add_argument("--reboot", action="store_true", help="Reboot immediately after arming")

    p_clean = sub.add_parser("cleanup", help="Remove staged .x1e-ota-* files from /Volumes/iSCBase")
    add_target_opts(p_clean)

    args = ap.parse_args(argv)
    try:
        if args.cmd == "status":
            st = query_target_status(
                target=args.target,
                ssh_key=args.ssh_key,
                ssh_port=args.ssh_port,
                isc_mount=args.isc_mount,
            )
            print(json.dumps(st, indent=2, ensure_ascii=False))
            return 0

        if args.cmd == "check":
            st = query_target_status(
                target=args.target,
                ssh_key=args.ssh_key,
                ssh_port=args.ssh_port,
                isc_mount=args.isc_mount,
            )
            manifest, _urls, src_label, notes = fetch_online_manifest_only(
                github_repo=None if args.lan_url else args.github_repo,
                github_tag=args.tag,
                lan_url=args.lan_url,
            )
            files_map = manifest.get("files", {})
            total_mib = sum(int(m.get("size", 0)) for m in files_map.values()) / (1024 * 1024)
            print(f"=== X1E macOS Online Update Check ({src_label}) ===")
            print(f"  Current host   : {st.get('hostname')} ({st.get('kernel_version')})")
            print(f"  iSC staging    : {st.get('isc_mount')} ({'mounted' if st.get('isc_mounted') else 'NOT mounted'}, free: {st.get('isc_free_mib')} MiB)")
            print(f"  Remote version : {manifest.get('version')} (commit {manifest.get('commit')}, profile {manifest.get('profile')}, published {manifest.get('created_utc')})")
            print(f"  Bundle size    : {total_mib:.2f} MiB across {len(files_map)} component(s)")
            for name, meta in sorted(files_map.items(), key=lambda kv: kv[1].get("esp_rel", kv[0])):
                print(f"    - {meta.get('esp_rel', name):<34} sha256={meta.get('sha256', '')[:12]}  ({int(meta.get('size', 0)) / (1024 * 1024):.2f} MiB)")
            if notes:
                first_lines = [ln for ln in notes.splitlines() if ln.strip()][:5]
                if first_lines:
                    print("  Release notes  : " + " | ".join(first_lines))
            return 0

        if args.cmd == "cleanup":
            removed = _cleanup_on_target(
                target=args.target,
                ssh_key=args.ssh_key,
                ssh_port=args.ssh_port,
                isc_mount=args.isc_mount,
            )
            print(f"Cleaned staged iSC files on {args.target or 'local'}: {removed or '(nothing staged)'}")
            return 0

        if args.cmd == "boot-once":
            where = f"{args.target}:{args.isc_mount}" if args.target else str(args.isc_mount)
            print(f"=== X1E One-Shot Boot Mailbox Plan ({where}) ===")
            print(f"  Target entry id : {args.entry_id}")
            print(f"  Mode            : 1 (BOOT_ENTRY_ONCE)")
            print(f"  Auto-reboot     : {'yes' if args.reboot else 'no'}")
            if not args.execute:
                print("\nDry-run preview complete (no files written). Re-run with --execute to arm.")
                return 0
            meta = _stage_boot_once_on_target(
                target=args.target,
                ssh_key=args.ssh_key,
                ssh_port=args.ssh_port,
                isc_mount=args.isc_mount,
                entry_id=args.entry_id,
            )
            print(f"\nArmed one-shot mailbox seq={meta['seq']} -> entry '{args.entry_id}'!")
            if args.reboot:
                _trigger_reboot(target=args.target, ssh_key=args.ssh_key, ssh_port=args.ssh_port)
                print("Reboot triggered.")
            return 0

        if args.cmd in ("update", "stage"):
            st = query_target_status(
                target=args.target,
                ssh_key=args.ssh_key,
                ssh_port=args.ssh_port,
                isc_mount=args.isc_mount,
            )
            if not st.get("isc_mounted"):
                raise RuntimeError(f"target iSC volume {args.isc_mount} is not mounted on {args.target or 'local host'}")

            with tempfile.TemporaryDirectory(prefix="x1e-remote-ota-") as td:
                bundle_dir = Path(td) / "ota"
                manifest, src_label = fetch_ota_bundle_to_dir(
                    bundle_dir,
                    from_local_build=args.from_local_build,
                    from_ota_dir=args.from_ota_dir,
                    github_repo=args.github_repo,
                    github_tag=args.tag,
                    lan_url=args.lan_url,
                    efi_dir=args.efi_dir,
                    kc_dir=args.kc_dir,
                    kc_profile=args.kc_profile,
                    config_path=args.config,
                    version_tag=args.version,
                )
                ota_tar = ISC_MOD.pack_ota_release_dir_to_tar(bundle_dir)
                tar_sha = hashlib.sha256(ota_tar).hexdigest()
                n_chunks = (len(ota_tar) + ISC_MOD.CHUNK_DATA_CAP - 1) // ISC_MOD.CHUNK_DATA_CAP

                where = f"{args.target}:{args.isc_mount}" if args.target else str(args.isc_mount)
                print(f"=== X1E macOS Closed-Loop Online Update Plan ({where}) ===")
                print(f"  Target host     : {st.get('hostname')} ({st.get('system')} {st.get('machine')}, free iSC: {st.get('isc_free_mib')} MiB)")
                print(f"  OTA source      : {src_label}")
                print(f"  Bundle version  : {manifest.get('version')} (commit {manifest.get('commit')}, profile {manifest.get('profile')})")
                print(f"  Payload archive : {len(ota_tar) / (1024 * 1024):.2f} MiB ({n_chunks} x 4 KiB X1EOTAC1 chunks, sha256={tar_sha[:16]}...)")
                print(f"  Assets          : {', '.join(sorted(manifest.get('files', {}).keys()))}")
                print("  Closed-loop flow: stage on iSC -> UniXNU.efi one-shot boot -> RAM Updater atomic ESP swap -> auto-reboot to macOS")

                if not args.execute:
                    print("\nDry-run preview complete (0 bytes written to target). Re-run with --execute [--reboot] to apply.")
                    return 0

                meta = _stage_tar_on_target(
                    target=args.target,
                    ssh_key=args.ssh_key,
                    ssh_port=args.ssh_port,
                    isc_mount=args.isc_mount,
                    ota_tar_bytes=ota_tar,
                    target_entry_id=args.target_entry,
                    meta_extra={
                        "version": manifest.get("version"),
                        "commit": manifest.get("commit"),
                        "profile": manifest.get("profile"),
                        "source": src_label,
                    },
                )
                print(
                    f"\nStaged & read-back verified OTA on {where} "
                    f"(seq={meta['seq']}, req={meta['request_id'][:12]}, chunks={meta['total_chunks']})!"
                )
                if args.reboot:
                    _trigger_reboot(target=args.target, ssh_key=args.ssh_key, ssh_port=args.ssh_port)
                    print("Reboot triggered — Yoga will auto-apply OTA in RAM Linux and reboot back into macOS.")
                else:
                    print("Next macOS restart will automatically enter the RAM Updater, apply OTA, and return to macOS.")
                return 0
    except (RuntimeError, UPDATE_MOD.UpdateError, ISC_MOD.IscOtaError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
