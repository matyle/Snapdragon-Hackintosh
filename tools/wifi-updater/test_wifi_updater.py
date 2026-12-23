#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Unit, local-HTTP Wi-Fi Recovery, and macOS closed-loop iSC online update tests for tools/wifi-updater/."""
from __future__ import annotations

import functools
import http.server
import importlib.util
import json
import struct
import sys
import tempfile
import threading
import uuid
import zlib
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


ISC = _load("x1e_isc_ota", ROOT / "tools/wifi-updater/x1e_isc_ota.py")
PUB = _load("x1e_publish", ROOT / "tools/wifi-updater/publish_release.py")
UI = _load("x1e_ui", ROOT / "tools/wifi-updater/x1e_updater_ui.py")
REM = _load("x1e_remote_ota", ROOT / "tools/wifi-updater/remote_ota.py")


def _build_gpt_disk_with_fragmented_isc(
    path: Path,
    mbox_bytes: bytes,
    chunks_bytes: bytes,
    *,
    stale_mbox_bytes: bytes = b"",
) -> Path:
    """Create a valid GPT disk image containing an `Apple_APFS_ISC` (`69646961-...`) partition
    whose 4 KiB blocks store `chunks_bytes` in reverse/fragmented order plus `mbox_bytes` and noise.
    """
    n_chunk_blocks = len(chunks_bytes) // ISC.BLOCK_SIZE
    blocks = [chunks_bytes[i * ISC.BLOCK_SIZE : (i + 1) * ISC.BLOCK_SIZE] for i in range(n_chunk_blocks)]
    part_pages = [b"NXSB-APFS-FAKE".ljust(ISC.BLOCK_SIZE, b"\xA5")]
    if stale_mbox_bytes:
        part_pages.append(stale_mbox_bytes[: ISC.BLOCK_SIZE])
    for idx, blk in enumerate(reversed(blocks)):
        if idx % 3 == 0:
            part_pages.append(b"\x00" * ISC.BLOCK_SIZE)
        part_pages.append(blk)
    part_pages.append(mbox_bytes[: ISC.BLOCK_SIZE])
    part_raw = b"".join(part_pages)

    first_lba = 64  # 32 KiB (4 KiB aligned)
    part_sectors = len(part_raw) // 512
    last_lba = first_lba + part_sectors - 1
    total_lbas = last_lba + 65

    ent = bytearray(128)
    ent[0:16] = ISC.ISC_PART_GUID.bytes_le
    ent[16:32] = uuid.uuid4().bytes_le
    struct.pack_into("<QQ", ent, 32, first_lba, last_lba)
    ent[56 : 56 + 14] = "iSCPreboot".encode("utf-16-le")[:14]
    entries_blob = bytes(ent) + bytes(128 * 127)
    entries_crc = zlib.crc32(entries_blob) & 0xFFFFFFFF

    hdr = bytearray(512)
    hdr[0:8] = b"EFI PART"
    struct.pack_into("<IIIIQQQQ", hdr, 8, 0x00010000, 92, 0, 0, 1, total_lbas - 1, 34, total_lbas - 34)
    hdr[56:72] = uuid.uuid4().bytes_le
    struct.pack_into("<QIII", hdr, 72, 2, 128, 128, entries_crc)
    struct.pack_into("<I", hdr, 16, zlib.crc32(hdr[:92]) & 0xFFFFFFFF)

    disk = bytearray(total_lbas * 512)
    disk[512:1024] = hdr
    disk[1024 : 1024 + len(entries_blob)] = entries_blob
    disk[first_lba * 512 : (last_lba + 1) * 512] = part_raw
    path.write_bytes(disk)
    return path


def test_wifi_recovery_online_pull_and_rollback():
    """Simulate the boot-menu Wi-Fi Recovery & Updater flow:
    1. ESP holds v1 kernel + per-machine `.adt` & `.trustcache` + `Updater/{vmlinuz,initramfs,dtb}`.
    2. Build host serves a privacy-safe v2 OTA release over HTTP (no `.adt`/`.trustcache`).
    3. Recovery UI pulls delta, preserves local `.adt`/`.trustcache`, rotates `Payloads.prev`,
       and keeps both `macos-prev` and `x1e-updater` entries in `unixnu.toml`.
    4. Recovery one-click rollback atomically restores v1 from `Payloads.prev`!
    """
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        esp = base / "esp"
        efi_v1, cfg_v1 = TU.populate_build_tree(base / "host_v1", tag=b"v1", with_addon=True)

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

        efi_v2, cfg_v2 = TU.populate_build_tree(base / "host_v2", tag=b"v2", with_addon=True)
        ota_out = base / "ota_v2"
        PUB.pack_ota_bundle(
            ota_out,
            efi_dir=efi_v2,
            kc_dir=efi_v2,
            config_path=cfg_v2,
            profile="legacy",
            version_tag="v2026.12.23-ota",
            include_local_sidecars=False,
        )
        assert not (ota_out / "kc-x1e.macho.adt").exists()
        assert not (ota_out / "kc-x1e.macho.trustcache").exists()

        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(ota_out))
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            esp_mgr = UI.EspMountManager(esp)
            esp_mgr.save_sources_config(
                {"active": "lan", "lan_url": f"http://127.0.0.1:{port}", "github_repo": "sqlsec/Snapdragon-Hackintosh"}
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

            v2_kc_sha = TU.MOD.sha256_file(efi_v2 / "kc-x1e.macho")
            assert TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho") == v2_kc_sha
            assert TU.MOD.sha256_file(ux / "Payloads.prev/kc-x1e.macho") == v1_kc_sha
            assert TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho.adt") == orig_adt_sha
            assert TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho.trustcache") == orig_tc_sha
            final_toml = (ux / "unixnu.toml").read_text(encoding="utf-8")
            assert 'id = "macos-prev"' in final_toml
            assert 'id = "x1e-updater"' in final_toml

            preview = UI.render_static_preview(esp_mgr)
            assert "Snapdragon Hackintosh" in preview
            # Ensure 100% pure ASCII in on-device RAM Linux Recovery UI so bare-metal fbcon never renders blank/garbled glyphs!
            for fname in ("x1e_updater_ui.py", "x1e_net.py"):
                src_txt = (ROOT / "tools/wifi-updater" / fname).read_text(encoding="utf-8")
                bad_chars = sorted({ch for ch in src_txt if ord(ch) >= 128})
                assert not bad_chars, f"{fname} contains non-ASCII chars incompatible with Linux fbcon: {bad_chars}"

            # Verify Recovery one-click rollback restores v1 cleanly
            TU.MOD.rollback_esp(
                esp,
                config_template=ux / "unixnu.toml",
                from_backup=None,
                execute=True,
                arm_bootnext=False,
            )
            assert TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho") == v1_kc_sha
        finally:
            httpd.shutdown()
            httpd.server_close()


def test_macos_online_closed_loop_isc_update():
    """End-to-end simulation of in-macOS online update (`remote_ota.py check` + `update`):
    1. Serve v2 OTA bundle over HTTP (simulating GitHub Release / LAN server).
    2. Run `remote_ota.py check --lan-url ...` and `remote_ota.py update --lan-url ... --execute`
       into simulated `/Volumes/iSCBase`.
    3. Scatter 4 KiB `X1EOTAC1` chunks out-of-order inside a GPT disk image (`Apple_APFS_ISC`)
       alongside an older stale mailbox block.
    4. Run `x1e_updater_ui.py --esp ... --isc-image ... --auto-only` -> reassembles chunks,
       verifies SHA-256 + DarwinBoot preflight, atomically updates ESP to v2, rotates v1 to
       `Payloads.prev`, preserves `.adt`/`.trustcache`, writes `last_applied_ota.json` &
       `last_mailbox.bin`, and is strictly idempotent on second boot.
    5. Verify a corrupted chunk on `iSC` fails SHA-256 verification cleanly without touching ESP!
    """
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        esp = base / "esp"
        isc_mount = base / "Volumes_iSCBase"
        isc_mount.mkdir(parents=True)

        efi_v1, cfg_v1 = TU.populate_build_tree(base / "host_v1", tag=b"v1", with_addon=True)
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
        v1_kc_sha = TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho")
        orig_adt_sha = TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho.adt")
        orig_tc_sha = TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho.trustcache")

        efi_v2, cfg_v2 = TU.populate_build_tree(base / "host_v2", tag=b"v2", with_addon=True)
        ota_v2 = base / "ota_v2"
        PUB.pack_ota_bundle(
            ota_v2,
            efi_dir=efi_v2,
            kc_dir=efi_v2,
            config_path=cfg_v2,
            profile="legacy",
            version_tag="v2026.12.23-online",
            include_local_sidecars=False,
        )

        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(ota_v2))
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            lan_url = f"http://127.0.0.1:{port}"
            # 1. Online check (fetches only update-manifest.json)
            assert REM.main(["check", "--lan-url", lan_url, "--isc-mount", str(isc_mount)]) == 0

            # 2. Arm an older boot-once mailbox first to test highest-seq precedence
            assert REM.main(["boot-once", "macos-prev", "--isc-mount", str(isc_mount), "--execute"]) == 0
            stale_mbox_raw = (isc_mount / ISC.MAILBOX_FILENAME).read_bytes()

            # 3. Run macOS online update staging over HTTP into `/Volumes/iSCBase`
            assert (
                REM.main(
                    [
                        "update",
                        "--lan-url",
                        lan_url,
                        "--isc-mount",
                        str(isc_mount),
                        "--execute",
                    ]
                )
                == 0
            )
        finally:
            httpd.shutdown()
            httpd.server_close()

        mbox_raw = (isc_mount / ISC.MAILBOX_FILENAME).read_bytes()
        chunks_raw = (isc_mount / ISC.PAYLOAD_CHUNKS_FILENAME).read_bytes()
        gpt_img = _build_gpt_disk_with_fragmented_isc(
            base / "nvme_sim.img",
            mbox_raw,
            chunks_raw,
            stale_mbox_bytes=stale_mbox_raw,
        )

        # Boot 1 into RAM Updater: unattended auto-apply!
        rc = UI.main(["--esp", str(esp), "--isc-image", str(gpt_img), "--auto-only"])
        assert rc == 0

        v2_kc_sha = TU.MOD.sha256_file(efi_v2 / "kc-x1e.macho")
        assert TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho") == v2_kc_sha
        assert TU.MOD.sha256_file(ux / "Payloads.prev/kc-x1e.macho") == v1_kc_sha
        assert TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho.adt") == orig_adt_sha
        assert TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho.trustcache") == orig_tc_sha

        applied_doc = json.loads((upd_dir / "last_applied_ota.json").read_text(encoding="utf-8"))
        assert applied_doc["status"] == "ok"
        assert applied_doc["version"] == "v2026.12.23-online"
        c_seq, c_req = ISC.unpack_consumed_state((upd_dir / "last_mailbox.bin").read_bytes())
        assert c_seq == applied_doc["last_seq"]
        assert c_req.hex() == applied_doc["last_request_id"]

        # Boot 2 with identical iSC contents: strictly idempotent no-op!
        handled, _ = UI.maybe_apply_staged_isc_ota(UI.EspMountManager(esp), isc_source=gpt_img)
        assert handled is False

        # Stage v3 and flip 1 byte inside payload chunk data -> SHA-256 check must reject without touching v2 ESP
        efi_v3, cfg_v3 = TU.populate_build_tree(base / "host_v3", tag=b"v3", with_addon=True)
        assert (
            REM.main(
                [
                    "update",
                    "--from-local-build",
                    "--efi-dir",
                    str(efi_v3),
                    "--kc-dir",
                    str(efi_v3),
                    "--config",
                    str(cfg_v3),
                    "--version",
                    "v2026.12.23-corrupt",
                    "--isc-mount",
                    str(isc_mount),
                    "--execute",
                ]
            )
            == 0
        )
        corrupted_chunks = bytearray((isc_mount / ISC.PAYLOAD_CHUNKS_FILENAME).read_bytes())
        corrupted_chunks[ISC.CHUNK_HDR_SIZE + 10] ^= 0xFF
        bad_gpt = _build_gpt_disk_with_fragmented_isc(
            base / "nvme_corrupt.img",
            (isc_mount / ISC.MAILBOX_FILENAME).read_bytes(),
            bytes(corrupted_chunks),
        )
        rc_bad = UI.main(["--esp", str(esp), "--isc-image", str(bad_gpt), "--auto-only"])
        assert rc_bad == 2
        assert TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho") == v2_kc_sha
        err_doc = json.loads((upd_dir / "last_applied_ota.json").read_text(encoding="utf-8"))
        assert err_doc["status"] == "error" and "SHA-256" in err_doc["error"]


if __name__ == "__main__":
    test_wifi_recovery_online_pull_and_rollback()
    test_macos_online_closed_loop_isc_update()
    print("test_wifi_updater: PASS")
