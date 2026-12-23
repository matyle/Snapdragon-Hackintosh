#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Host unit and FAT32 integration tests for tools/update.py."""
from __future__ import annotations

import importlib.util
import os
import platform
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("x1e_update", ROOT / "tools" / "update.py")
assert SPEC is not None and SPEC.loader is not None
MOD = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MOD
SPEC.loader.exec_module(MOD)


def make_arm64_pe(tag: bytes = b"v1") -> bytes:
    """Build a minimal valid ARM64 PE32+ image header."""
    buf = bytearray(256)
    buf[0:2] = b"MZ"
    pe_off = 0x40
    struct.pack_into("<I", buf, 0x3C, pe_off)
    buf[pe_off : pe_off + 4] = b"PE\x00\x00"
    # COFF header: Machine=0xAA64, NumberOfSections=1, SizeOfOptionalHeader=0x70
    struct.pack_into("<HHIIIHH", buf, pe_off + 4, 0xAA64, 1, 0, 0, 0, 0x70, 0x0202)
    # Optional header magic: PE32+ (0x20B)
    struct.pack_into("<H", buf, pe_off + 24, 0x20B)
    buf[-len(tag) :] = tag
    return bytes(buf)


def make_kc_fileset(tag: bytes = b"kernel-v1", cpusubtype: int = 0x80000002, kernel_sub: int | None = None) -> bytes:
    """Build a minimal DarwinBoot-validatable ARM64e MH_FILESET with com.apple.kernel."""
    if kernel_sub is None:
        kernel_sub = cpusubtype
    buf = bytearray(8192)
    # Top-level MH_FILESET (filetype=12), 2 load commands: LC_SEGMENT_64 + LC_FILESET_ENTRY
    seg_cmd_size = 72
    entry_name = b"com.apple.kernel\x00"
    entry_str_off = 32
    entry_cmd_size = (entry_str_off + len(entry_name) + 7) & ~7
    sizeofcmds = seg_cmd_size + entry_cmd_size

    struct.pack_into(
        "<8I",
        buf,
        0,
        0xFEEDFACF,
        0x0100000C,
        cpusubtype,
        12,  # MH_FILESET
        2,
        sizeofcmds,
        0,
        0,
    )
    # Command 1: LC_SEGMENT_64 (0x19) covering 0..8192 at VA 0xFFFFFE0007004000
    base_va = 0xFFFFFE0007004000
    struct.pack_into("<II16s4QiiII", buf, 32, 0x19, seg_cmd_size, b"__TEXT", base_va, 8192, 0, 8192, 7, 5, 0, 0)
    # Command 2: LC_FILESET_ENTRY (0x80000035) pointing to embedded MH_EXECUTE at fileoff 4096
    e_off = 32 + seg_cmd_size
    struct.pack_into("<IIQQII", buf, e_off, 0x80000035, entry_cmd_size, base_va + 4096, 4096, entry_str_off, 0)
    buf[e_off + entry_str_off : e_off + entry_str_off + len(entry_name)] = entry_name

    # Embedded com.apple.kernel MH_EXECUTE (filetype=2) at offset 4096
    struct.pack_into("<8I", buf, 4096, 0xFEEDFACF, 0x0100000C, kernel_sub, 2, 0, 0, 0x80000000, 0)
    buf[4200 : 4200 + len(tag)] = tag
    return bytes(buf)


def encode_adt_node(name: str, props: dict[str, bytes], children: list[bytes] | None = None) -> bytes:
    all_props = {"name": name.encode("ascii") + b"\x00", **props}
    children = children or []
    out = bytearray(struct.pack("<II", len(all_props), len(children)))
    for k, val in all_props.items():
        raw_k = k.encode("ascii")[:31].ljust(32, b"\x00")
        out += struct.pack("<32sI", raw_k, len(val))
        out += val
        pad = (-len(val)) % 4
        if pad:
            out += b"\x00" * pad
    for ch in children:
        out += ch
    return bytes(out)


def make_adt(
    *,
    with_addon: bool = True,
    root_uuid: str = "11111111-2222-3333-4444-555555555555",
    boot_uuid: str = "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE",
) -> bytes:
    mmap_props = {"TrustCache": bytes(16)}
    if with_addon:
        mmap_props["GpuAddon"] = bytes(16)
    mmap_node = encode_adt_node("memory-map", mmap_props)
    root_matching = (
        f"<dict><key>IOProviderClass</key><string>IOMedia</string>"
        f"<key>IOPropertyMatch</key><dict><key>UUID</key><string>{root_uuid}</string></dict></dict>\x00"
    ).encode("utf-8")
    chosen_node = encode_adt_node(
        "chosen",
        {
            "boot-manifest-hash": b"\x42" * 48,
            "boot-uuid": boot_uuid.encode("ascii") + b"\x00",
            "root-matching": root_matching,
        },
        [mmap_node],
    )
    return encode_adt_node("device-tree", {"model": b"Mac17,11\x00"}, [chosen_node])


def make_gpuaddon(payload: bytes = b"wifi-bt-fw") -> bytes:
    total = 24 + len(payload)
    return b"NGPUADD2" + struct.pack("<QQ", 1, total) + payload


def make_trustcache(hashes: list[bytes] | None = None) -> bytes:
    if hashes is None:
        hashes = [bytes([i]) * 20 for i in (1, 2, 3)]
    mod = bytearray(struct.pack("<I16sI", 2, b"\xaa" * 16, len(hashes)))
    for h in hashes:
        assert len(h) == 20
        mod += h + struct.pack("<I", 0)
    return struct.pack("<II", 1, 8) + bytes(mod)


def populate_build_tree(base: Path, *, tag: bytes = b"v1", with_addon: bool = True) -> tuple[Path, Path]:
    efi_dir = base / "build" / "efi"
    efi_dir.mkdir(parents=True, exist_ok=True)
    (efi_dir / "UniXNU.efi").write_bytes(make_arm64_pe(b"loader-" + tag))
    (efi_dir / "DarwinBoot.efi").write_bytes(make_arm64_pe(b"driver-" + tag))
    (efi_dir / "kc-x1e.macho").write_bytes(make_kc_fileset(b"kc-" + tag))
    (efi_dir / "kc-x1e.macho.adt").write_bytes(make_adt(with_addon=with_addon))
    (efi_dir / "kc-x1e.macho.trustcache").write_bytes(make_trustcache())
    addon_p = efi_dir / "kc-x1e.macho.gpuaddon"
    if with_addon:
        addon_p.write_bytes(make_gpuaddon(b"fw-" + tag))
    else:
        addon_p.unlink(missing_ok=True)
    cfg = base / "config" / "unixnu.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "config" / "unixnu.toml", cfg)
    return efi_dir, cfg


def test_preflight_validators():
    # 1. PE32+ check
    MOD.verify_pe_arm64(make_arm64_pe(), "UniXNU.efi")
    bad_pe = bytearray(make_arm64_pe())
    struct.pack_into("<H", bad_pe, 0x44, 0x8664)  # x86_64 instead of ARM64
    try:
        MOD.verify_pe_arm64(bytes(bad_pe), "UniXNU.efi")
        raise AssertionError("expected x86_64 PE rejection")
    except MOD.UpdateError:
        pass

    # 2. MH_FILESET kernel check
    MOD.verify_kc_fileset(make_kc_fileset())
    try:
        MOD.verify_kc_fileset(make_kc_fileset(cpusubtype=0x80000002, kernel_sub=0))
        raise AssertionError("expected cpusubtype mismatch rejection")
    except MOD.UpdateError:
        pass

    # 3. ADT <-> GpuAddon DarwinBoot coherence check
    MOD.verify_adt_and_addon(make_adt(with_addon=True), make_gpuaddon())
    MOD.verify_adt_and_addon(make_adt(with_addon=False), None)
    for adt_flag, addon_val in ((True, None), (False, make_gpuaddon())):
        try:
            MOD.verify_adt_and_addon(make_adt(with_addon=adt_flag), addon_val)
            raise AssertionError("expected ADT/GpuAddon mismatch rejection")
        except MOD.UpdateError as err:
            assert "EFI_COMPROMISED_DATA" in str(err)

    # 4. machine.env UUID mismatch check must reject WITHOUT leaking secret UUID strings!
    secret_env_uuid = "DEADBEEF-CAFE-BABE-1234-56789ABCDEF0"
    secret_adt_uuid = "99999999-8888-7777-6666-555555555555"
    try:
        MOD.verify_adt_and_addon(
            make_adt(with_addon=False, root_uuid=secret_adt_uuid),
            None,
            machine_env={"X1E_ROOT_UUID": secret_env_uuid},
        )
        raise AssertionError("expected X1E_ROOT_UUID mismatch rejection")
    except MOD.UpdateError as err:
        msg = str(err)
        assert secret_env_uuid not in msg and secret_adt_uuid not in msg

    # 5. TrustCache strictly-sorted CDHash check
    assert MOD.verify_trustcache_bundle(make_trustcache()) == (1, 3)
    try:
        MOD.verify_trustcache_bundle(make_trustcache([b"\x05" * 20, b"\x02" * 20]))
        raise AssertionError("expected unsorted TrustCache rejection")
    except MOD.UpdateError:
        pass


def test_esp_readonly_delta_rotation_and_rollback():
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        esp = base / "esp"
        (esp / "EFI" / "Microsoft").mkdir(parents=True)
        ms_marker = esp / "EFI" / "Microsoft" / "bootmgfw.efi"
        ms_marker.write_bytes(b"windows-bootloader-untouched")

        efi_dir, cfg_path = populate_build_tree(base, tag=b"v1", with_addon=True)
        env_path = base / "config" / "machine.env"
        env_path.write_text(
            "X1E_ROOT_UUID=11111111-2222-3333-4444-555555555555\n"
            "X1E_BOOT_UUID=AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE\n",
            encoding="utf-8",
        )
        bkp_dir = base / "backups"

        common = [
            "esp",
            "--esp",
            str(esp),
            "--efi-dir",
            str(efi_dir),
            "--config",
            str(cfg_path),
            "--machine-env",
            str(env_path),
            "--backup-dir",
            str(bkp_dir),
            "--no-bootnext",
        ]

        # 1. Default invocation MUST be read-only (zero files created on ESP or backup dir).
        assert MOD.main(common) == 0
        assert not (esp / "EFI" / "UniXNU").exists()
        assert not bkp_dir.exists()

        # 2. First `--execute` installs v1; no `Payloads.prev` or `macos-prev` yet.
        assert MOD.main([*common, "--execute"]) == 0
        ux = esp / "EFI" / "UniXNU"
        assert (ux / "UniXNU.efi").is_file()
        assert (ux / "Drivers" / "DarwinBoot.efi").is_file()
        assert (ux / "Payloads" / "kc-x1e.macho").is_file()
        assert (ux / "Payloads" / "kc-x1e.macho.gpuaddon").is_file()
        assert not (ux / "Payloads.prev").exists()
        toml_v1 = (ux / "unixnu.toml").read_text(encoding="utf-8")
        assert f'id = "{MOD.PREV_ENTRY_ID}"' not in toml_v1
        v1_kc_sha = MOD.sha256_file(ux / "Payloads" / "kc-x1e.macho")

        # 3. User customizes `[boot]` timeout & default on ESP; re-running unchanged is a no-op!
        customized = toml_v1.replace("timeout = 8", "timeout = 3").replace(
            'default = "macos"', 'default = "macos-dp"'
        )
        (ux / "unixnu.toml").write_text(customized, encoding="utf-8")
        backups_before = list(bkp_dir.iterdir())
        assert MOD.main([*common, "--execute"]) == 0
        assert list(bkp_dir.iterdir()) == backups_before  # no redundant backup when unchanged!

        # 4. Incremental kernel-only update (v2): only `kc-x1e.macho` changes!
        (efi_dir / "kc-x1e.macho").write_bytes(make_kc_fileset(b"kc-v2"))
        v2_kc_sha = MOD.sha256_file(efi_dir / "kc-x1e.macho")
        assert v2_kc_sha != v1_kc_sha
        assert MOD.main([*common, "--execute"]) == 0

        # Verify v1 kernel set rotated to `Payloads.prev/`, loader did NOT create unnecessary `.prev.efi`,
        # user's `timeout = 3` / `default = "macos-dp"` were preserved, and `macos-prev` entry was added!
        assert MOD.sha256_file(ux / "Payloads" / "kc-x1e.macho") == v2_kc_sha
        assert MOD.sha256_file(ux / "Payloads.prev" / "kc-x1e.macho") == v1_kc_sha
        assert MOD.coherent_kernel_set_exists(ux / "Payloads.prev")
        assert not (ux / "UniXNU.prev.efi").exists()
        toml_v2 = (ux / "unixnu.toml").read_text(encoding="utf-8")
        assert "timeout = 3" in toml_v2
        assert 'default = "macos-dp"' in toml_v2
        assert f'id = "{MOD.PREV_ENTRY_ID}"' in toml_v2
        assert f'path = "{MOD.PREV_KERNEL_REL}"' in toml_v2
        assert MOD.BOOTARGS_MOD.check_file(ux / "unixnu.toml")[2] == []

        # 5. Update to v3 WITHOUT `.gpuaddon`, then v4: verify stale `.gpuaddon` is cleaned from Payloads.prev!
        populate_build_tree(base, tag=b"v3", with_addon=False)
        assert MOD.main([*common, "--execute"]) == 0
        assert not (ux / "Payloads" / "kc-x1e.macho.gpuaddon").exists()
        assert (ux / "Payloads.prev" / "kc-x1e.macho.gpuaddon").is_file()  # v2 still had addon
        v3_kc_sha = MOD.sha256_file(ux / "Payloads" / "kc-x1e.macho")

        populate_build_tree(base, tag=b"v4", with_addon=False)
        assert MOD.main([*common, "--execute"]) == 0
        assert MOD.sha256_file(ux / "Payloads.prev" / "kc-x1e.macho") == v3_kc_sha
        # Stale `.gpuaddon` MUST be gone from `Payloads.prev` so v3 ADT (no GpuAddon slot) stays coherent!
        assert not (ux / "Payloads.prev" / "kc-x1e.macho.gpuaddon").exists()
        assert MOD.coherent_kernel_set_exists(ux / "Payloads.prev")

        # 6. Rollback read-only preview leaves v4 intact; `--execute` restores v3 from on-ESP `.prev`!
        v4_kc_sha = MOD.sha256_file(ux / "Payloads" / "kc-x1e.macho")
        assert MOD.main(["rollback", "esp", "--esp", str(esp), "--config", str(cfg_path), "--no-bootnext"]) == 0
        assert MOD.sha256_file(ux / "Payloads" / "kc-x1e.macho") == v4_kc_sha

        assert (
            MOD.main(
                ["rollback", "esp", "--esp", str(esp), "--config", str(cfg_path), "--no-bootnext", "--execute"]
            )
            == 0
        )
        assert MOD.sha256_file(ux / "Payloads" / "kc-x1e.macho") == v3_kc_sha

        # 6b. Explicit `--from-backup` rollback restores an earlier snapshot (v1, recorded before v2 update)
        all_snapshots = sorted(bkp_dir.iterdir())
        assert len(all_snapshots) == 4  # initial empty, before-v2 (holds v1), before-v3 (holds v2), before-v4 (holds v3)
        snap_holding_v1 = all_snapshots[1]
        assert (
            MOD.main(
                [
                    "rollback",
                    "esp",
                    "--esp",
                    str(esp),
                    "--from-backup",
                    str(snap_holding_v1),
                    "--no-bootnext",
                    "--execute",
                ]
            )
            == 0
        )
        assert MOD.sha256_file(ux / "Payloads" / "kc-x1e.macho") == v1_kc_sha
        assert (ux / "Payloads" / "kc-x1e.macho.gpuaddon").is_file()

        # 7. Non-UniXNU ESP directories (Windows Boot Manager) remained 100% untouched.
        assert ms_marker.read_bytes() == b"windows-bootloader-untouched"


def test_macos_userland_update_and_rollback():
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        fake_repo = base / "repo"
        mac_root = base / "mac_root"
        # Pre-populate XnuCpuMetal.bundle on target to prove coexistence is preserved.
        cpu_bundle = mac_root / "Library" / "GPUBundles" / "XnuCpuMetal.bundle"
        cpu_bundle.mkdir(parents=True)
        (cpu_bundle / "XnuCpuMetal").write_bytes(b"stock-cpu-metal-untouched")

        # Build synthetic userland v1 in fake_repo (skip codesign with run_codesign=False for synthetic bytes).
        nm_v1 = fake_repo / "build" / "stage4-native-metal" / "NativeAdrenoMetalV2.bundle" / "Contents" / "MacOS"
        nm_v1.mkdir(parents=True)
        (nm_v1 / "NativeAdrenoMetalV2").write_bytes(b"metal-binary-v1")
        bt_v1 = fake_repo / "build" / "stage5-bt"
        bt_v1.mkdir(parents=True)
        (bt_v1 / "x1e-bluetool").write_bytes(b"bluetool-v1")
        plist_v1 = fake_repo / "tools" / "stage5-bt"
        plist_v1.mkdir(parents=True)
        (plist_v1 / "org.x1e.bluetool.plist").write_text("<plist>v1</plist>\n", encoding="utf-8")

        # Read-only preview writes nothing.
        assert (
            MOD.update_macos_local(
                mac_root, repo_root=fake_repo, selected=None, execute=False, run_codesign=False
            )
            is None
        )
        assert not (mac_root / "Library" / "GPUBundles" / "NativeAdrenoMetalV2.bundle").exists()

        # Execute v1 install.
        bkp1 = MOD.update_macos_local(
            mac_root, repo_root=fake_repo, selected=None, execute=True, run_codesign=False
        )
        assert bkp1 is not None and (bkp1 / "MANIFEST.json").is_file()
        installed_nm = (
            mac_root
            / "Library"
            / "GPUBundles"
            / "NativeAdrenoMetalV2.bundle"
            / "Contents"
            / "MacOS"
            / "NativeAdrenoMetalV2"
        )
        assert installed_nm.read_bytes() == b"metal-binary-v1"
        assert (mac_root / "Library" / "GPUBundles" / "NativeAdrenoMetal.publish").is_file()

        # Re-running unchanged is a no-op.
        assert (
            MOD.update_macos_local(
                mac_root, repo_root=fake_repo, selected=None, execute=True, run_codesign=False
            )
            is None
        )

        # Update NativeAdrenoMetalV2 to v2 while bluetool stays v1.
        (nm_v1 / "NativeAdrenoMetalV2").write_bytes(b"metal-binary-v2")
        bkp2 = MOD.update_macos_local(
            mac_root, repo_root=fake_repo, selected=None, execute=True, run_codesign=False
        )
        assert bkp2 is not None and bkp2 != bkp1
        assert installed_nm.read_bytes() == b"metal-binary-v2"

        # Rollback restores v1 NativeAdrenoMetalV2 while keeping XnuCpuMetal.bundle intact!
        MOD.rollback_macos_local(mac_root, from_backup=None, execute=False, run_codesign=False)
        assert installed_nm.read_bytes() == b"metal-binary-v2"  # preview is read-only
        MOD.rollback_macos_local(mac_root, from_backup=None, execute=True, run_codesign=False)
        assert installed_nm.read_bytes() == b"metal-binary-v1"
        assert (cpu_bundle / "XnuCpuMetal").read_bytes() == b"stock-cpu-metal-untouched"


def test_interrupted_kc_adt_update_and_retry():
    """Simulate KC written + ADT replacement failing mid-update:
    1) On first interruption, `unixnu.toml` already exposes `macos-prev` and `Payloads.prev` holds pure v1;
    2) Retrying v2 reuses verified `Payloads.prev` (v1) instead of overwriting `.prev` with mixed v2-KC + v1-ADT;
    3) Rolling back directly from an interrupted state also restores pure v2 cleanly.
    """
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        esp = base / "esp"
        esp.mkdir()
        bkp_dir = base / "backups"
        efi_dir, cfg_path = populate_build_tree(base, tag=b"v1", with_addon=True)
        env_path = base / "config" / "machine.env"
        env_path.write_text(
            "X1E_ROOT_UUID=11111111-2222-3333-4444-555555555555\n"
            "X1E_BOOT_UUID=AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE\n",
            encoding="utf-8",
        )
        common = [
            "esp",
            "--esp",
            str(esp),
            "--efi-dir",
            str(efi_dir),
            "--config",
            str(cfg_path),
            "--machine-env",
            str(env_path),
            "--backup-dir",
            str(bkp_dir),
            "--no-bootnext",
        ]
        assert MOD.main([*common, "--execute"]) == 0
        ux = esp / "EFI" / "UniXNU"
        v1_snap = MOD._snapshot_kernel_dir(ux / "Payloads")

        # Prepare full v2 bundle where KC, ADT, and GpuAddon all change.
        (efi_dir / "kc-x1e.macho").write_bytes(make_kc_fileset(b"kc-v2-new"))
        (efi_dir / "kc-x1e.macho.adt").write_bytes(
            make_adt(
                with_addon=True,
                root_uuid="11111111-2222-3333-4444-555555555555",
                boot_uuid="AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE",
            )
            + b""  # mutate model property slightly via valid ADT node
        )
        # Build a distinct valid v2 ADT by adding a benign property on chosen
        v2_adt = MOD.parse_adt_node((efi_dir / "kc-x1e.macho.adt").read_bytes(), 0)[0]
        assert v2_adt is not None
        (efi_dir / "kc-x1e.macho.adt").write_bytes(
            encode_adt_node(
                "device-tree",
                {"model": b"Mac17,11\x00", "compatible": b"x1e,v2\x00"},
                [
                    encode_adt_node(
                        "chosen",
                        {
                            "boot-manifest-hash": b"\x99" * 48,
                            "boot-uuid": b"AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE\x00",
                            "root-matching": (
                                b"<dict><key>IOProviderClass</key><string>IOMedia</string>"
                                b"<key>IOPropertyMatch</key><dict><key>UUID</key>"
                                b"<string>11111111-2222-3333-4444-555555555555</string></dict></dict>\x00"
                            ),
                        },
                        [encode_adt_node("memory-map", {"TrustCache": bytes(16), "GpuAddon": bytes(16)})],
                    )
                ],
            )
        )
        (efi_dir / "kc-x1e.macho.gpuaddon").write_bytes(make_gpuaddon(b"fw-v2-new"))
        v2_kc_sha = MOD.sha256_file(efi_dir / "kc-x1e.macho")
        v2_adt_sha = MOD.sha256_file(efi_dir / "kc-x1e.macho.adt")
        assert v2_kc_sha != v1_snap["kc-x1e.macho"]
        assert v2_adt_sha != v1_snap["kc-x1e.macho.adt"]

        # Fault-inject: let `Payloads/kc-x1e.macho` write succeed, then fail on `Payloads/kc-x1e.macho.adt`!
        real_atomic_write = MOD.atomic_write_verified

        def fail_on_live_adt(dst: Path, data: bytes, mode: int = 0o644) -> str:
            if dst.parent.name == "Payloads" and dst.name == "kc-x1e.macho.adt":
                raise MOD.UpdateError("simulated mid-update failure while replacing kc-x1e.macho.adt")
            return real_atomic_write(dst, data, mode)

        MOD.atomic_write_verified = fail_on_live_adt
        try:
            rc = MOD.main([*common, "--execute"])
            assert rc == 1, "interrupted update must exit non-zero"
        finally:
            MOD.atomic_write_verified = real_atomic_write

        # Verify state right after FIRST interruption:
        # 1) Live `Payloads/` is mixed (`kc-x1e.macho` == v2, `kc-x1e.macho.adt` == v1)
        assert MOD.sha256_file(ux / "Payloads" / "kc-x1e.macho") == v2_kc_sha
        assert MOD.sha256_file(ux / "Payloads" / "kc-x1e.macho.adt") == v1_snap["kc-x1e.macho.adt"]
        # 2) `Payloads.prev/` holds 100% pure, coherent v1
        assert MOD._verify_snapshot_dir(ux / "Payloads.prev", v1_snap)
        # 3) `unixnu.toml` ALREADY exposes `macos-prev` so the interrupted machine can boot `.prev` immediately!
        interrupted_toml = (ux / "unixnu.toml").read_text(encoding="utf-8")
        assert f'id = "{MOD.PREV_ENTRY_ID}"' in interrupted_toml
        assert f'path = "{MOD.PREV_KERNEL_REL}"' in interrupted_toml
        assert (ux / MOD.TXN_FILENAME).is_file()
        assert not list(ux.rglob("*.NEW"))

        # Retry v2 update: must REUSE verified `Payloads.prev` (v1), NOT overwrite it with mixed Payloads/!
        assert MOD.main([*common, "--execute"]) == 0
        assert not (ux / MOD.TXN_FILENAME).exists()
        assert MOD._verify_snapshot_dir(ux / "Payloads.prev", v1_snap), "Payloads.prev must remain pure v1!"
        assert MOD.sha256_file(ux / "Payloads" / "kc-x1e.macho") == v2_kc_sha
        assert MOD.sha256_file(ux / "Payloads" / "kc-x1e.macho.adt") == v2_adt_sha
        assert MOD.coherent_kernel_set_exists(ux / "Payloads")

        # Interrupt a v2 -> v3 update EVEN if `.update-txn.json` is deleted externally, then retry v3:
        v2_snap = MOD._snapshot_kernel_dir(ux / "Payloads")
        (efi_dir / "kc-x1e.macho").write_bytes(make_kc_fileset(b"kc-v3-new"))
        (efi_dir / "kc-x1e.macho.gpuaddon").write_bytes(make_gpuaddon(b"fw-v3-new"))
        MOD.atomic_write_verified = fail_on_live_adt
        # Also fail on gpuaddon if adt didn't change
        def fail_on_live_addon(dst: Path, data: bytes, mode: int = 0o644) -> str:
            if dst.parent.name == "Payloads" and dst.name == "kc-x1e.macho.gpuaddon":
                raise MOD.UpdateError("simulated mid-update failure on gpuaddon")
            return real_atomic_write(dst, data, mode)

        MOD.atomic_write_verified = fail_on_live_addon
        try:
            assert MOD.main([*common, "--execute"]) == 1
        finally:
            MOD.atomic_write_verified = real_atomic_write
        (ux / MOD.TXN_FILENAME).unlink(missing_ok=True)  # even without txn file, defensive check protects .prev!
        assert MOD.main([*common, "--execute"]) == 0
        assert MOD._verify_snapshot_dir(ux / "Payloads.prev", v2_snap), "Payloads.prev must remain pure v2!"


def test_unixnu_toml_preserves_unknown_entries_custom_default_and_cpus10():
    """Verify unknown custom `[[entry]]` blocks, custom `default`, and `cpus=10` survive ESP updates."""
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        esp = base / "esp"
        esp.mkdir()
        efi_dir, cfg_path = populate_build_tree(base, tag=b"v1", with_addon=True)
        bkp_dir = base / "backups"
        common = [
            "esp",
            "--esp",
            str(esp),
            "--efi-dir",
            str(efi_dir),
            "--config",
            str(cfg_path),
            "--machine-env",
            str(base / "nonexistent.env"),
            "--backup-dir",
            str(bkp_dir),
            "--no-bootnext",
        ]
        assert MOD.main([*common, "--execute"]) == 0
        ux = esp / "EFI" / "UniXNU"
        toml_path = ux / "unixnu.toml"

        # Customize installed `unixnu.toml`:
        # - `cpus=10` (10-core X1P-64-100) + `x1e-camera=3` on `macos`
        # - custom `[boot]` `default = "macos-x1p-custom"` and `timeout = 4`
        # - two unknown custom entries (`macos-x1p-custom` and `arch-linux`)
        text = toml_path.read_text(encoding="utf-8")
        text = text.replace("timeout = 8", "timeout = 4").replace(
            'default = "macos"', 'default = "macos-x1p-custom"'
        )
        text = text.replace("cpus=12", "cpus=10")
        text = text.replace('x1e-gpu-anim-opp=10"', 'x1e-gpu-anim-opp=10 x1e-camera=3"', 1)
        custom_blocks = (
            '\n# User custom 10-core test profile\n'
            '[[entry]]\n'
            'id = "macos-x1p-custom"\n'
            'title = "macOS 27 (X1P 10-core custom)"\n'
            'type = "xnu"\n'
            'path = "Payloads/kc-x1e.macho"\n'
            'args = "-v vc-text=1 cpus=10 sheng-smp=1 rootauth=0 amfi_get_out_of_my_way=1"\n'
            'enabled = true\n'
            '\n[[entry]]\n'
            'id = "arch-linux"\n'
            'title = "Arch Linux ARM64"\n'
            'type = "linux"\n'
            'path = "Linux/vmlinuz"\n'
            'initrd = "Linux/initramfs.img"\n'
            'dtb = "Linux/x1p64100.dtb"\n'
            'args = "root=LABEL=arch rw quiet"\n'
            'enabled = true\n'
        )
        toml_path.write_text(text + custom_blocks, encoding="utf-8")

        # Apply v2 kernel update against upstream `config/unixnu.toml` (which has `cpus=12`, `default = "macos"`).
        (efi_dir / "kc-x1e.macho").write_bytes(make_kc_fileset(b"kc-v2-10c"))
        assert MOD.main([*common, "--execute"]) == 0

        merged = toml_path.read_text(encoding="utf-8")
        assert "timeout = 4" in merged
        assert 'default = "macos-x1p-custom"' in merged
        assert 'id = "macos-x1p-custom"' in merged
        assert 'id = "arch-linux"' in merged
        assert 'dtb = "Linux/x1p64100.dtb"' in merged
        assert "cpus=12" not in merged, f"cpus=10 must not revert to cpus=12:\n{merged}"
        parsed_entries = dict(MOD.BOOTARGS_MOD.parse_entries(merged))
        for eid in ("macos", "macos-dp", "macos-usb4", "macos-safe", "macos-x1p-custom", MOD.PREV_ENTRY_ID):
            assert eid in parsed_entries, f"missing entry {eid}"
            assert "cpus=10" in parsed_entries[eid], f"{eid} lost cpus=10: {parsed_entries[eid]}"
        assert "x1e-camera=3" in parsed_entries["macos"]
        assert MOD.BOOTARGS_MOD.check_file(toml_path)[2] == []

        # Idempotent re-run must detect 0 changes!
        sha_before = MOD.sha256_file(toml_path)
        snaps_before = sorted(bkp_dir.iterdir())
        assert MOD.main([*common, "--execute"]) == 0
        assert MOD.sha256_file(toml_path) == sha_before
        assert sorted(bkp_dir.iterdir()) == snaps_before

        # Dangling `default = "deleted-entry"` must fall back safely to template `default = "macos"`.
        dangling = merged.replace('default = "macos-x1p-custom"', 'default = "deleted-entry"')
        res_fixed = MOD.synthesize_unixnu_toml(
            cfg_path.read_text(encoding="utf-8"),
            dangling,
            preserve_boot=True,
            has_prev_kernel=True,
        )
        assert 'default = "macos"' in res_fixed


def test_dual_esp_bootnext_partition_and_loader_matching():
    """Verify BootNext matches BOTH target ESP GPT PARTUUID and `\\EFI\\UniXNU\\UniXNU.efi` on dual-ESP setups."""
    esp1 = MOD.EspBlockInfo(
        part_dev="/dev/nvme0n1p1",
        whole_disk="/dev/nvme0n1",
        part_num=1,
        part_uuid="11111111-2222-3333-4444-555555555555",
        fstype="vfat",
    )
    esp2 = MOD.EspBlockInfo(
        part_dev="/dev/nvme0n1p4",
        whole_disk="/dev/nvme0n1",
        part_num=4,
        part_uuid="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        fstype="vfat",
    )

    state = {
        "boot_order": "0003,0001,0002",
        "bootnext": None,
        "created": [],
        "entries": [
            "BootOrder: 0003,0001,0002",
            "Boot0001* UniXNU (ESP1)\tHD(1,GPT,11111111-2222-3333-4444-555555555555,0x800,0x82000)/File(\\EFI\\UniXNU\\UniXNU.efi)",
            "Boot0002* Linux UKI (ESP2)\tHD(4,GPT,aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee,0x109000,0x400000)/File(\\EFI\\Linux\\arch.efi)",
            "Boot0003* Windows Boot Manager\tHD(1,GPT,11111111-2222-3333-4444-555555555555,0x800,0x82000)/File(\\EFI\\Microsoft\\Boot\\bootmgfw.efi)",
        ],
    }

    def fake_runner(cmd, **_kwargs):
        if cmd[:2] == ["efibootmgr", "-v"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="\n".join(state["entries"]) + "\n", stderr="")
        if "--create-only" in cmd:
            disk = cmd[cmd.index("--disk") + 1]
            part = cmd[cmd.index("--part") + 1]
            loader = cmd[cmd.index("--loader") + 1]
            state["created"].append((disk, part, loader))
            assert disk == "/dev/nvme0n1" and part == "4"
            # Emit efibootmgr 18+ `/\EFI\...` format to test both path styles!
            state["entries"].append(
                f"Boot0007* UniXNU (macOS)\tHD(4,GPT,aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee,0x109000,0x400000)/{loader}"
            )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "--bootnext" in cmd:
            state["bootnext"] = cmd[cmd.index("--bootnext") + 1]
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    # 1. Updating ESP2 MUST NOT pick Boot0001 (ESP1) or Boot0002 (wrong loader); it must create Boot0007 on part 4!
    picked_esp2 = MOD.arm_linux_bootnext(
        Path("/boot"),
        runner=fake_runner,
        which=lambda _: "/usr/sbin/mock",
        system_name="Linux",
        esp_info_override=esp2,
    )
    assert picked_esp2 == "0007"
    assert state["bootnext"] == "0007"
    assert len(state["created"]) == 1
    assert state["entries"][0] == "BootOrder: 0003,0001,0002"

    # 2. Now both ESP1 (Boot0001) and ESP2 (Boot0007) exist: each ESP selects its own matching BootXXXX!
    picked_esp1 = MOD.arm_linux_bootnext(
        Path("/efi"),
        runner=fake_runner,
        which=lambda _: "/usr/sbin/mock",
        system_name="Linux",
        esp_info_override=esp1,
    )
    assert picked_esp1 == "0001" and state["bootnext"] == "0001"
    assert len(state["created"]) == 1  # no duplicate entry created

    picked_esp2_again = MOD.arm_linux_bootnext(
        Path("/boot"),
        runner=fake_runner,
        which=lambda _: "/usr/sbin/mock",
        system_name="Linux",
        esp_info_override=esp2,
    )
    assert picked_esp2_again == "0007" and state["bootnext"] == "0007"
    assert len(state["created"]) == 1


def test_cross_platform_gpt_backup_parser():
    """Verify read-only Primary & Backup GPT extraction + CRC32 validation on a synthetic GPT disk image."""
    import uuid
    import zlib

    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        disk_img = base / "synthetic-gpt.img"
        sect = 512
        total_lbas = 2048
        backup_hdr_lba = total_lbas - 1
        backup_ent_lba = total_lbas - 33

        entries = bytearray(128 * 128)
        p_type = uuid.UUID("C12A7328-F81F-11D2-BA4B-00A0C93EC93B").bytes_le
        p_guid = uuid.UUID("12345678-1234-5678-9ABC-DEF012345678").bytes_le
        p_name = "EFI System".encode("utf-16le").ljust(72, b"\x00")
        struct.pack_into("<16s16sQQQ72s", entries, 0, p_type, p_guid, 34, 1023, 0, p_name)
        ent_crc = zlib.crc32(entries) & 0xFFFFFFFF
        d_guid = uuid.UUID("AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE").bytes_le

        def build_gpt_hdr(my_lba: int, alt_lba: int, elba: int) -> bytes:
            h = bytearray(sect)
            struct.pack_into(
                "<8sIIIIQQQQ16sQIII",
                h,
                0,
                b"EFI PART",
                0x00010000,
                92,
                0,
                0,
                my_lba,
                alt_lba,
                34,
                total_lbas - 34,
                d_guid,
                elba,
                128,
                128,
                ent_crc,
            )
            struct.pack_into("<I", h, 16, zlib.crc32(h[:92]) & 0xFFFFFFFF)
            return bytes(h)

        pmbr = bytearray(sect)
        pmbr[510:512] = b"\x55\xAA"
        body = bytes((total_lbas - 67) * sect)
        disk_img.write_bytes(
            bytes(pmbr)
            + build_gpt_hdr(1, backup_hdr_lba, 2)
            + bytes(entries)
            + body
            + bytes(entries)
            + build_gpt_hdr(backup_hdr_lba, 1, backup_ent_lba)
        )

        esp = base / "esp"
        esp.mkdir()
        efi_dir, cfg_path = populate_build_tree(base, tag=b"gpt-v1", with_addon=True)
        bkp_root = base / "bkp"
        assert (
            MOD.main(
                [
                    "esp",
                    "--esp",
                    str(esp),
                    "--efi-dir",
                    str(efi_dir),
                    "--config",
                    str(cfg_path),
                    "--machine-env",
                    str(base / "none.env"),
                    "--backup-dir",
                    str(bkp_root),
                    "--disk-device",
                    str(disk_img),
                    "--no-bootnext",
                    "--execute",
                ]
            )
            == 0
        )
        snap = sorted(bkp_root.iterdir())[0]
        assert (snap / "gpt-primary.bin").is_file()
        assert (snap / "gpt-backup.bin").is_file()
        assert (snap / "gpt-layout.json").is_file()
        assert (snap / "esp-files.tar").is_file()
        assert (snap / "SHA256SUMS").is_file()
        assert (snap / "gpt-primary.bin").read_bytes()[512:520] == b"EFI PART"
        assert (snap / "gpt-backup.bin").read_bytes()[-512:-504] == b"EFI PART"


def test_real_fat32_image_integration_on_darwin():
    """On macOS hosts, verify GPT+FAT32 pre-write backup, mid-update interrupt+retry, and full FAT32 wipe recovery."""
    if platform.system() != "Darwin" or shutil.which("hdiutil") is None:
        return
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        dmg = base / "esp-gpt-fat32.dmg"
        mnt = base / "mnt"
        mnt.mkdir()
        subprocess.run(
            [
                "hdiutil",
                "create",
                "-size",
                "260m",
                "-layout",
                "GPTSPUD",
                "-fs",
                "MS-DOS FAT32",
                "-volname",
                "X1EESP",
                str(dmg),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        attached = False
        try:
            subprocess.run(
                ["hdiutil", "attach", "-nobrowse", "-mountpoint", str(mnt), str(dmg)],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            attached = True
            # Seed a coexisting Windows Boot Manager payload on FAT32 to prove full-ESP backup & recovery.
            win_boot = mnt / "EFI" / "Microsoft" / "Boot" / "bootmgfw.efi"
            win_boot.parent.mkdir(parents=True, exist_ok=True)
            win_boot.write_bytes(b"windows-bootmgfw-fat32-payload")

            efi_dir, cfg_path = populate_build_tree(base, tag=b"fat-v1", with_addon=True)
            bkp_root = base / "bkp"
            args = [
                "esp",
                "--esp",
                str(mnt),
                "--efi-dir",
                str(efi_dir),
                "--config",
                str(cfg_path),
                "--machine-env",
                str(base / "nonexistent.env"),
                "--backup-dir",
                str(bkp_root),
                "--no-bootnext",
            ]
            assert MOD.main([*args, "--execute"]) == 0
            ux = mnt / "EFI" / "UniXNU"
            # Customize `cpus=10` on the mounted FAT32 volume
            t1 = (ux / "unixnu.toml").read_text(encoding="utf-8").replace("cpus=12", "cpus=10")
            (ux / "unixnu.toml").write_text(t1, encoding="utf-8")
            v1_sha = MOD.sha256_file(ux / "Payloads" / "kc-x1e.macho")
            v1_snap = MOD._snapshot_kernel_dir(ux / "Payloads")

            # Interrupt v1 -> v2 on live macOS FAT32 (`kc-x1e.macho` written, `.gpuaddon` fails), then retry!
            (efi_dir / "kc-x1e.macho").write_bytes(make_kc_fileset(b"fat-v2"))
            (efi_dir / "kc-x1e.macho.gpuaddon").write_bytes(make_gpuaddon(b"fat-fw-v2"))
            v2_sha = MOD.sha256_file(efi_dir / "kc-x1e.macho")
            real_aw = MOD.atomic_write_verified

            def fail_fat_addon(dst: Path, data: bytes, mode: int = 0o644) -> str:
                if dst.parent.name == "Payloads" and dst.name == "kc-x1e.macho.gpuaddon":
                    raise MOD.UpdateError("simulated FAT32 addon failure")
                return real_aw(dst, data, mode)

            MOD.atomic_write_verified = fail_fat_addon
            try:
                assert MOD.main([*args, "--execute"]) == 1
            finally:
                MOD.atomic_write_verified = real_aw

            # On FAT32 right after interruption: `macos-prev` is live and `Payloads.prev` is pure v1!
            assert f'id = "{MOD.PREV_ENTRY_ID}"' in (ux / "unixnu.toml").read_text(encoding="utf-8")
            assert MOD._verify_snapshot_dir(ux / "Payloads.prev", v1_snap)
            assert not list(ux.rglob("*.NEW"))

            # Verify pre-write GPT + raw FAT32 ESP backup captured from the live mounted macOS disk device!
            pre_v2_bkp = sorted(bkp_root.iterdir())[1]  # snapshot taken right before v1 -> v2
            assert (pre_v2_bkp / "gpt-primary.bin").is_file()
            assert (pre_v2_bkp / "gpt-backup.bin").is_file()
            assert (pre_v2_bkp / "esp-partition.img").is_file()
            assert (pre_v2_bkp / "esp-files.tar").is_file()
            assert (pre_v2_bkp / "gpt-primary.bin").read_bytes()[512:520] == b"EFI PART"
            assert (pre_v2_bkp / "esp-partition.img").read_bytes()[510:512] == b"\x55\xaa"
            # Verify every SHA-256 entry in SHA256SUMS
            for sline in (pre_v2_bkp / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
                want_h, rel_f = sline.split("  ", 1)
                assert MOD.sha256_file(pre_v2_bkp / rel_f) == want_h

            # Retry v2 on FAT32 -> succeeds and keeps `Payloads.prev` == pure v1 + `cpus=10`!
            assert MOD.main([*args, "--execute"]) == 0
            assert MOD.sha256_file(ux / "Payloads" / "kc-x1e.macho") == v2_sha
            assert MOD._verify_snapshot_dir(ux / "Payloads.prev", v1_snap)
            assert "cpus=12" not in (ux / "unixnu.toml").read_text(encoding="utf-8")

            # Normal `.prev` rollback on FAT32 restores v1
            assert (
                MOD.main(
                    ["rollback", "esp", "--esp", str(mnt), "--config", str(cfg_path), "--no-bootnext", "--execute"]
                )
                == 0
            )
            assert MOD.sha256_file(ux / "Payloads" / "kc-x1e.macho") == v1_sha

            # Catastrophic FAT32 ESP wipe recovery test: delete entire `EFI/` tree (both UniXNU & Microsoft)
            # and recover onto the wiped mounted FAT32 volume using `--from-backup`!
            shutil.rmtree(mnt / "EFI")
            assert not (mnt / "EFI").exists()
            assert (
                MOD.main(
                    [
                        "rollback",
                        "esp",
                        "--esp",
                        str(mnt),
                        "--from-backup",
                        str(pre_v2_bkp),
                        "--no-bootnext",
                        "--execute",
                    ]
                )
                == 0
            )
            assert MOD._verify_snapshot_dir(ux / "Payloads", v1_snap)
            assert "cpus=10" in (ux / "unixnu.toml").read_text(encoding="utf-8")
            assert win_boot.read_bytes() == b"windows-bootmgfw-fat32-payload"
        finally:
            if attached:
                subprocess.run(["hdiutil", "detach", "-quiet", str(mnt)], check=False)


def test_darwin_codesign_idempotence():
    """On macOS with clang + codesign, verify real Mach-O ad-hoc signing is idempotent across reruns."""
    if platform.system() != "Darwin" or shutil.which("clang") is None or shutil.which("codesign") is None:
        return
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        fake_repo = base / "repo"
        mac_root = base / "mac_root"
        mac_root.mkdir()
        c_src = base / "stub.c"
        c_src.write_text("int main(void) { return 0; }\n", encoding="utf-8")
        out_bin = fake_repo / "build" / "stage5-bt" / "x1e-bluetool"
        out_bin.parent.mkdir(parents=True)
        subprocess.run(["clang", "-O2", "-arch", "arm64", str(c_src), "-o", str(out_bin)], check=True)

        # First `--execute` with real `codesign` installs & verifies strict signature.
        bkp = MOD.update_macos_local(
            mac_root, repo_root=fake_repo, selected=["bluetool"], execute=True, run_codesign=True
        )
        assert bkp is not None
        installed = mac_root / "usr" / "local" / "libexec" / "x1e-bluetool"
        subprocess.run(["codesign", "--verify", "--strict", str(installed)], check=True)

        # Second `--execute` with real `codesign` MUST detect `[unchanged]` (no-op)!
        assert (
            MOD.update_macos_local(
                mac_root, repo_root=fake_repo, selected=["bluetool"], execute=True, run_codesign=True
            )
            is None
        )
        v1_signed_sha = MOD.sha256_tree(installed)

        # Mutate the backed-up v1 signature byte pattern slightly by building a v2 binary, updating,
        # and verifying `rollback_macos_local(..., run_codesign=True)` preserves v1's exact signed SHA-256!
        c_src.write_text("int main(void) { return 42; }\n", encoding="utf-8")
        subprocess.run(["clang", "-O2", "-arch", "arm64", str(c_src), "-o", str(out_bin)], check=True)
        bkp2 = MOD.update_macos_local(
            mac_root, repo_root=fake_repo, selected=["bluetool"], execute=True, run_codesign=True
        )
        assert bkp2 is not None and MOD.sha256_tree(installed) != v1_signed_sha
        MOD.rollback_macos_local(mac_root, from_backup=bkp2, execute=True, run_codesign=True)
        assert MOD.sha256_tree(installed) == v1_signed_sha


if __name__ == "__main__":
    test_preflight_validators()
    test_esp_readonly_delta_rotation_and_rollback()
    test_interrupted_kc_adt_update_and_retry()
    test_unixnu_toml_preserves_unknown_entries_custom_default_and_cpus10()
    test_dual_esp_bootnext_partition_and_loader_matching()
    test_cross_platform_gpt_backup_parser()
    test_macos_userland_update_and_rollback()
    test_darwin_codesign_idempotence()
    test_real_fat32_image_integration_on_darwin()
    print("test_update: PASS")
