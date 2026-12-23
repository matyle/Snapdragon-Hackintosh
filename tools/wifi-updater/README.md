# X1E On-ESP Wi-Fi & Closed-Loop Remote OTA Updater (`EFI/UniXNU/Updater/`)

Self-contained ARM64 RAM Linux environment (~75 MiB on `XBOOTLDR` / ESP) plus an Apple-style **zero-external-OS closed-loop remote OTA pipeline** (`UniXNU.efi` one-shot `iSC` mailbox + `remote_ota.py`).

Once installed onto the internal boot partition **one time**, Lenovo Yoga Slim 7x (`83ED`) supports two complementary update modes without needing an installed Linux partition, Windows/WSL2, or a USB drive:

1. **Hands-Free Closed-Loop / SSH Remote OTA (`remote_ota.py`)**:
   Trigger an update directly inside Yoga's own macOS Terminal **or** remotely over SSH from another Mac/PC. `remote_ota.py` verifies the bundle, writes 4 KiB self-indexing `X1EOTAC1` payload chunks + a 4 KiB `X1EMBOX1` one-shot boot mailbox into `/Volumes/iSCBase/`, and reboots:
   `macOS -> UniXNU.efi (reads iSC mailbox once, records last_mailbox.bin) -> RAM Updater (reassembles & verifies in RAM, atomically updates ESP, preserves .adt/.trustcache, rotates Payloads.prev, arms BootNext) -> macOS`.
2. **Interactive Boot-Menu Wi-Fi Updater & Recovery (`macOS 27 (Wi-Fi Updater & Recovery)`)**:
   Select from the UniXNU menu even if macOS fails to boot — connect to Wi-Fi, pull incremental updates from GitHub Releases or a LAN server, roll back one-click to `Payloads.prev`, or export the XNU 512 KiB kernel log ring.

## Safety Guarantees

- **Zero raw writes to APFS / `iSC`**: macOS stages normal unprivileged files in `/Volumes/iSCBase/`; both `UniXNU.efi` (`EFI_BLOCK_IO_PROTOCOL.ReadBlocks`) and RAM Linux (`O_RDONLY`) read `iSC` strictly read-only and record consumed state on FAT32 ESP (`Updater/last_mailbox.bin` and `Updater/last_applied_ota.json`), eliminating boot loops and APFS corruption risk.
- **Zero APFS Data writes**: RAM Linux never mounts macOS `System` or `Data` containers; it mounts only the UniXNU FAT32 boot partition, remounting `rw` solely during atomic `.NEW` payload swaps with SHA-256 read-back verification.
- **Optional Ed25519 Owner Signature Lock (`owner_ed25519.pub`)**: When `<ESP>/EFI/UniXNU/Updater/owner_ed25519.pub` is present, both unattended `iSC` updates and interactive Wi-Fi updates cryptographically verify `update-manifest.sig` (RFC 8032 Ed25519) before touching ESP.
- **Preserves machine identity & Apple payloads**: Public OTA bundles omit `.adt` (`serial-number`, `IOPlatformUUID`, `MLB`, `ROM`) and `.trustcache`; the updater automatically retains the target machine's existing sidecars on ESP and runs full `DarwinBoot` structural preflight (`PE32+`, `MH_FILESET`, `ADT`, `TrustCache v1`, `NGPUADD2`, `boot-args <= 1023 B`).
- **Zero `BootOrder` changes**: Rebooting back to macOS arms one-shot UEFI `BootNext` via `efivarfs` (`BootOrder` is never modified).

## 1. Build Mailbox-Enabled `UniXNU.efi` & ARM64 RAM Updater Bundle

```bash
# Build UniXNU.efi (with patches/efi/unixnu-isc-boot-mailbox.patch) + DarwinBoot.efi on Linux or macOS
bash tools/build-unixnu-efi.sh

# Build the ~75 MiB on-ESP RAM Updater bundle (bundling the new UniXNU.efi)
python3 tools/wifi-updater/build_ram_updater.py \
  --out-dir build/wifi-updater-bundle \
  --firmware-dir /path/to/local/lib-firmware \
  --unixnu-efi build/efi/UniXNU.efi \
  --darwinboot-efi build/efi/DarwinBoot.efi \
  --github-repo <owner>/Snapdragon-Hackintosh
```

> Firmware binaries (`ath12k/WCN7850/hw2.0/*` and `qcom/x1e80100/LENOVO/83ED/*`) are imported locally from your own machine backup into `initramfs.img` and must never be committed to git.

## 2. One-Time Install onto Internal Boot Partition (`XBOOTLDR` / ESP)

- **From Linux or WSL2**:
  ```bash
  sudo ./build/wifi-updater-bundle/install-wifi-updater.sh
  ```
- **From Windows 11 (Administrator PowerShell)**:
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\install-wifi-updater.ps1
  ```

## 3. Closed-Loop In-macOS & SSH Remote Updates (`remote_ota.py`)

```bash
# A. Check live status on Yoga (locally or over SSH)
python3 tools/wifi-updater/remote_ota.py status --target <user>@<yoga-host>

# B. Update Yoga directly from GitHub Releases (inside Yoga macOS or remotely over SSH)
#    Omit --execute first to inspect the read-only dry-run plan!
python3 tools/wifi-updater/remote_ota.py stage \
  --github-repo <owner>/Snapdragon-Hackintosh \
  --target <user>@<yoga-host> \
  --execute --reboot

# C. Push a freshly compiled kernel/bootloader from a build Mac/PC over SSH and auto-reboot
python3 tools/wifi-updater/remote_ota.py stage \
  --from-local-build --efi-dir build/efi --kc-dir build/kc \
  --target <user>@<yoga-host> \
  --execute --reboot

# D. Remotely switch next boot once (e.g. rollback to `macos-prev` or enter `x1e-updater`)
python3 tools/wifi-updater/remote_ota.py boot-once macos-prev \
  --target <user>@<yoga-host> \
  --execute --reboot
```

## 4. Optional Ed25519 Owner Signing (`publish_release.py`)

```bash
# Generate owner keypair (keep .key offline/secret; copy .pub to EFI/UniXNU/Updater/owner_ed25519.pub)
python3 tools/wifi-updater/publish_release.py keygen --out-prefix ~/.config/x1e-ota/owner_ed25519

# Sign and publish an OTA release to GitHub Releases
python3 tools/wifi-updater/publish_release.py github \
  --repo <owner>/Snapdragon-Hackintosh \
  --tag v2026.12.23 \
  --sign-key ~/.config/x1e-ota/owner_ed25519.key
```

## Verification

```bash
python3 tools/test_update.py
python3 tools/wifi-updater/test_wifi_updater.py
```
