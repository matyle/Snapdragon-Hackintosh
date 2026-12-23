#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Unit, Ed25519 RFC 8032, local-HTTP OTA, and closed-loop iSC mailbox tests for tools/wifi-updater/."""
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


def test_ed25519_rfc8032_vectors_and_tamper_rejection():
    """Verify pure-Python Ed25519 against official RFC 8032 Section 7.1 Test Vectors 1 & 2."""
    # RFC 8032 Test 1 (empty message)
    sk1 = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
    pk1 = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
    sig1 = bytes.fromhex(
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
    )
    assert ISC.ed25519_public_from_seed(sk1) == pk1
    assert ISC.ed25519_sign(sk1, b"") == sig1
    assert ISC.ed25519_verify(pk1, b"", sig1)
    assert not ISC.ed25519_verify(pk1, b"x", sig1)

    # RFC 8032 Test 2 (1-byte 0x72)
    sk2 = bytes.fromhex("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb")
    pk2 = bytes.fromhex("3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c")
    sig2 = bytes.fromhex(
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
        "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"
    )
    assert ISC.ed25519_public_from_seed(sk2) == pk2
    assert ISC.ed25519_sign(sk2, b"\x72") == sig2
    assert ISC.ed25519_verify(pk2, b"\x72", sig2)

    # Manifest sign + tamper checks
    manifest_raw = b'{"version":"v1"}\n'
    sig_doc = ISC.sign_manifest_bytes(manifest_raw, sk1)
    ISC.verify_manifest_signature(manifest_raw, sig_doc, pk1)
    for bad_fn in (
        lambda: ISC.verify_manifest_signature(b'{"version":"v2"}\n', sig_doc, pk1),
        lambda: ISC.verify_manifest_signature(manifest_raw, sig_doc, pk2),
        lambda: ISC.verify_manifest_signature(manifest_raw, {**sig_doc, "sig": "00" * 64}, pk1),
    ):
        try:
            bad_fn()
            raise AssertionError("expected IscOtaError on tampered signature")
        except ISC.IscOtaError:
            pass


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
    # Reverse & interleave with fake APFS metadata blocks to prove fragmentation immunity!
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


def test_public_ota_pack_and_on_device_pull_preserving_local_identity():
    """Simulate interactive Wi-Fi OTA flow over HTTP."""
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
        finally:
            httpd.shutdown()
            httpd.server_close()


def test_closed_loop_isc_mailbox_ota_with_ed25519_owner_lock():
    """End-to-end simulation of closed-loop in-macOS / SSH remote OTA:
    1. Generate owner Ed25519 keypair and pin `owner_ed25519.pub` on ESP.
    2. Stage signed v2 OTA via `remote_ota.py stage --execute` into simulated `/Volumes/iSCBase`.
    3. Scatter chunks out-of-order inside a GPT disk image (`Apple_APFS_ISC`) alongside a stale old mailbox.
    4. Run `x1e_updater_ui.py --esp ... --isc-image ... --auto-only` -> verifies signature + SHA-256 + DarwinBoot,
       atomically updates ESP to v2, rotates v1 to `Payloads.prev`, preserves `.adt`/`.trustcache`, writes
       `last_applied_ota.json` & `last_mailbox.bin`, and is strictly idempotent on re-run.
    5. Verify unsigned v3 OTA is rejected cleanly when `owner_ed25519.pub` is pinned, leaving v2 ESP untouched!
    """
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        esp = base / "esp"
        isc_mount = base / "Volumes_iSCBase"
        isc_mount.mkdir(parents=True)

        key_p, pub_p = PUB.generate_owner_keypair(base / "owner_ed25519")
        _, wrong_pub_p = PUB.generate_owner_keypair(base / "other_ed25519")
        assert wrong_pub_p.is_file()

        efi_v1, cfg_v1 = TU.populate_build_tree(base / "host_v1", tag=b"v1", with_addon=True)
        upd_dir = esp / "EFI" / "UniXNU" / "Updater"
        upd_dir.mkdir(parents=True)
        (upd_dir / "vmlinuz").write_bytes(b"MZ-stub")
        (upd_dir / "initramfs.img").write_bytes(b"initrd-stub")
        (upd_dir / "x1e80100-lenovo-yoga-slim7x.dtb").write_bytes(b"dtb-stub")
        (upd_dir / "owner_ed25519.pub").write_bytes(pub_p.read_bytes())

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

        # First arm an older boot-once mailbox so we can prove highest-seq wins over stale APFS blocks
        assert REM.main(["boot-once", "macos-prev", "--isc-mount", str(isc_mount), "--execute"]) == 0
        stale_mbox_raw = (isc_mount / ISC.MAILBOX_FILENAME).read_bytes()

        # Stage signed v2 build via `remote_ota.py stage --from-local-build --sign-key ... --execute`
        efi_v2, cfg_v2 = TU.populate_build_tree(base / "host_v2", tag=b"v2", with_addon=True)
        assert (
            REM.main(
                [
                    "stage",
                    "--from-local-build",
                    "--efi-dir",
                    str(efi_v2),
                    "--kc-dir",
                    str(efi_v2),
                    "--config",
                    str(cfg_v2),
                    "--version",
                    "v2026.12.23-signed",
                    "--sign-key",
                    str(key_p),
                    "--verify-pubkey",
                    str(pub_p),
                    "--isc-mount",
                    str(isc_mount),
                    "--execute",
                ]
            )
            == 0
        )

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
        assert applied_doc["signature_verified"] is True
        assert applied_doc["version"] == "v2026.12.23-signed"
        c_seq, c_req = ISC.unpack_consumed_state((upd_dir / "last_mailbox.bin").read_bytes())
        assert c_seq == applied_doc["last_seq"]
        assert c_req.hex() == applied_doc["last_request_id"]

        # Boot 2 with identical iSC contents: strictly idempotent no-op!
        handled, _ = UI.maybe_apply_staged_isc_ota(UI.EspMountManager(esp), isc_source=gpt_img)
        assert handled is False

        # Stage UNSIGNED v3 bundle -> must be rejected by ESP's pinned `owner_ed25519.pub`!
        efi_v3, cfg_v3 = TU.populate_build_tree(base / "host_v3", tag=b"v3", with_addon=True)
        assert (
            REM.main(
                [
                    "stage",
                    "--from-local-build",
                    "--efi-dir",
                    str(efi_v3),
                    "--kc-dir",
                    str(efi_v3),
                    "--config",
                    str(cfg_v3),
                    "--version",
                    "v2026.12.23-unsigned",
                    "--isc-mount",
                    str(isc_mount),
                    "--execute",
                ]
            )
            == 0
        )
        bad_gpt = _build_gpt_disk_with_fragmented_isc(
            base / "nvme_unsigned.img",
            (isc_mount / ISC.MAILBOX_FILENAME).read_bytes(),
            (isc_mount / ISC.PAYLOAD_CHUNKS_FILENAME).read_bytes(),
        )
        rc_bad = UI.main(["--esp", str(esp), "--isc-image", str(bad_gpt), "--auto-only"])
        assert rc_bad == 2
        # ESP must remain cleanly on v2!
        assert TU.MOD.sha256_file(ux / "Payloads/kc-x1e.macho") == v2_kc_sha
        err_doc = json.loads((upd_dir / "last_applied_ota.json").read_text(encoding="utf-8"))
        assert err_doc["status"] == "error" and "owner_ed25519.pub" in err_doc["error"]


if __name__ == "__main__":
    test_ed25519_rfc8032_vectors_and_tamper_rejection()
    test_public_ota_pack_and_on_device_pull_preserving_local_identity()
    test_closed_loop_isc_mailbox_ota_with_ed25519_owner_lock()
    print("test_wifi_updater: PASS")
