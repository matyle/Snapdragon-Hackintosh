#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Standalone macOS Online ESP/Kernel OTA Updater & Recovery Controller (`remote_ota.py` / `x1e-ota`).

Designed for **single-machine, zero-external-OS, zero-other-computer** daily ESP boot/kernel
updates on Lenovo Yoga Slim 7x (`83ED`) after the one-time ESP Recovery setup (while also
supporting optional `--target user@host` remote operation over SSH):

1. `check`    : Queries GitHub Releases over HTTPS (verified against `ALLOWED_GITHUB_HOSTS`) or
                an opt-in server URL, compares remote `kernel_uuid` (`LC_UUID` of `com.apple.kernel`)
                against the currently booted macOS kernel (`sysctl -n kern.uuid`), and automatically
                reclaims already-applied chunks on `/System/Volumes/iSCPreboot` (or `/Volumes/iSCBase`)
                while writing a monotonic `Mode = 0` (`DISARMED`) tombstone block.
2. `update`   : Downloads the online release, runs full offline `SHA-256` + `DarwinBoot` preflight
                (`PE32+`, `MH_FILESET`, `NGPUADD2`, `boot-args <= 1023 B`, and `requires_trustcache_sha256`
                linkage), writes 4 KiB per-chunk-CRC32 `X1EOTAC2` blocks + a 4 KiB `X1EMBOX1`
                one-shot mailbox to `iSC`, and (with `--reboot`) reboots hands-free through the
                on-ESP RAM Updater and straight back into macOS!
3. `recovery` : Arms a one-shot boot into the on-ESP Wi-Fi Recovery TUI (`x1e-updater`).
4. `rollback` : Arms a one-shot boot into the previous fallback kernel (`macos-prev`).
5. `config`   : Saves default `--github-repo` in `~/.config/x1e-ota/config.json`.

Scope note: `remote_ota.py` updates ESP boot/kernel components (`UniXNU.efi`, `DarwinBoot.efi`,
`Payloads/kc-x1e.macho*`, `unixnu.toml`, optional `Updater/*`). macOS userland drivers and
daemons (`NativeAdrenoMetalV2.bundle`, `X1EAudio.driver`, etc.) are updated directly inside
macOS via `python3 tools/update.py macos`.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import json
import os
import shlex
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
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

DEFAULT_GITHUB_REPO = "sqlsec/Snapdragon-Hackintosh"
OTA_CHANNELS = ("stable", "dev")
ALLOWED_GITHUB_HOSTS = frozenset(
    {
        "github.com",
        "api.github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "codeload.github.com",
    }
)
USER_CFG_PATH = Path.home() / ".config" / "x1e-ota" / "config.json"
INSTALLED_SOURCE_PATH = Path.home() / ".config" / "x1e-ota" / "installed_source.json"


def load_installed_source() -> dict:
    if not INSTALLED_SOURCE_PATH.is_file():
        return {}
    try:
        data = json.loads(INSTALLED_SOURCE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_installed_source(data: dict) -> None:
    INSTALLED_SOURCE_PATH.parent.mkdir(parents=True, exist_ok=True)
    INSTALLED_SOURCE_PATH.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _classify_changed_paths(paths: Sequence[str]) -> Dict[str, List[str]]:
    buckets: Dict[str, List[str]] = {"metal": [], "userland": [], "kernel_efi": [], "other": []}
    for p in paths:
        if p.startswith("tools/stage4-native-metal/"):
            buckets["metal"].append(p)
        elif p.startswith(("tools/stage1-kc/", "tools/stage1-kernel/", "patches/xnu", "patches/efi/", "efi/")):
            buckets["kernel_efi"].append(p)
        elif p.startswith(("tools/macos/", "tools/stage4-", "tools/stage5-", "tools/cdsp-npu/")):
            buckets["userland"].append(p)
        else:
            buckets["other"].append(p)
    return buckets


def fetch_github_source_updates(
    github_repo: str,
    branch: str = "main",
    installed_commit: Optional[str] = None,
) -> dict:
    """Query GitHub commits API directly (no Releases required) to detect new upstream source commits."""
    repo = github_repo.strip()
    if not repo or "/" not in repo or any(c in repo for c in ("?", "#", "\\", "..")):
        raise RuntimeError(f"Invalid GitHub repository: {github_repo!r}")
    br = branch.strip() or "main"
    commits_url = f"https://api.github.com/repos/{repo}/commits?sha={urllib.parse.quote(br)}&per_page=10"
    raw_list = json.loads(_http_get(commits_url, require_github=True, allow_insecure_http=False).decode("utf-8"))
    if not isinstance(raw_list, list) or not raw_list:
        raise RuntimeError(f"No commits returned for {repo}@{br}")
    head = raw_list[0]
    remote_sha = str(head.get("sha") or "")
    remote_short = remote_sha[:12]
    commit_obj = head.get("commit") or {}
    remote_date = str((commit_obj.get("committer") or {}).get("date") or "")
    remote_subject = str(commit_obj.get("message") or "").splitlines()[0]

    inst = (installed_commit or "").strip()
    up_to_date = bool(inst and remote_sha.startswith(inst))
    new_commits: List[dict] = []
    changed_files: List[str] = []

    if inst and not up_to_date:
        cmp_url = f"https://api.github.com/repos/{repo}/compare/{urllib.parse.quote(inst)}...{urllib.parse.quote(remote_sha)}"
        try:
            cmp_data = json.loads(_http_get(cmp_url, require_github=True, allow_insecure_http=False).decode("utf-8"))
            for c in reversed(cmp_data.get("commits") or []):
                msg = str((c.get("commit") or {}).get("message") or "").splitlines()[0]
                new_commits.append({"sha": str(c.get("sha") or "")[:12], "subject": msg})
            changed_files = [str(f.get("filename") or "") for f in (cmp_data.get("files") or []) if f.get("filename")]
        except Exception:
            pass

    if not new_commits and not up_to_date:
        for c in raw_list[:6]:
            sha12 = str(c.get("sha") or "")[:12]
            if inst and sha12.startswith(inst[:7]):
                break
            msg = str((c.get("commit") or {}).get("message") or "").splitlines()[0]
            new_commits.append({"sha": sha12, "subject": msg})

    scopes = _classify_changed_paths(changed_files)
    return {
        "repo": repo,
        "branch": br,
        "remote_sha": remote_sha,
        "remote_short": remote_short,
        "remote_date": remote_date,
        "remote_subject": remote_subject,
        "installed_commit": inst or None,
        "up_to_date": up_to_date,
        "new_commits": new_commits,
        "scopes": {k: len(v) for k, v in scopes.items() if v},
    }


def load_user_config() -> dict:
    defaults = {
        "github_repo": DEFAULT_GITHUB_REPO,
        "channel": "stable",
        "lan_url": "",
        "allow_insecure_http": False,
    }
    if not USER_CFG_PATH.is_file():
        return defaults
    try:
        data = json.loads(USER_CFG_PATH.read_text(encoding="utf-8"))
        merged = {**defaults, **data} if isinstance(data, dict) else dict(defaults)
        if merged.get("channel") not in OTA_CHANNELS:
            merged["channel"] = "stable"
        return merged
    except Exception:
        return defaults


def save_user_config(cfg: dict) -> None:
    USER_CFG_PATH.parent.mkdir(parents=True, exist_ok=True)
    USER_CFG_PATH.write_text(json.dumps(cfg, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def validate_ota_url(url: str, *, require_github: bool, allow_insecure_http: bool) -> str:
    parsed = urllib.parse.urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("https", "http") or not host:
        raise RuntimeError(f"Invalid or unsupported OTA URL: {url!r}")
    if require_github:
        if scheme != "https":
            raise RuntimeError(f"GitHub OTA URLs must use HTTPS: {url!r}")
        if host not in ALLOWED_GITHUB_HOSTS:
            raise RuntimeError(f"Untrusted GitHub download host {host!r} in URL: {url!r}")
        return url
    if scheme == "http" and not allow_insecure_http:
        raise RuntimeError(
            f"Refusing plaintext HTTP URL {url!r} without --allow-insecure-http "
            "(use HTTPS or pass --allow-insecure-http explicitly on a trusted LAN)."
        )
    return url


class _ValidatedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, *, require_github: bool, allow_insecure_http: bool):
        super().__init__()
        self._require_github = require_github
        self._allow_insecure_http = allow_insecure_http

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_ota_url(
            newurl,
            require_github=self._require_github,
            allow_insecure_http=self._allow_insecure_http,
        )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _http_download_to_file(
    url: str,
    dest_path: Path,
    *,
    timeout: float = 60.0,
    require_github: bool = False,
    allow_insecure_http: bool = False,
    expected_size: int = 0,
    progress_cb=None,
) -> int:
    """Stream-download `url` to `dest_path` in 256 KiB chunks with optional progress callback."""
    validate_ota_url(url, require_github=require_github, allow_insecure_http=allow_insecure_http)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "X1E-macOS-Online-Updater/1.0", "Accept": "application/json, application/octet-stream"},
    )
    redir = _ValidatedRedirectHandler(
        require_github=require_github,
        allow_insecure_http=allow_insecure_http,
    )
    if url.startswith("http://"):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), redir)
    else:
        ctx = ssl.create_default_context()
        opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), redir)
    written = 0
    last_emit = 0.0
    with opener.open(req, timeout=timeout) as resp:
        header_len = resp.headers.get("Content-Length")
        total = int(header_len) if (header_len and header_len.isdigit()) else int(expected_size or 0)
        with dest_path.open("wb") as fh:
            while True:
                chunk = resp.read(262144)
                if not chunk:
                    break
                fh.write(chunk)
                written += len(chunk)
                if progress_cb is not None:
                    now = time.monotonic()
                    if now - last_emit >= 0.30:
                        progress_cb(written, total)
                        last_emit = now
        if progress_cb is not None:
            progress_cb(written, total or written)
    return written


def _http_get(
    url: str,
    *,
    timeout: float = 30.0,
    require_github: bool = False,
    allow_insecure_http: bool = False,
) -> bytes:
    validate_ota_url(url, require_github=require_github, allow_insecure_http=allow_insecure_http)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "X1E-macOS-Online-Updater/1.0", "Accept": "application/json, application/octet-stream"},
    )
    redir = _ValidatedRedirectHandler(
        require_github=require_github,
        allow_insecure_http=allow_insecure_http,
    )
    if url.startswith("http://"):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), redir)
    else:
        ctx = ssl.create_default_context()
        opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), redir)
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
    isc_mount: Optional[Path],
    auto_clean_applied: bool = True,
) -> dict:
    isc_mod_b64 = base64.b64encode((HERE / "x1e_isc_ota.py").read_bytes()).decode("ascii")
    pref_str = str(isc_mount) if isc_mount is not None else ""
    probe_py = f"""
import base64, hashlib, json, os, platform, re, subprocess, sys, types
from pathlib import Path

mod_src = base64.b64decode({isc_mod_b64!r}).decode("utf-8")
isc_mod = types.ModuleType("x1e_isc_ota")
sys.modules["x1e_isc_ota"] = isc_mod
exec(compile(mod_src, "x1e_isc_ota.py", "exec"), isc_mod.__dict__)

pref_val = {pref_str!r}
pref = Path(pref_val) if pref_val else None
isc = isc_mod.discover_macos_isc_mount(pref)
kern_uuid = None
boottime_sec = None
if platform.system() == "Darwin":
    try:
        kern_uuid = subprocess.check_output(["/usr/sbin/sysctl", "-n", "kern.uuid"], text=True).strip().upper()
    except Exception:
        pass
    try:
        bt_out = subprocess.check_output(["/usr/sbin/sysctl", "-n", "kern.boottime"], text=True)
        m_bt = re.search(r"sec\\s*=\\s*(\\d+)", bt_out)
        if m_bt:
            boottime_sec = int(m_bt.group(1))
    except Exception:
        pass

info = {{
    "hostname": platform.node(),
    "system": platform.system(),
    "machine": platform.machine(),
    "kernel_version": platform.version(),
    "running_kernel_uuid": kern_uuid,
    "isc_mount": str(isc),
    "isc_mounted": isc.is_dir(),
    "isc_free_mib": None,
    "staged_meta": None,
    "auto_cleaned_applied_chunks": False,
    "metal_bundle_sha256": None,
}}
if isc.is_dir():
    wdir = isc_mod.resolve_isc_writable_dir(isc)
    mp = wdir / isc_mod.STAGE_META_FILENAME
    cp = wdir / isc_mod.PAYLOAD_CHUNKS_FILENAME
    if mp.is_file():
        try:
            meta = json.loads(mp.read_text(encoding="utf-8"))
            rebooted_since_stage = (
                not meta.get("staged_epoch")
                or (boottime_sec is not None and boottime_sec > int(meta["staged_epoch"]))
            )
            if (
                {auto_clean_applied!r}
                and kern_uuid
                and meta.get("kernel_uuid") == kern_uuid
                and rebooted_since_stage
                and not meta.get("applied_and_cleaned")
            ):
                if os.access(wdir, os.W_OK | os.X_OK):
                    req_hex = str(meta.get("request_id") or "")
                    req_bytes = bytes.fromhex(req_hex) if len(req_hex) == 32 else None
                    isc_mod.cleanup_isc_dir(isc, write_tombstone=False)
                    isc_mod.stage_confirm_healthy_to_isc_dir(isc, request_id=req_bytes)
                    meta["applied_and_cleaned"] = True
                    meta["health_confirmed_utc"] = __import__("time").strftime("%Y-%m-%dT%H:%M:%SZ", __import__("time").gmtime())
                    isc_mod._fsync_write_atomic(
                        mp, (json.dumps(meta, indent=2, sort_keys=True) + "\\n").encode("utf-8")
                    )
                    info["auto_cleaned_applied_chunks"] = True
            info["staged_meta"] = meta
        except Exception:
            info["staged_meta"] = {{"raw": "unreadable"}}
    st = os.statvfs(isc)
    info["isc_free_mib"] = round((st.f_bavail * st.f_frsize) / (1024 * 1024), 2)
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


def select_github_release_for_channel(releases: Sequence[dict], channel: str) -> Optional[dict]:
    """Select the newest OTA-capable GitHub Release matching `channel` ('stable' or 'dev').

    - `stable`: newest non-draft, non-prerelease formal release containing `update-manifest.json`.
    - `dev`: newest non-draft release containing `update-manifest.json` across both pre-releases
      (`main` / `dev` rolling builds) and formal releases, ranked by asset/release update timestamp
      so rolling tags like `dev-latest` updated via `gh release upload --clobber` rank accurately.
    """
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
        ts_candidates = [
            str(manifest_asset.get("updated_at") or ""),
            str(manifest_asset.get("created_at") or ""),
            str(rel.get("published_at") or ""),
            str(rel.get("created_at") or ""),
        ]
        best_ts = max(ts_candidates)
        dev_bonus = 1 if (is_pre or tag_lower.startswith(("dev", "main", "nightly"))) else 0
        candidates.append((best_ts, dev_bonus, rel))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2]


def is_target_up_to_date(status_info: dict, manifest: dict, *, requested_channel: str = "stable") -> bool:
    """Compare remote `manifest` against running macOS kernel UUID AND last applied `kc_sha256`.

    Kext-only incremental builds (`KC_ONLY=1` on `main`/`dev`) keep `com.apple.kernel` `LC_UUID`
    unchanged while changing `kc-x1e.macho` SHA-256 and `commit`. Checking `kc_sha256` ensures
    `dev` channel kext updates are detected without requiring `--force`.
    """
    run_uuid = status_info.get("running_kernel_uuid")
    rem_uuid = manifest.get("kernel_uuid")
    if not run_uuid or not rem_uuid or run_uuid != rem_uuid:
        return False

    rem_kc_sha = manifest.get("files", {}).get("kc-x1e.macho", {}).get("sha256")
    staged = status_info.get("staged_meta")
    applied_kc_sha = (
        staged.get("kc_sha256")
        if (isinstance(staged, dict) and staged.get("applied_and_cleaned") and staged.get("kc_sha256"))
        else None
    )
    if rem_kc_sha and applied_kc_sha:
        return applied_kc_sha == rem_kc_sha

    effective_channel = manifest.get("channel") or requested_channel
    if effective_channel == "dev" and rem_kc_sha and applied_kc_sha != rem_kc_sha:
        return False
    return True


def fetch_online_manifest_only(
    *,
    github_repo: Optional[str],
    github_tag: Optional[str],
    lan_url: Optional[str],
    allow_insecure_http: bool = False,
    channel: str = "stable",
) -> Tuple[dict, Dict[str, str], str, str]:
    """Fetch only `update-manifest.json` (~2 KB) for lightweight online `check`."""
    if channel not in OTA_CHANNELS:
        raise RuntimeError(f"Unsupported OTA channel {channel!r} (expected one of {OTA_CHANNELS})")
    if lan_url:
        base = lan_url.strip().rstrip("/")
        m_url = f"{base}/update-manifest.json"
        manifest = json.loads(
            _http_get(m_url, require_github=False, allow_insecure_http=allow_insecure_http).decode("utf-8")
        )
        urls: Dict[str, str] = {}
        for name in manifest.get("files", {}):
            if "/" in name or "\\" in name or name.startswith("."):
                raise RuntimeError(f"Invalid asset name in manifest: {name!r}")
            u = f"{base}/{name}"
            validate_ota_url(u, require_github=False, allow_insecure_http=allow_insecure_http)
            urls[name] = u
        return manifest, urls, f"LAN ({base})", ""
    if github_repo:
        repo = github_repo.strip()
        if not repo or "/" not in repo or any(c in repo for c in ("?", "#", "\\", "..")):
            raise RuntimeError(f"Invalid GitHub repository: {github_repo!r}")
        if github_tag:
            api_url = f"https://api.github.com/repos/{repo}/releases/tags/{github_tag}"
            try:
                rel = json.loads(_http_get(api_url, require_github=True, allow_insecure_http=False).decode("utf-8"))
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    raise RuntimeError(f"GitHub Release tag '{github_tag}' not found in '{repo}'.") from exc
                raise
        elif channel == "dev":
            api_url = f"https://api.github.com/repos/{repo}/releases?per_page=20"
            rel_list = json.loads(_http_get(api_url, require_github=True, allow_insecure_http=False).decode("utf-8"))
            rel = select_github_release_for_channel(rel_list if isinstance(rel_list, list) else [], "dev")
            if rel is None:
                raise RuntimeError(
                    f"No published OTA Release or Dev Preview found in GitHub repo '{repo}' yet "
                    f"(publish one with `publish_release.py github --repo {repo} --channel dev`)."
                )
        else:
            api_url = f"https://api.github.com/repos/{repo}/releases/latest"
            try:
                rel = json.loads(_http_get(api_url, require_github=True, allow_insecure_http=False).decode("utf-8"))
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    raise RuntimeError(
                        f"No published Stable OTA Release found in GitHub repo '{repo}' yet "
                        f"(try `--channel dev` for main/dev preview builds, or publish a formal release)."
                    ) from exc
                raise
        assets = {a["name"]: a["browser_download_url"] for a in rel.get("assets", []) if "name" in a}
        if "update-manifest.json" not in assets:
            raise RuntimeError(f"GitHub Release {rel.get('tag_name', '?')} in {repo} has no update-manifest.json")
        m_url = validate_ota_url(assets["update-manifest.json"], require_github=True, allow_insecure_http=False)
        manifest = json.loads(_http_get(m_url, require_github=True, allow_insecure_http=False).decode("utf-8"))
        urls = {}
        for name in manifest.get("files", {}):
            if name not in assets:
                raise RuntimeError(f"Release {rel.get('tag_name')} missing asset {name!r}")
            urls[name] = validate_ota_url(assets[name], require_github=True, allow_insecure_http=False)
        notes = str(rel.get("body") or "").strip()
        eff_chan = manifest.get("channel") or ("dev" if rel.get("prerelease") else channel)
        return manifest, urls, f"GitHub ({repo} @ {rel.get('tag_name', '?')} [{eff_chan}])", notes
    raise RuntimeError("specify --github-repo or --lan-url")


def fetch_ota_bundle_to_dir(
    dest_dir: Path,
    *,
    from_local_build: bool,
    from_ota_dir: Optional[Path],
    github_repo: Optional[str],
    github_tag: Optional[str],
    lan_url: Optional[str],
    allow_insecure_http: bool,
    efi_dir: Path,
    kc_dir: Optional[Path],
    kc_profile: str,
    config_path: Path,
    version_tag: Optional[str],
    channel: str = "stable",
    sign_key: Optional[Path] = None,
    release_seq: Optional[int] = None,
    include_gpuaddon: bool = False,
    allow_gpuaddon_overwrite: bool = False,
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
            include_gpuaddon=include_gpuaddon,
            channel=channel,
            sign_key=sign_key,
            release_seq=release_seq,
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
        require_gh = not bool(lan_url)
        manifest, urls, src_label, _ = fetch_online_manifest_only(
            github_repo=None if lan_url else github_repo,
            github_tag=github_tag,
            lan_url=lan_url,
            allow_insecure_http=allow_insecure_http,
            channel=channel,
        )
        # Preserve exact raw manifest bytes when downloading from LAN/GitHub so Ed25519 signature verifies!
        if lan_url:
            base = lan_url.strip().rstrip("/")
            raw_m = _http_get(
                f"{base}/update-manifest.json",
                require_github=False,
                allow_insecure_http=allow_insecure_http,
            )
            (dest_dir / "update-manifest.json").write_bytes(raw_m)
            try:
                raw_sig = _http_get(
                    f"{base}/update-manifest.json.sig",
                    require_github=False,
                    allow_insecure_http=allow_insecure_http,
                )
                (dest_dir / "update-manifest.json.sig").write_bytes(raw_sig)
            except Exception:
                pass
        else:
            (dest_dir / "update-manifest.json").write_text(
                json.dumps(manifest, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        files_meta = manifest.get("files", {})
        total_bundle_bytes = sum(int(m.get("size") or 0) for m in files_meta.values())
        completed_bytes = 0
        dl_start = time.monotonic()
        for asset_name, url in urls.items():
            expected_sz = int(files_meta.get(asset_name, {}).get("size") or 0)

            def _emit_dl_progress(file_done: int, _file_total: int, _name: str = asset_name, _base: int = completed_bytes) -> None:
                done_all = _base + file_done
                elapsed = max(time.monotonic() - dl_start, 0.05)
                speed_mibs = (done_all / (1024 * 1024)) / elapsed
                pct = min(100.0, (done_all * 100.0 / total_bundle_bytes)) if total_bundle_bytes > 0 else 0.0
                print(
                    f"[OTA_PROGRESS] phase=download pct={pct:.1f} "
                    f"done_mib={done_all / (1024 * 1024):.2f} "
                    f"total_mib={total_bundle_bytes / (1024 * 1024):.2f} "
                    f"speed_mib_s={speed_mibs:.2f} file={_name}",
                    flush=True,
                )

            written = _http_download_to_file(
                url,
                dest_dir / asset_name,
                require_github=require_gh,
                allow_insecure_http=allow_insecure_http and not require_gh,
                expected_size=expected_sz,
                progress_cb=_emit_dl_progress,
            )
            completed_bytes += written
    else:
        raise RuntimeError("specify one of --github-repo, --lan-url, --from-local-build, or --from-ota-dir")

    print("[OTA_PROGRESS] phase=verify pct=100.0", flush=True)
    tar_bytes = ISC_MOD.pack_ota_release_dir_to_tar(dest_dir)
    with tempfile.TemporaryDirectory(prefix="x1e-ota-preflight-") as check_td:
        chk = Path(check_td)
        manifest = ISC_MOD.extract_and_verify_ota_tar(tar_bytes, chk)
        if "kc-x1e.macho.gpuaddon" in manifest.get("files", {}) and not allow_gpuaddon_overwrite:
            raise RuntimeError(
                "OTA bundle includes kc-x1e.macho.gpuaddon (which may overwrite device Wi-Fi/BT firmware); "
                "re-run with --allow-gpuaddon-overwrite to explicitly confirm"
            )
        UPDATE_MOD.verify_pe_arm64((chk / "UniXNU.efi").read_bytes(), "UniXNU.efi")
        UPDATE_MOD.verify_pe_arm64((chk / "DarwinBoot.efi").read_bytes(), "DarwinBoot.efi")
        if (chk / "kc-x1e.macho").is_file():
            UPDATE_MOD.verify_kc_fileset((chk / "kc-x1e.macho").read_bytes(), "kc-x1e.macho")
        _, _, errs = UPDATE_MOD.BOOTARGS_MOD.check_file(chk / "unixnu.toml")
        if errs:
            raise RuntimeError("unixnu.toml preflight failed: " + "; ".join(errs))

    return manifest, src_label


def os_access_writable(path: Path) -> bool:
    return os.access(path, os.W_OK | os.X_OK)


def _ensure_local_isc_writable(isc_mount: Path) -> None:
    """If `/System/Volumes/iSCPreboot` or `/Volumes/iSCBase` root is owned by root/UID 1000,
    create `<isc_mount>/.x1e-ota` owned by the current macOS user once via sudo so daily OTA runs unprivileged.
    """
    wdir = ISC_MOD.resolve_isc_writable_dir(isc_mount)
    if os_access_writable(wdir):
        return
    sub = isc_mount / ISC_MOD.STAGE_SUBDIR_NAME
    uid = subprocess.check_output(["id", "-u"], text=True).strip()
    gid = subprocess.check_output(["id", "-g"], text=True).strip()
    print(f"Initializing one-time write directory {sub} (requires sudo once)...", flush=True)
    subprocess.run(["sudo", "mkdir", "-p", str(sub)], check=True)
    subprocess.run(["sudo", "chown", f"{uid}:{gid}", str(sub)], check=True)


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
        _ensure_local_isc_writable(isc_mount)
        mbox = ISC_MOD.stage_ota_tar_to_isc_dir(
            isc_mount,
            ota_tar_bytes,
            target_entry_id=target_entry_id,
            meta_extra=meta_extra,
        )
        wdir = ISC_MOD.resolve_isc_writable_dir(isc_mount)
        got_mbox = ISC_MOD.scan_isc_best_mailbox(wdir / ISC_MOD.MAILBOX_FILENAME)
        got_tar = ISC_MOD.reassemble_ota_tar_from_isc(wdir / ISC_MOD.PAYLOAD_CHUNKS_FILENAME, mbox)
        if got_mbox is None or got_mbox.seq != mbox.seq or hashlib.sha256(got_tar).digest() != mbox.payload_sha256:
            raise RuntimeError("local iSC staging read-back verification failed")
        return json.loads((wdir / ISC_MOD.STAGE_META_FILENAME).read_text(encoding="utf-8"))

    isc_mod_b64 = base64.b64encode((HERE / "x1e_isc_ota.py").read_bytes()).decode("ascii")
    meta_json = json.dumps(meta_extra)
    remote_py = f"""
import base64, hashlib, json, sys, types
from pathlib import Path

mod_src = base64.b64decode({isc_mod_b64!r}).decode("utf-8")
isc_mod = types.ModuleType("x1e_isc_ota")
sys.modules["x1e_isc_ota"] = isc_mod
exec(compile(mod_src, "x1e_isc_ota.py", "exec"), isc_mod.__dict__)

tar_bytes = sys.stdin.buffer.read()
isc_dir = Path({str(isc_mount)!r})
mbox = isc_mod.stage_ota_tar_to_isc_dir(
    isc_dir,
    tar_bytes,
    target_entry_id={target_entry_id!r},
    meta_extra=json.loads({meta_json!r}),
)
wdir = isc_mod.resolve_isc_writable_dir(isc_dir)
got_mbox = isc_mod.scan_isc_best_mailbox(wdir / isc_mod.MAILBOX_FILENAME)
got_tar = isc_mod.reassemble_ota_tar_from_isc(wdir / isc_mod.PAYLOAD_CHUNKS_FILENAME, mbox)
if got_mbox is None or got_mbox.seq != mbox.seq or hashlib.sha256(got_tar).digest() != mbox.payload_sha256:
    raise RuntimeError("remote iSC staging read-back verification failed")
print((wdir / isc_mod.STAGE_META_FILENAME).read_text(encoding="utf-8"))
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
        _ensure_local_isc_writable(isc_mount)
        ISC_MOD.stage_boot_once_to_isc_dir(isc_mount, entry_id)
        wdir = ISC_MOD.resolve_isc_writable_dir(isc_mount)
        return json.loads((wdir / ISC_MOD.STAGE_META_FILENAME).read_text(encoding="utf-8"))

    isc_mod_b64 = base64.b64encode((HERE / "x1e_isc_ota.py").read_bytes()).decode("ascii")
    remote_py = f"""
import base64, sys, types
from pathlib import Path

mod_src = base64.b64decode({isc_mod_b64!r}).decode("utf-8")
isc_mod = types.ModuleType("x1e_isc_ota")
sys.modules["x1e_isc_ota"] = isc_mod
exec(compile(mod_src, "x1e_isc_ota.py", "exec"), isc_mod.__dict__)

isc_dir = Path({str(isc_mount)!r})
isc_mod.stage_boot_once_to_isc_dir(isc_dir, {entry_id!r})
wdir = isc_mod.resolve_isc_writable_dir(isc_dir)
print((wdir / isc_mod.STAGE_META_FILENAME).read_text(encoding="utf-8"))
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
        return ISC_MOD.cleanup_isc_dir(isc_mount, write_tombstone=True)
    isc_mod_b64 = base64.b64encode((HERE / "x1e_isc_ota.py").read_bytes()).decode("ascii")
    remote_py = f"""
import base64, json, sys, types
from pathlib import Path

mod_src = base64.b64decode({isc_mod_b64!r}).decode("utf-8")
isc_mod = types.ModuleType("x1e_isc_ota")
sys.modules["x1e_isc_ota"] = isc_mod
exec(compile(mod_src, "x1e_isc_ota.py", "exec"), isc_mod.__dict__)

print(json.dumps(isc_mod.cleanup_isc_dir(Path({str(isc_mount)!r}), write_tombstone=True)))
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
        "sync; sleep 1; "
        "(osascript -e 'tell application \"System Events\" to restart' >/dev/null 2>&1 "
        "|| sudo -n shutdown -r now >/dev/null 2>&1)"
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
    user_cfg = load_user_config()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add_target_opts(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--target", default=None, help="Optional SSH user@host (omit when running directly on Yoga macOS)")
        sp.add_argument("--ssh-key", type=Path, default=None, help="Optional SSH private key path")
        sp.add_argument("--ssh-port", type=int, default=None, help="Optional SSH port")
        sp.add_argument(
            "--isc-mount",
            type=Path,
            default=None,
            help="Mounted iSC volume path (default: auto-detect /System/Volumes/iSCPreboot or /Volumes/iSCBase)",
        )

    p_cfg = sub.add_parser("config", help="View or save default online OTA source (~/.config/x1e-ota/config.json)")
    p_cfg.add_argument("--github-repo", default=None, help=f"Set default GitHub owner/repo (default: {DEFAULT_GITHUB_REPO})")
    p_cfg.add_argument(
        "--channel",
        default=None,
        choices=OTA_CHANNELS,
        help="Set default release channel: 'stable' (formal release) or 'dev' (main/dev branch preview)",
    )
    p_cfg.add_argument("--lan-url", default=None, help="Set optional default server URL (pass '' to clear)")
    p_cfg.add_argument("--allow-insecure-http", action="store_true", help="Allow plaintext http:// for saved --lan-url")

    p_st = sub.add_parser("status", help="Inspect live macOS kernel UUID & iSC staging status (read-only)")
    add_target_opts(p_st)

    p_chk = sub.add_parser("check", help="Check online for updates and compare against running macOS kernel UUID")
    add_target_opts(p_chk)
    p_chk.add_argument("--github-repo", default=user_cfg.get("github_repo", DEFAULT_GITHUB_REPO))
    p_chk.add_argument(
        "--channel",
        default=user_cfg.get("channel", "stable"),
        choices=OTA_CHANNELS,
        help="OTA channel: 'stable' (official releases) or 'dev' (main/dev branch pre-release preview)",
    )
    p_chk.add_argument("--tag", default=None, help="Optional specific GitHub Release tag (overrides --channel)")
    p_chk.add_argument("--lan-url", default=user_cfg.get("lan_url") or None, help="Optional custom/LAN update server URL")
    p_chk.add_argument(
        "--allow-insecure-http",
        action="store_true",
        default=bool(user_cfg.get("allow_insecure_http", False)),
        help="Explicitly allow plaintext http:// for --lan-url on a trusted LAN",
    )

    p_src = sub.add_parser(
        "check-source",
        help="Check GitHub branch commits directly (no Release assets required) for source-driven local/LAN builds",
    )
    add_target_opts(p_src)
    p_src.add_argument("--github-repo", default=user_cfg.get("github_repo", DEFAULT_GITHUB_REPO))
    p_src.add_argument("--branch", default="main", help="GitHub branch to track (default: main)")
    p_src.add_argument("--json", action="store_true", help="Print machine-readable JSON")

    p_rec_src = sub.add_parser("record-source", help="Record locally installed upstream commit SHA for check-source")
    p_rec_src.add_argument("--commit", default=None, help="Overall installed upstream commit SHA")
    p_rec_src.add_argument("--metal-commit", default=None, help="Installed NativeAdrenoMetalV2 commit SHA")
    p_rec_src.add_argument("--kernel-commit", default=None, help="Installed kernelcache commit SHA")

    def add_update_parser(name: str, help_text: str) -> None:
        sp = sub.add_parser(name, help=help_text)
        add_target_opts(sp)
        sp.add_argument("--from-local-build", action="store_true", help="Pack local --efi-dir / --kc-dir build")
        sp.add_argument("--from-ota-dir", type=Path, default=None, help="Use pre-packed OTA release directory")
        sp.add_argument("--github-repo", default=None, help="Pull OTA release from GitHub owner/repo")
        sp.add_argument(
            "--channel",
            default=user_cfg.get("channel", "stable"),
            choices=OTA_CHANNELS,
            help="OTA channel: 'stable' (official releases) or 'dev' (main/dev branch pre-release preview)",
        )
        sp.add_argument("--tag", default=None, help="Specific GitHub Release tag (overrides --channel)")
        sp.add_argument("--lan-url", default=None, help="Pull OTA release from custom/LAN server")
        sp.add_argument(
            "--allow-insecure-http",
            action="store_true",
            default=bool(user_cfg.get("allow_insecure_http", False)),
            help="Explicitly allow plaintext http:// for --lan-url on a trusted LAN",
        )
        sp.add_argument("--efi-dir", type=Path, default=ROOT / "build" / "efi")
        sp.add_argument("--kc-dir", type=Path, default=None)
        sp.add_argument("--kc-profile", default="legacy", choices=("legacy", "26C60", "26C60-control"))
        sp.add_argument("--config", type=Path, default=ROOT / "config" / "unixnu.toml")
        sp.add_argument("--version", default=None)
        sp.add_argument("--sign-key", type=Path, default=None, help="Ed25519 private key JSON (for --from-local-build)")
        sp.add_argument("--release-seq", type=int, default=None, help="Monotonic anti-rollback release_seq (for --from-local-build)")
        sp.add_argument("--include-gpuaddon", action="store_true", help="Include kc-x1e.macho.gpuaddon when packing --from-local-build")
        sp.add_argument("--allow-gpuaddon-overwrite", action="store_true", help="Explicitly confirm overwriting target ESP kc-x1e.macho.gpuaddon")
        sp.add_argument("--target-entry", default="x1e-updater", help="Boot entry id for UniXNU mailbox (default: x1e-updater)")
        sp.add_argument("--force", action="store_true", help="Stage update even if running kernel UUID already matches")
        sp.add_argument("--execute", action="store_true", help="Write verified OTA chunks + mailbox to iSC")
        sp.add_argument("--reboot", action="store_true", help="Trigger macOS reboot immediately after --execute")

    add_update_parser("update", "Download/verify online OTA & stage closed-loop ESP/kernel update into iSC")
    add_update_parser("stage", "Alias for `update`")

    p_confirm = sub.add_parser(
        "confirm-boot",
        help="Confirm current macOS boot is healthy (writes Mode=3 CONFIRM_HEALTHY on iSC to disarm 2-strike fallback)",
    )
    add_target_opts(p_confirm)

    p_rec = sub.add_parser("recovery", help="Reboot once directly into On-ESP Wi-Fi Recovery (`x1e-updater`)")
    add_target_opts(p_rec)
    p_rec.add_argument("--execute", action="store_true", help="Arm one-shot Recovery mailbox in iSC")
    p_rec.add_argument("--reboot", action="store_true", help="Reboot immediately into Recovery")

    p_rb = sub.add_parser("rollback", help="Reboot once into previous fallback kernel (`macos-prev`)")
    add_target_opts(p_rb)
    p_rb.add_argument("--execute", action="store_true", help="Arm one-shot macos-prev mailbox in iSC")
    p_rb.add_argument("--reboot", action="store_true", help="Reboot immediately into macos-prev")

    p_boot = sub.add_parser("boot-once", help="Arm one-shot UniXNU boot entry switch via iSC mailbox")
    p_boot.add_argument("entry_id", help="Target unixnu.toml [[entry]] id (e.g. macos-prev, x1e-updater, macos)")
    add_target_opts(p_boot)
    p_boot.add_argument("--execute", action="store_true", help="Write one-shot mailbox to iSC")
    p_boot.add_argument("--reboot", action="store_true", help="Reboot immediately after arming")

    p_clean = sub.add_parser("cleanup", help="Disarm (tombstone) and remove staged .x1e-ota-* payload chunks from iSC")
    add_target_opts(p_clean)

    args = ap.parse_args(argv)
    try:
        if args.cmd == "config":
            changed = False
            if args.github_repo is not None:
                user_cfg["github_repo"] = args.github_repo.strip() or DEFAULT_GITHUB_REPO
                changed = True
            if args.channel is not None:
                user_cfg["channel"] = args.channel
                changed = True
            if args.lan_url is not None:
                clean_lan = args.lan_url.strip()
                if clean_lan.lower().startswith("http://") and not args.allow_insecure_http:
                    raise RuntimeError("pass --allow-insecure-http to save a plaintext http:// --lan-url")
                user_cfg["lan_url"] = clean_lan
                user_cfg["allow_insecure_http"] = bool(args.allow_insecure_http) if clean_lan else False
                changed = True
            if changed:
                save_user_config(user_cfg)
            print(json.dumps(user_cfg, indent=2, ensure_ascii=False))
            return 0

        if args.cmd == "status":
            st = query_target_status(
                target=args.target,
                ssh_key=args.ssh_key,
                ssh_port=args.ssh_port,
                isc_mount=args.isc_mount,
            )
            print(json.dumps(st, indent=2, ensure_ascii=False))
            return 0

        if args.cmd == "record-source":
            rec = load_installed_source()
            if args.commit:
                rec["commit"] = args.commit.strip()
            if args.metal_commit:
                rec["metal_commit"] = args.metal_commit.strip()
            if args.kernel_commit:
                rec["kernel_commit"] = args.kernel_commit.strip()
            rec["updated_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            save_installed_source(rec)
            print(json.dumps(rec, indent=2, ensure_ascii=False))
            return 0

        if args.cmd == "check-source":
            st = query_target_status(
                target=args.target,
                ssh_key=args.ssh_key,
                ssh_port=args.ssh_port,
                isc_mount=args.isc_mount,
            )
            rec = load_installed_source()
            staged = st.get("staged_meta") if isinstance(st.get("staged_meta"), dict) else {}
            installed_commit = (
                rec.get("commit")
                or rec.get("metal_commit")
                or rec.get("kernel_commit")
                or staged.get("commit")
            )
            info = fetch_github_source_updates(args.github_repo, args.branch, installed_commit)
            if args.json:
                print(json.dumps(info, indent=2, ensure_ascii=False))
                return 0
            print(f"=== X1E macOS Source-Driven Update Check (GitHub {info['repo']} @ {info['branch']}) ===")
            print(f"  Current host   : {st.get('hostname')} ({st.get('kernel_version')})")
            print(f"  Installed ref  : {info['installed_commit'] or 'unknown (not yet recorded)'}")
            print(f"  Update channel : source ({info['branch']} branch commits — builds locally, no Release needed)")
            print(f"  Remote version : {info['branch']}@{info['remote_short']} (commit {info['remote_short']}, date={info['remote_date']})")
            if info["scopes"]:
                scope_str = ", ".join(f"{k}({v})" for k, v in info["scopes"].items())
                print(f"  Bundle size    : {len(info['new_commits'])} new commit(s) [{scope_str}]")
            else:
                print(f"  Bundle size    : {len(info['new_commits'])} new commit(s)")
            for c in info["new_commits"][:8]:
                print(f"    - {c['sha']} {c['subject']}")
            print()
            if info["up_to_date"]:
                print("  Status         : Up to date (installed source commit matches remote branch HEAD)")
            else:
                print("  Status         : Update available")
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
                allow_insecure_http=args.allow_insecure_http,
                channel=args.channel,
            )
            files_map = manifest.get("files", {})
            total_mib = sum(int(m.get("size", 0)) for m in files_map.values()) / (1024 * 1024)
            run_uuid = st.get("running_kernel_uuid")
            rem_uuid = manifest.get("kernel_uuid")
            eff_channel = manifest.get("channel") or args.channel
            eff_branch = manifest.get("branch")
            up_to_date = is_target_up_to_date(st, manifest, requested_channel=args.channel)

            print(f"=== X1E macOS Online Update Check ({src_label}) ===")
            print(f"  Current host   : {st.get('hostname')} ({st.get('kernel_version')})")
            if run_uuid:
                print(f"  Running kernel : {run_uuid}")
            chan_desc = (
                f"dev (experimental preview from '{eff_branch or 'main/dev'}' branch - may contain bugs)"
                if eff_channel == "dev"
                else "stable (official release)"
            )
            print(f"  Update channel : {chan_desc}")
            print(f"  iSC staging    : {st.get('isc_mount')} ({'mounted' if st.get('isc_mounted') else 'NOT mounted'}, free: {st.get('isc_free_mib')} MiB)")
            if st.get("auto_cleaned_applied_chunks"):
                print(f"  Auto-cleanup   : Reclaimed applied OTA chunks & wrote Mode=0 disarm tombstone on {st.get('isc_mount')}")
            print(f"  Remote version : {manifest.get('version')} (commit {manifest.get('commit')}, kernel_uuid={rem_uuid or 'n/a'})")
            print(f"  Bundle size    : {total_mib:.2f} MiB across {len(files_map)} ESP component(s)")
            for name, meta in sorted(files_map.items(), key=lambda kv: kv[1].get("esp_rel", kv[0])):
                print(f"    - {meta.get('esp_rel', name):<38} sha256={meta.get('sha256', '')[:12]}  ({int(meta.get('size', 0)) / (1024 * 1024):.2f} MiB)")
            if notes:
                first_lines = [ln for ln in notes.splitlines() if ln.strip()][:5]
                if first_lines:
                    print("  Release notes  : " + " | ".join(first_lines))
            print(f"\n  Status         : {'Up to date (running kernel matches remote release)' if up_to_date else 'Update available'}")
            return 0

        if args.cmd == "confirm-boot":
            st = query_target_status(
                target=args.target,
                ssh_key=args.ssh_key,
                ssh_port=args.ssh_port,
                isc_mount=args.isc_mount,
                auto_clean_applied=False,
            )
            resolved_isc = Path(st["isc_mount"])
            if args.target:
                raise RuntimeError("confirm-boot currently runs directly on the booted Yoga macOS target")
            _ensure_local_isc_writable(resolved_isc)
            staged = st.get("staged_meta") if isinstance(st.get("staged_meta"), dict) else {}
            req_hex = str(staged.get("request_id") or "")
            req_bytes = bytes.fromhex(req_hex) if len(req_hex) == 32 else None
            mbox = ISC_MOD.stage_confirm_healthy_to_isc_dir(resolved_isc, request_id=req_bytes)
            print(
                f"Confirmed healthy boot on {resolved_isc} "
                f"(Mode=3 CONFIRM_HEALTHY, seq={mbox.seq}, req={mbox.request_id_hex[:12]})."
            )
            return 0

        if args.cmd == "cleanup":
            st = query_target_status(
                target=args.target,
                ssh_key=args.ssh_key,
                ssh_port=args.ssh_port,
                isc_mount=args.isc_mount,
                auto_clean_applied=False,
            )
            resolved_isc = Path(st["isc_mount"])
            removed = _cleanup_on_target(
                target=args.target,
                ssh_key=args.ssh_key,
                ssh_port=args.ssh_port,
                isc_mount=resolved_isc,
            )
            print(f"Cleaned & disarmed staged iSC files on {args.target or 'local'} ({resolved_isc}): {removed or '(nothing staged)'}")
            return 0

        if args.cmd in ("recovery", "rollback", "boot-once"):
            st = query_target_status(
                target=args.target,
                ssh_key=args.ssh_key,
                ssh_port=args.ssh_port,
                isc_mount=args.isc_mount,
                auto_clean_applied=False,
            )
            resolved_isc = Path(st["isc_mount"])
            entry_id = (
                "x1e-updater"
                if args.cmd == "recovery"
                else ("macos-prev" if args.cmd == "rollback" else args.entry_id)
            )
            where = f"{args.target}:{resolved_isc}" if args.target else str(resolved_isc)
            print(f"=== X1E One-Shot Boot Mailbox Plan ({where}) ===")
            print(f"  Target entry id : {entry_id}")
            print("  Mode            : 1 (BOOT_ENTRY_ONCE)")
            print(f"  Auto-reboot     : {'yes' if args.reboot else 'no'}")
            if not args.execute:
                print("\nDry-run preview complete (no files written). Re-run with --execute [--reboot] to arm.")
                return 0
            meta = _stage_boot_once_on_target(
                target=args.target,
                ssh_key=args.ssh_key,
                ssh_port=args.ssh_port,
                isc_mount=resolved_isc,
                entry_id=entry_id,
            )
            print(f"\nArmed one-shot mailbox seq={meta['seq']} -> entry '{entry_id}'!")
            if args.reboot:
                _trigger_reboot(target=args.target, ssh_key=args.ssh_key, ssh_port=args.ssh_port)
                print("Reboot triggered.")
            return 0

        if args.cmd in ("update", "stage"):
            gh_repo = args.github_repo
            lan_url = args.lan_url
            if not args.from_local_build and args.from_ota_dir is None and not gh_repo and not lan_url:
                lan_url = user_cfg.get("lan_url") or None
                if not lan_url:
                    gh_repo = user_cfg.get("github_repo", DEFAULT_GITHUB_REPO)

            st = query_target_status(
                target=args.target,
                ssh_key=args.ssh_key,
                ssh_port=args.ssh_port,
                isc_mount=args.isc_mount,
            )
            resolved_isc = Path(st["isc_mount"])
            if not st.get("isc_mounted"):
                raise RuntimeError(f"target iSC volume {resolved_isc} is not mounted on {args.target or 'local host'}")

            if (lan_url or gh_repo) and not args.force and st.get("running_kernel_uuid"):
                rem_manifest, _, src_lbl, _ = fetch_online_manifest_only(
                    github_repo=None if lan_url else gh_repo,
                    github_tag=args.tag,
                    lan_url=lan_url,
                    allow_insecure_http=args.allow_insecure_http,
                    channel=args.channel,
                )
                if is_target_up_to_date(st, rem_manifest, requested_channel=args.channel):
                    print(
                        f"Running kernel ({st['running_kernel_uuid']}) already matches {src_lbl} "
                        f"{rem_manifest.get('version')} (pass --force to re-stage anyway)."
                    )
                    return 0

            with tempfile.TemporaryDirectory(prefix="x1e-remote-ota-") as td:
                bundle_dir = Path(td) / "ota"
                manifest, src_label = fetch_ota_bundle_to_dir(
                    bundle_dir,
                    from_local_build=args.from_local_build,
                    from_ota_dir=args.from_ota_dir,
                    github_repo=gh_repo,
                    github_tag=args.tag,
                    lan_url=lan_url,
                    allow_insecure_http=args.allow_insecure_http,
                    efi_dir=args.efi_dir,
                    kc_dir=args.kc_dir,
                    kc_profile=args.kc_profile,
                    config_path=args.config,
                    version_tag=args.version,
                    channel=args.channel,
                    sign_key=args.sign_key,
                    release_seq=args.release_seq,
                    include_gpuaddon=args.include_gpuaddon,
                    allow_gpuaddon_overwrite=args.allow_gpuaddon_overwrite,
                )
                ota_tar = ISC_MOD.pack_ota_release_dir_to_tar(bundle_dir)
                tar_sha = hashlib.sha256(ota_tar).hexdigest()
                n_chunks = (len(ota_tar) + ISC_MOD.CHUNK_DATA_CAP - 1) // ISC_MOD.CHUNK_DATA_CAP

                where = f"{args.target}:{resolved_isc}" if args.target else str(resolved_isc)
                print(f"=== X1E macOS Closed-Loop Online Update Plan ({where}) ===")
                print(f"  Target host     : {st.get('hostname')} ({st.get('system')} {st.get('machine')}, free iSC: {st.get('isc_free_mib')} MiB)")
                print(f"  OTA source      : {src_label}")
                print(f"  Bundle version  : {manifest.get('version')} (commit {manifest.get('commit')}, kernel_uuid={manifest.get('kernel_uuid') or 'n/a'})")
                print(f"  Payload archive : {len(ota_tar) / (1024 * 1024):.2f} MiB ({n_chunks} x 4 KiB X1EOTAC2 CRC32 chunks, sha256={tar_sha[:16]}...)")
                print(f"  ESP assets      : {', '.join(sorted(manifest.get('files', {}).keys()))}")
                print("  Closed-loop flow: stage on iSC -> UniXNU.efi dual-slot consume -> RAM Updater atomic ESP swap -> auto-reboot to macOS")

                if not args.execute:
                    print("\nDry-run preview complete (0 bytes written to target). Re-run with --execute [--reboot] to apply.")
                    return 0

                meta = _stage_tar_on_target(
                    target=args.target,
                    ssh_key=args.ssh_key,
                    ssh_port=args.ssh_port,
                    isc_mount=resolved_isc,
                    ota_tar_bytes=ota_tar,
                    target_entry_id=args.target_entry,
                    meta_extra={
                        "version": manifest.get("version"),
                        "commit": manifest.get("commit"),
                        "channel": manifest.get("channel") or args.channel,
                        "branch": manifest.get("branch"),
                        "profile": manifest.get("profile"),
                        "kernel_uuid": manifest.get("kernel_uuid"),
                        "kc_sha256": manifest.get("files", {}).get("kc-x1e.macho", {}).get("sha256"),
                        "source": src_label,
                    },
                )
                print(
                    f"\nStaged & read-back verified OTA on {where} "
                    f"(seq={meta['seq']}, req={meta['request_id'][:12]}, chunks={meta['total_chunks']})!"
                )
                if args.reboot:
                    _trigger_reboot(target=args.target, ssh_key=args.ssh_key, ssh_port=args.ssh_port)
                    print("Reboot triggered - Yoga will auto-apply OTA in RAM Linux and reboot back into macOS.")
                else:
                    print("Next macOS restart will automatically enter the RAM Updater, apply OTA, and return to macOS.")
                return 0
    except (RuntimeError, ValueError, UPDATE_MOD.UpdateError, ISC_MOD.IscOtaError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
