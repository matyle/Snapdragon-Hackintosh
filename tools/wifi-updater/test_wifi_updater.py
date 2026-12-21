#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Unit and local-HTTP OTA integration tests for tools/wifi-updater/."""
from __future__ import annotations

import functools
import http.server
import importlib.util
import json
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import test_update as TU  # noqa: E402


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


PUB = _load("x1e_publish", ROOT / "tools/wifi-updater/publish_release.py")
UI = _load("x1e_ui", ROOT / "tools/wifi-updater/x1e_updater_ui.py")


def test_public_ota_pack_and_on_device_pull_preserving_local_identity():
    """Simulate the complete Wi-Fi OTA flow:
    1. Yoga ESP initially holds v1 kernel + per-machine `.adt` & `.trustcache` + `Updater/{vmlinuz,initramfs,dtb}`.
    2. Build host packs a v2 OTA release (`includes_private_sidecars=False` -> omits `.adt` and `.trustcache`).
    3. Serve v2 OTA bundle over a real local HTTP server.
    4. Yoga RAM Updater fetches `update-manifest.json`, computes delta, downloads ONLY changed files,
       preserves Yoga's own `.adt` & `.trustcache` AND keeps the `x1e-updater` + `macos-prev` entries in `unixnu.toml`!
    """
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        esp = base / "esp"
        efi_v1, cfg_v1 = TU.populate_build_tree(base / "host_v1", tag=b"v1", with_addon=True)

        # Pre-install `Updater/` files on ESP so `x1e-updater` menu entry is active
        upd_dir = esp / "EFI" / "UniXNU" / "Updater"
        upd_dir.mkdir(parents=True)
        (upd_dir / "vmlinuz").write_bytes(b"MZ-stub")
        (upd_dir / "initramfs.img").write_bytes(b"initrd-stub")
        (upd_dir / "x1e80100-lenovo-yoga-slim7x.dtb").write_bytes(b"dtb-stub")

        assert (
            TU.MOD.main(
                [
                    "esp",
                    "--esp",
                    str(esp),
                    "--efi-dir",
                    str(efi_v1),
                    "--config",
                    str(cfg_v1),
                    "--machine-env",
                    str(base / "none.env"),
                    "--backup-dir",
                    str(base / "bkp"),
                    "--no-bootnext",
                    "--execute",
                ]
            )
            == 0
        )

        ux = esp / "EFI" / "UniXNU"
        orig_adt_sha = TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho.adt")
        orig_tc_sha = TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho.trustcache")
        v1_kc_sha = TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho")
        assert 'id = "x1e-updater"' in (ux / "unixnu.toml").read_text(encoding="utf-8")

        # Host builds v2 kernel and packs a PUBLIC release (no .adt, no .trustcache!)
        efi_v2, cfg_v2 = TU.populate_build_tree(base / "host_v2", tag=b"v2", with_addon=True)
        ota_out = base / "ota_v2"
        PUB.pack_ota_bundle(
            ota_out,
            efi_dir=efi_v2,
            kc_dir=efi_v2,
            config_path=cfg_v2,
            profile="legacy",
            version_tag="v2026.12.21-ota",
            include_local_sidecars=False,
        )
        assert not (ota_out / "kc-x1e.macho.adt").exists()
        assert not (ota_out / "kc-x1e.macho.trustcache").exists()

        # Spin up ephemeral HTTP server on 127.0.0.1:0
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(ota_out))
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            esp_mgr = UI.EspMountManager(esp)
            esp_mgr.save_sources_config(
                {"active": "lan", "lan_url": f"http://127.0.0.1:{port}", "github_repo": "matyle/Snapdragon-Hackintosh"}
            )
            manifest, urls, label = UI.resolve_remote_manifest(esp_mgr.sources_config())
            assert "127.0.0.1" in label
            delta = UI.compute_ota_delta(esp_mgr, manifest)
            assert any(r["esp_rel"] == "Payloads/kc-x1e.macho" and r["status"] == "update" for r in delta)

            progress_events = []
            UI.download_and_apply_ota(
                esp_mgr,
                manifest,
                urls,
                on_progress=lambda a, g, t, s: progress_events.append((a, g, t)),
            )
            assert progress_events

            # Verify v2 kernel installed, v1 rotated to Payloads.prev, local .adt/.trustcache untouched,
            # AND both `macos-prev` and `x1e-updater` entries exist in unixnu.toml!
            v2_kc_sha = TU.MOD.sha256_file(efi_v2 / "kc-x1e.macho")
            assert TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho") == v2_kc_sha
            assert TU.MOD.sha256_file(ux / "Payloads.prev/kc-x1e.macho") == v1_kc_sha
            assert TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho.adt") == orig_adt_sha
            assert TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho.trustcache") == orig_tc_sha
            final_toml = (ux / "unixnu.toml").read_text(encoding="utf-8")
            assert 'id = "macos-prev"' in final_toml
            assert 'id = "x1e-updater"' in final_toml

            # Verify static dashboard preview renders cleanly
            preview = UI.render_static_preview(esp_mgr)
            assert "Snapdragon Hackintosh" in preview and "Payloads.prev" in preview
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    test_public_ota_pack_and_on_device_pull_preserving_local_identity()
    print("test_wifi_updater: PASS")
