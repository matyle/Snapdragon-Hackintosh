#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Deterministic unit, HTTP security, X1ELOG01, dual-ESP BootNext, and closed-loop iSC OTA tests."""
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
    prepend_extra_blocks: bytes = b"",
    xnu_log_ring_payload: bytes = b"",
) -> Path:
    """Create a valid GPT disk image containing an `Apple_APFS_ISC` (`69646961-...`) partition
    (>= 2048 sectors so `isc_last - 2047` holds the 512 KiB `X1ELOG01` circular kernel log ring).
    """
    n_chunk_blocks = len(chunks_bytes) // ISC.BLOCK_SIZE
    blocks = [chunks_bytes[i * ISC.BLOCK_SIZE : (i + 1) * ISC.BLOCK_SIZE] for i in range(n_chunk_blocks)]
    part_pages = [b"NXSB-APFS-FAKE".ljust(ISC.BLOCK_SIZE, b"\xA5")]
    if stale_mbox_bytes:
        part_pages.append(stale_mbox_bytes[: ISC.BLOCK_SIZE])
    if prepend_extra_blocks:
        for off in range(0, len(prepend_extra_blocks), ISC.BLOCK_SIZE):
            part_pages.append(prepend_extra_blocks[off : off + ISC.BLOCK_SIZE])
    for idx, blk in enumerate(reversed(blocks)):
        if idx % 3 == 0:
            part_pages.append(b"\x00" * ISC.BLOCK_SIZE)
        part_pages.append(blk)
    part_pages.append(mbox_bytes[: ISC.BLOCK_SIZE])
    body_raw = b"".join(part_pages)

    # Reserve tail 1 MiB (2048 sectors) for the XNU log ring (`ring_lba = isc_last - 2047`)
    tail_1mib = bytearray(2048 * 512)
    if xnu_log_ring_payload:
        tail_1mib[: len(xnu_log_ring_payload)] = xnu_log_ring_payload
    part_raw = body_raw + bytes(tail_1mib)

    first_lba = 64  # 32 KiB (4 KiB aligned)
    part_sectors = len(part_raw) // 512
    last_lba = first_lba + part_sectors - 1
    total_lbas = last_lba + 65

    ent = bytearray(128)
    ent[0:16] = ISC.ISC_PART_GUID.bytes_le
    ent[16:32] = uuid.uuid4().bytes_le
    struct.pack_into("<QQ", ent, 32, first_lba, last_lba)
    ent[56 : 56 + 20] = "iSCPreboot".encode("utf-16-le")[:20]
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


def _make_efivar_boot_option(part_num: int, part_guid: uuid.UUID, loader_path: str, label: str = "UniXNU") -> bytes:
    """Build a spec-compliant efivarfs `BootXXXX-<GUID>` binary blob (4B var attrs + `EFI_LOAD_OPTION`)."""
    desc = label.encode("utf-16-le") + b"\x00\x00"
    hd_node = struct.pack(
        "<BBHIQQ16sBB",
        4,  # Media Device Path
        1,  # Hard Drive
        42,
        part_num,
        2048,
        262144,
        part_guid.bytes_le,
        2,  # GPT
        2,  # GUID signature
    )
    path_u16 = loader_path.encode("utf-16-le") + b"\x00\x00"
    fp_node = struct.pack("<BBH", 4, 4, 4 + len(path_u16)) + path_u16
    end_node = struct.pack("<BBH", 0x7F, 0xFF, 4)
    dp_list = hd_node + fp_node + end_node
    return struct.pack("<IIH", 0x07, 0x01, len(dp_list)) + desc + dp_list


def test_url_allowlist_and_static_hygiene():
    """Verify GitHub HTTPS domain pinning, plaintext HTTP opt-in guard, pure ASCII, and zero private IPs."""
    # 1. GitHub mode requires HTTPS and exact ALLOWED_GITHUB_HOSTS
    assert UI.validate_download_url(
        "https://api.github.com/repos/sqlsec/Snapdragon-Hackintosh/releases/latest",
        require_github=True,
        allow_insecure_http=False,
    )
    assert UI.validate_download_url(
        "https://objects.githubusercontent.com/github-production-release-asset/123",
        require_github=True,
        allow_insecure_http=False,
    )
    for bad_gh in (
        "http://api.github.com/repos/sqlsec/Snapdragon-Hackintosh/releases/latest",
        "https://evil.example.com/update-manifest.json",
        "https://api.github.com.evil.example/releases",
        "file:///etc/passwd",
    ):
        try:
            UI.validate_download_url(bad_gh, require_github=True, allow_insecure_http=False)
            raise AssertionError(f"should have rejected {bad_gh}")
        except ValueError:
            pass

    # 2. Custom/LAN mode rejects http:// unless allow_insecure_http=True
    try:
        UI.validate_download_url("http://127.0.0.1:8765/update-manifest.json", require_github=False, allow_insecure_http=False)
        raise AssertionError("should have rejected plaintext HTTP without opt-in")
    except ValueError:
        pass
    assert UI.validate_download_url(
        "http://127.0.0.1:8765/update-manifest.json", require_github=False, allow_insecure_http=True
    )

    # 3. Pure ASCII in RAM Linux TUI/net scripts & zero hardcoded RFC1918 /24 LAN IPs anywhere
    for fname in ("x1e_updater_ui.py", "x1e_net.py"):
        src_txt = (ROOT / "tools/wifi-updater" / fname).read_text(encoding="utf-8")
        bad_chars = sorted({ch for ch in src_txt if ord(ch) >= 128})
        assert not bad_chars, f"{fname} contains non-ASCII chars incompatible with Linux fbcon: {bad_chars}"

    priv_prefix = ".".join(("192", "168", ""))
    for py_path in sorted((ROOT / "tools/wifi-updater").glob("*.py")):
        txt = py_path.read_text(encoding="utf-8")
        assert priv_prefix not in txt, f"{py_path.name} contains hardcoded private LAN IP"


def test_wifi_recovery_online_pull_persistent_backup_and_rollback():
    """Simulate boot-menu Wi-Fi Recovery pull, persistent on-ESP backup pruning, TrustCache guard, and rollback."""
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
            requires_trustcache_sha256=orig_tc_sha,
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
            # Plaintext HTTP without allow_insecure_http=True MUST be refused
            esp_mgr.save_sources_config(
                {
                    "active": "lan",
                    "lan_url": f"http://127.0.0.1:{port}",
                    "allow_insecure_http": False,
                    "github_repo": "sqlsec/Snapdragon-Hackintosh",
                }
            )
            try:
                UI.resolve_remote_manifest(esp_mgr.sources_config())
                raise AssertionError("expected plaintext HTTP rejection when allow_insecure_http=False")
            except ValueError:
                pass

            # Explicit opt-in succeeds
            esp_mgr.save_sources_config(
                {
                    "active": "lan",
                    "lan_url": f"http://127.0.0.1:{port}",
                    "allow_insecure_http": True,
                    "github_repo": "sqlsec/Snapdragon-Hackintosh",
                }
            )
            manifest, urls, label = UI.resolve_remote_manifest(esp_mgr.sources_config())
            assert "127.0.0.1" in label

            # Mismatched requires_trustcache_sha256 must abort cleanly before touching ESP
            bad_manifest = {**manifest, "requires_trustcache_sha256": "0" * 64}
            try:
                UI.download_and_apply_ota(esp_mgr, bad_manifest, urls)
                raise AssertionError("expected mismatched requires_trustcache_sha256 to abort")
            except RuntimeError as exc:
                assert "trustcache" in str(exc).lower()
            assert TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho") == v1_kc_sha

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

            # Persistent backup must exist on ESP under `EFI/UniXNU/Updater/backups/esp-*` (not lost in /tmp!)
            bkp_snaps = sorted((upd_dir / "backups").glob("esp-*"))
            assert len(bkp_snaps) == 1
            assert (bkp_snaps[0] / "MANIFEST.json").is_file()
            assert not (bkp_snaps[0] / "files" / "Updater").exists()

            preview = UI.render_static_preview(esp_mgr)
            assert "Snapdragon Hackintosh" in preview

            # Recovery one-click rollback restores v1 cleanly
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


def test_macos_online_closed_loop_isc_crc32_tombstone_and_dual_slots():
    """End-to-end simulation of in-macOS online update (`remote_ota.py`), per-chunk CRC32 recovery,
    dual-slot `X1ECNSM1` consumed state, and `Mode = 0` CoW tombstone disarming.
    """
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        esp = base / "esp"
        isc_mount = base / "iSCPreboot"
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
        orig_addon_sha = TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho.gpuaddon")

        # Generate owner Ed25519 signing keypair and install public key on ESP Updater
        priv_key = base / "owner-ota-key.json"
        pub_key = upd_dir / "trusted_pubkeys.json"
        SIGN_MOD = UI.SIGN_MOD
        SIGN_MOD.generate_keypair(priv_key, pub_key)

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
            sign_key=priv_key,
            release_seq=100,
        )

        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(ota_v2))
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            lan_url = f"http://127.0.0.1:{port}"
            # Plaintext HTTP without --allow-insecure-http MUST fail closed (rc == 1)
            assert REM.main(["check", "--lan-url", lan_url, "--isc-mount", str(isc_mount)]) == 1
            # With --allow-insecure-http succeeds
            assert REM.main(["check", "--lan-url", lan_url, "--allow-insecure-http", "--isc-mount", str(isc_mount)]) == 0

            # Arm an older boot-once mailbox first to test highest-seq precedence
            assert REM.main(["boot-once", "macos-prev", "--isc-mount", str(isc_mount), "--execute"]) == 0
            stale_mbox_raw = (isc_mount / ISC.MAILBOX_FILENAME).read_bytes()

            # Stage v2 online update over HTTP
            assert (
                REM.main(
                    [
                        "update",
                        "--lan-url",
                        lan_url,
                        "--allow-insecure-http",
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

        # Prepend a CRC32-corrupt copy of chunk 0 BEFORE the valid chunks on disk:
        # Per-chunk CRC32 (`X1EOTAC2`) must reject the bad copy and pick up the valid chunk 0!
        bad_dup_chunk0 = bytearray(chunks_raw[: ISC.BLOCK_SIZE])
        bad_dup_chunk0[ISC.CHUNK_HDR_SIZE + 4] ^= 0xFF

        gpt_img = _build_gpt_disk_with_fragmented_isc(
            base / "nvme_sim.img",
            mbox_raw,
            chunks_raw,
            stale_mbox_bytes=stale_mbox_raw,
            prepend_extra_blocks=bytes(bad_dup_chunk0),
        )

        # Boot 1 into RAM Updater: unattended auto-apply!
        rc = UI.main(["--esp", str(esp), "--isc-image", str(gpt_img), "--auto-only"])
        assert rc == 0

        v2_kc_sha = TU.MOD.sha256_file(efi_v2 / "kc-x1e.macho")
        assert TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho") == v2_kc_sha
        assert TU.MOD.sha256_file(ux / "Payloads.prev/kc-x1e.macho") == v1_kc_sha
        assert TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho.adt") == orig_adt_sha
        assert TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho.trustcache") == orig_tc_sha
        # Default OTA omitted `.gpuaddon`, so existing ESP `.gpuaddon` MUST be preserved bit-for-bit!
        assert TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho.gpuaddon") == orig_addon_sha

        applied_doc = json.loads((upd_dir / "last_applied_ota.json").read_text(encoding="utf-8"))
        assert applied_doc["status"] == "ok"
        assert applied_doc["last_release_seq"] == 100
        assert applied_doc["verified_key_id"]
        # Verify 2-strike boot-health guard was armed on ESP
        health_slot, _ = ISC.read_boot_health_state(upd_dir)
        assert health_slot is not None
        assert health_slot.state == ISC.HEALTH_STATE_PENDING
        assert health_slot.remaining_attempts == 2
        assert health_slot.fallback_entry_id == "macos-prev"
        assert health_slot.pending_request_id.hex() == applied_doc["last_request_id"]
        c_seq, c_req, active_slot, corrupt_only = ISC.read_dual_consumed_slots(upd_dir)
        assert not corrupt_only and active_slot == 0
        assert c_seq == applied_doc["last_seq"]
        assert c_req.hex() == applied_doc["last_request_id"]

        # Simulate a second slot write + mid-write power-loss truncating slot B to 9 bytes:
        # `read_dual_consumed_slots` MUST recover `c_seq` from slot A without dropping to 0!
        ISC.write_dual_consumed_slot(upd_dir, c_seq + 10, b"\x99" * 16)
        assert (upd_dir / "last_mailbox_b.bin").is_file()
        (upd_dir / "last_mailbox_b.bin").write_bytes(b"TRUNCATED")
        rec_seq, rec_req, rec_slot, rec_corrupt = ISC.read_dual_consumed_slots(upd_dir)
        assert not rec_corrupt and rec_slot == 0 and rec_seq == c_seq and rec_req == c_req

        # Boot 2 with identical iSC contents: strictly idempotent no-op!
        handled, _ = UI.maybe_apply_staged_isc_ota(UI.EspMountManager(esp), isc_source=gpt_img)
        assert handled is False

        # Verify `cleanup_isc_dir(..., write_tombstone=True)` writes a higher-Seq `Mode = 0` (`DISARMED`)
        # tombstone block that neutralizes stale APFS CoW `X1EMBOX1` blocks on disk!
        armed_before = ISC.scan_isc_best_mailbox(isc_mount / ISC.MAILBOX_FILENAME)
        assert armed_before is not None and armed_before.mode == ISC.MBOX_MODE_APPLY_OTA_ONCE
        ISC.cleanup_isc_dir(isc_mount, write_tombstone=True)
        tomb_raw = (isc_mount / ISC.MAILBOX_FILENAME).read_bytes()
        tomb_disk = _build_gpt_disk_with_fragmented_isc(
            base / "nvme_tomb.img",
            tomb_raw,
            b"",
            stale_mbox_bytes=mbox_raw,
        )
        best_after_clean = ISC.scan_isc_best_mailbox(tomb_disk)
        assert best_after_clean is not None
        assert best_after_clean.mode == ISC.MBOX_MODE_DISARMED
        assert best_after_clean.seq > armed_before.seq

        # Stage v3 and corrupt the ONLY copy of chunk 0 -> per-chunk CRC32 must reject without touching v2 ESP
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
        assert err_doc["status"] == "error" and "CRC32" in err_doc["error"]


def test_x1elog01_wraparound_and_dual_esp_efivar_bootnext():
    """Verify exact `X1ELOG01` wrap-around circular ring decoding and dual-ESP `BootNext` `PARTUUID` matching."""
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        esp = base / "esp"
        (esp / "EFI" / "UniXNU" / "Updater").mkdir(parents=True)

        # 1. Construct a wrapped 512 KiB `X1ELOG01` ring where lines wrapped past `cap = 64`
        older_tail = b"LINE-1: boot_start\nLINE-2: iokit_ready\n"
        newer_head = b"LINE-3: desktop_online\n"
        cap = len(older_tail) + len(newer_head)
        pos = len(newer_head)
        ring = bytearray(1024 * 512)
        struct.pack_into("<8sIIII", ring, 0, b"X1ELOG01", 42, pos, cap, 1)
        ring[64 : 64 + pos] = newer_head
        ring[64 + pos : 64 + cap] = older_tail

        disk_img = _build_gpt_disk_with_fragmented_isc(
            base / "log_disk.img",
            b"\x00" * ISC.BLOCK_SIZE,
            b"",
            xnu_log_ring_payload=bytes(ring),
        )
        saved_log, tail_lines = UI.export_xnu_log_to_esp(UI.EspMountManager(esp), disk_dev=str(disk_img))
        exported = saved_log.read_text(encoding="utf-8").splitlines()
        assert exported[0].startswith("# X1ELOG01 seq=42 ")
        assert exported[1:] == [
            "LINE-1: boot_start",
            "LINE-2: iokit_ready",
            "LINE-3: desktop_online",
        ]
        assert tail_lines[-1] == "LINE-3: desktop_online"

        # 2. Dual-ESP efivarfs `BootNext`: Boot0001 = USB ESP (`usb_guid`), Boot0004 = internal NVMe ESP (`nvme_guid`)
        efivars = base / "efivars"
        efivars.mkdir()
        usb_guid = uuid.UUID("11111111-2222-3333-4444-555555555555")
        nvme_guid = uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
        (efivars / f"Boot0001-{UI.EFI_GLOBAL_GUID}").write_bytes(
            _make_efivar_boot_option(1, usb_guid, "\\EFI\\UniXNU\\UniXNU.efi", "USB UniXNU")
        )
        (efivars / f"Boot0004-{UI.EFI_GLOBAL_GUID}").write_bytes(
            _make_efivar_boot_option(4, nvme_guid, "\\EFI\\UniXNU\\UniXNU.efi", "NVMe UniXNU")
        )

        chosen = UI.arm_efivar_bootnext_unixnu(
            UI.EspMountManager(esp),
            efivars_dir=efivars,
            expected_part_uuid=str(nvme_guid),
            expected_part_num=4,
        )
        assert chosen == "0004"
        bn_raw = (efivars / f"BootNext-{UI.EFI_GLOBAL_GUID}").read_bytes()
        assert struct.unpack("<IH", bn_raw) == (0x07, 0x0004)


def test_ota_release_channels_and_dev_kext_only_detection():
    """Verify default upstream repo, `stable` vs `dev` GitHub channel selection, and same-UUID kext update check."""
    assert PUB.DEFAULT_GITHUB_REPO == "sqlsec/Snapdragon-Hackintosh"
    assert REM.DEFAULT_GITHUB_REPO == "sqlsec/Snapdragon-Hackintosh"
    assert UI.DEFAULT_SOURCES["github_repo"] == "sqlsec/Snapdragon-Hackintosh"
    assert UI.DEFAULT_SOURCES["channel"] == "stable"

    releases = [
        {
            "tag_name": "v2026.12.20",
            "draft": False,
            "prerelease": False,
            "published_at": "2026-12-20T10:00:00Z",
            "assets": [{"name": "update-manifest.json", "updated_at": "2026-12-20T10:00:00Z"}],
        },
        {
            "tag_name": "dev-latest",
            "draft": False,
            "prerelease": True,
            "published_at": "2026-12-18T00:00:00Z",
            # Simulates rolling `dev-latest` re-uploaded via `gh release upload --clobber` on Dec 24
            "assets": [{"name": "update-manifest.json", "updated_at": "2026-12-24T00:30:00Z"}],
        },
        {
            "tag_name": "dev-draft",
            "draft": True,
            "prerelease": True,
            "published_at": "2026-12-25T00:00:00Z",
            "assets": [{"name": "update-manifest.json", "updated_at": "2026-12-25T00:00:00Z"}],
        },
    ]
    got_stable = REM.select_github_release_for_channel(releases, "stable")
    assert got_stable is not None and got_stable["tag_name"] == "v2026.12.20"
    got_dev = REM.select_github_release_for_channel(releases, "dev")
    assert got_dev is not None and got_dev["tag_name"] == "dev-latest"
    assert UI.select_github_release_for_channel(releases, "dev")["tag_name"] == "dev-latest"

    # Same com.apple.kernel LC_UUID (`KC_ONLY=1` kext fix on `main`/`dev`) must be flagged as an update on `dev`,
    # and once applied (`applied_and_cleaned=True` with matching `kc_sha256`), reported as up-to-date.
    same_uuid = "E0C2DE68-4B18-3A61-8EE7-CECD1CE8809B"
    dev_manifest = {
        "channel": "dev",
        "branch": "dev",
        "version": "v2026.12.24-dev",
        "commit": "9670e71",
        "kernel_uuid": same_uuid,
        "files": {"kc-x1e.macho": {"sha256": "bbb222", "size": 100}},
    }
    st_before = {"running_kernel_uuid": same_uuid, "staged_meta": None}
    assert REM.is_target_up_to_date(st_before, dev_manifest, requested_channel="dev") is False

    st_after = {
        "running_kernel_uuid": same_uuid,
        "staged_meta": {"applied_and_cleaned": True, "kernel_uuid": same_uuid, "kc_sha256": "bbb222"},
    }
    assert REM.is_target_up_to_date(st_after, dev_manifest, requested_channel="dev") is True

    dev_manifest_next = {
        **dev_manifest,
        "commit": "ccc333",
        "files": {"kc-x1e.macho": {"sha256": "ccc333", "size": 100}},
    }
    assert REM.is_target_up_to_date(st_after, dev_manifest_next, requested_channel="dev") is False


def test_qcom_battmgr_eagain_sysfs_safety():
    """Verify `read_battery_status` survives Qualcomm `qcom_battmgr` `-EAGAIN` (`BlockingIOError`) without `TypeError`."""
    import errno
    import os as _os

    with tempfile.TemporaryDirectory() as td:
        ps = Path(td) / "power_supply"
        bat = ps / "qcom-battmgr-bat"
        ac = ps / "qcom-battmgr-ac"
        bat.mkdir(parents=True)
        ac.mkdir(parents=True)
        (bat / "type").write_text("Battery\n", encoding="utf-8")
        (bat / "capacity").write_text("80\n", encoding="utf-8")
        (bat / "status").write_text("Charging\n", encoding="utf-8")
        (ac / "type").write_text("Mains\n", encoding="utf-8")
        (ac / "online").write_text("1\n", encoding="utf-8")

        assert UI.read_battery_status(ps) == (80, True)

        orig_read = _os.read

        def _eagain_read(fd: int, n: int) -> bytes:
            raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")

        _os.read = _eagain_read
        try:
            assert UI.read_battery_status(ps) == (None, False)
        finally:
            _os.read = orig_read


def test_public_github_allowlist_and_four_security_gates():
    """Offline regression tests covering all 4 pre-merge requirements from Issue #80:
    1. Public GitHub Releases allowlist blocks proprietary/firmware blobs (`kc-x1e.macho`, `.gpuaddon`, `.adt`, `.trustcache`, `updater-initramfs.img`).
    2. RFC 8032 Ed25519 signing + verification + strictly monotonic `release_seq` anti-rollback.
    3. 2-strike `X1EHLTH1` boot-health guard + `confirm-boot` (`Mode=3 CONFIRM_HEALTHY`).
    4. Preserve local `.gpuaddon` by default & require explicit confirmation before overwriting.
    """
    SIGN = UI.SIGN_MOD

    # 1. RFC 8032 Section 7.1 Test Vector 1 (empty message)
    seed1 = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
    pub1 = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
    sig1 = bytes.fromhex(
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
    )
    assert SIGN.ed25519_public_from_seed(seed1) == pub1
    assert SIGN.ed25519_sign(seed1, b"") == sig1
    assert SIGN.ed25519_verify(pub1, b"", sig1) is True
    assert SIGN.ed25519_verify(pub1, b"x", sig1) is False

    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        esp = base / "esp"
        isc_mount = base / "iSCPreboot"
        isc_mount.mkdir(parents=True)
        upd_dir = esp / "EFI" / "UniXNU" / "Updater"
        upd_dir.mkdir(parents=True)

        efi_v1, cfg_v1 = TU.populate_build_tree(base / "h1", tag=b"v1", with_addon=True)
        assert (
            TU.MOD.main(
                [
                    "esp", "--esp", str(esp), "--efi-dir", str(efi_v1), "--config", str(cfg_v1),
                    "--machine-env", str(base / "none.env"), "--backup-dir", str(base / "bkp"),
                    "--no-bootnext", "--execute",
                ]
            )
            == 0
        )
        ux = esp / "EFI" / "UniXNU"
        v1_kc_sha = TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho")
        v1_addon_sha = TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho.gpuaddon")

        priv_key = base / "owner.key.json"
        pub_key = upd_dir / "trusted_pubkeys.json"
        SIGN.generate_keypair(priv_key, pub_key)

        # Gate A: Public GitHub allowlist must exclude kc-x1e.macho, .gpuaddon, .adt, .trustcache, updater-*
        pub_out = base / "public_gh"
        PUB.pack_ota_bundle(
            pub_out,
            efi_dir=efi_v1,
            kc_dir=efi_v1,
            config_path=cfg_v1,
            profile="legacy",
            version_tag="v2026.12.31-oss",
            include_local_sidecars=False,
            public_opensource_only=True,
            sign_key=priv_key,
            release_seq=10,
        )
        packed_names = {p.name for p in pub_out.iterdir() if p.is_file()}
        assert packed_names.issubset(PUB.PUBLIC_GITHUB_ALLOWLIST)
        assert "kc-x1e.macho" not in packed_names
        assert "kc-x1e.macho.gpuaddon" not in packed_names
        for forbidden in ("kc-x1e.macho", "kc-x1e.macho.gpuaddon", "kc-x1e.macho.adt", "updater-initramfs.img"):
            try:
                PUB.validate_public_github_assets([forbidden])
                raise AssertionError(f"must reject {forbidden}")
            except PUB.UPDATE_MOD.UpdateError:
                pass

        # Gate B: Unsigned OTA staged on iSC MUST be rejected before touching ESP!
        efi_v2, cfg_v2 = TU.populate_build_tree(base / "h2", tag=b"v2", with_addon=True)
        ota_unsigned = base / "ota_unsigned"
        PUB.pack_ota_bundle(
            ota_unsigned,
            efi_dir=efi_v2,
            kc_dir=efi_v2,
            config_path=cfg_v2,
            profile="legacy",
            version_tag="v2-unsigned",
            include_local_sidecars=False,
            sign_key=None,
            release_seq=200,
        )
        ISC.stage_ota_tar_to_isc_dir(isc_mount, ISC.pack_ota_release_dir_to_tar(ota_unsigned))
        img_unsigned = _build_gpt_disk_with_fragmented_isc(
            base / "disk_unsigned.img",
            (isc_mount / ISC.MAILBOX_FILENAME).read_bytes(),
            (isc_mount / ISC.PAYLOAD_CHUNKS_FILENAME).read_bytes(),
        )
        handled, rec = UI.maybe_apply_staged_isc_ota(UI.EspMountManager(esp), isc_source=img_unsigned)
        assert handled is True and rec is not None and rec["status"] == "error"
        assert "unsigned" in rec["error"].lower() or "missing" in rec["error"].lower()
        assert TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho") == v1_kc_sha

        # Gate C: Signed v2 (release_seq=200) succeeds, then signed downgrade (release_seq=150) is REJECTED!
        ota_signed_200 = base / "ota_200"
        PUB.pack_ota_bundle(
            ota_signed_200,
            efi_dir=efi_v2,
            kc_dir=efi_v2,
            config_path=cfg_v2,
            profile="legacy",
            version_tag="v2-signed",
            include_local_sidecars=False,
            sign_key=priv_key,
            release_seq=200,
        )
        ISC.stage_ota_tar_to_isc_dir(isc_mount, ISC.pack_ota_release_dir_to_tar(ota_signed_200))
        img_200 = _build_gpt_disk_with_fragmented_isc(
            base / "disk_200.img",
            (isc_mount / ISC.MAILBOX_FILENAME).read_bytes(),
            (isc_mount / ISC.PAYLOAD_CHUNKS_FILENAME).read_bytes(),
        )
        handled, rec = UI.maybe_apply_staged_isc_ota(UI.EspMountManager(esp), isc_source=img_200)
        assert handled is True and rec is not None and rec["status"] == "ok"
        v2_kc_sha = TU.MOD.sha256_file(efi_v2 / "kc-x1e.macho")
        assert TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho") == v2_kc_sha
        assert TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho.gpuaddon") == v1_addon_sha

        # Downgrade attempt with valid signature but lower release_seq=150 MUST fail anti-rollback!
        ota_old_150 = base / "ota_150"
        PUB.pack_ota_bundle(
            ota_old_150,
            efi_dir=efi_v1,
            kc_dir=efi_v1,
            config_path=cfg_v1,
            profile="legacy",
            version_tag="v1-downgrade",
            include_local_sidecars=False,
            sign_key=priv_key,
            release_seq=150,
        )
        ISC.stage_ota_tar_to_isc_dir(isc_mount, ISC.pack_ota_release_dir_to_tar(ota_old_150))
        img_150 = _build_gpt_disk_with_fragmented_isc(
            base / "disk_150.img",
            (isc_mount / ISC.MAILBOX_FILENAME).read_bytes(),
            (isc_mount / ISC.PAYLOAD_CHUNKS_FILENAME).read_bytes(),
        )
        handled, rec = UI.maybe_apply_staged_isc_ota(UI.EspMountManager(esp), isc_source=img_150)
        assert handled is True and rec is not None and rec["status"] == "error"
        assert "anti-rollback" in rec["error"].lower()
        assert TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho") == v2_kc_sha

        # Gate D: `confirm-boot` writes Mode=3 (CONFIRM_HEALTHY) matching pending boot_health request_id
        health, _ = ISC.read_boot_health_state(upd_dir)
        assert health is not None and health.state == ISC.HEALTH_STATE_PENDING and health.remaining_attempts == 2
        cmbox = ISC.stage_confirm_healthy_to_isc_dir(isc_mount, request_id=health.pending_request_id)
        assert cmbox.mode == ISC.MBOX_MODE_CONFIRM_HEALTHY
        assert cmbox.request_id == health.pending_request_id

        # Gate E: Bundle with modified `.gpuaddon` MUST be refused unless explicitly confirmed!
        ota_addon = base / "ota_addon"
        PUB.pack_ota_bundle(
            ota_addon,
            efi_dir=efi_v2,
            kc_dir=efi_v2,
            config_path=cfg_v2,
            profile="legacy",
            version_tag="v2-addon",
            include_local_sidecars=False,
            include_gpuaddon=True,
            sign_key=priv_key,
            release_seq=300,
        )
        assert REM.main(["update", "--from-ota-dir", str(ota_addon), "--isc-mount", str(isc_mount)]) == 1
        assert (
            REM.main(
                [
                    "update",
                    "--from-ota-dir",
                    str(ota_addon),
                    "--allow-gpuaddon-overwrite",
                    "--isc-mount",
                    str(isc_mount),
                ]
            )
            == 0
        )


if __name__ == "__main__":
    test_url_allowlist_and_static_hygiene()
    test_wifi_recovery_online_pull_persistent_backup_and_rollback()
    test_macos_online_closed_loop_isc_crc32_tombstone_and_dual_slots()
    test_x1elog01_wraparound_and_dual_esp_efivar_bootnext()
    test_ota_release_channels_and_dev_kext_only_detection()
    test_qcom_battmgr_eagain_sysfs_safety()
    test_public_github_allowlist_and_four_security_gates()
    print("test_wifi_updater: PASS")
