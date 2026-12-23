# X1E On-ESP Wi-Fi Recovery & macOS Online Updater (`EFI/UniXNU/Updater/`)

Self-contained ARM64 RAM Linux Recovery & Updater (~75 MiB on `XBOOTLDR` / ESP) plus an Apple-style **zero-external-OS macOS online update pipeline** (`UniXNU.efi` one-shot `iSC` mailbox + `remote_ota.py`).

Once installed onto the internal boot partition **one time**, Lenovo Yoga Slim 7x (`83ED`) supports both **macOS Online Updates** and **Standalone Boot-Menu Wi-Fi Recovery** without needing an installed Linux partition, Windows/WSL2, or a USB drive:

1. **macOS Online & SSH Remote Updates (`remote_ota.py`)**:
   Check and trigger updates directly inside Yoga's own macOS Terminal (or remotely over SSH from another Mac/PC). `remote_ota.py` verifies `SHA-256` and `DarwinBoot` binary preflight, writes 4 KiB self-indexing `X1EOTAC1` payload chunks + a 4 KiB `X1EMBOX1` one-shot boot mailbox into `/Volumes/iSCBase/`, and reboots:
   `macOS -> UniXNU.efi (reads iSC mailbox once, records last_mailbox.bin) -> RAM Updater (reassembles & SHA-256/DarwinBoot-verifies in RAM, atomically updates ESP, preserves .adt/.trustcache, rotates Payloads.prev, arms BootNext) -> macOS`.
2. **Boot-Menu Wi-Fi Recovery & Updater (`macOS 27 (Wi-Fi Updater & Recovery)`)**:
   Select directly from the UniXNU boot menu even when macOS cannot boot — connect to Wi-Fi, pull incremental updates from GitHub Releases or a LAN server, roll back one-click to `Payloads.prev`, or export the XNU 512 KiB kernel log ring to ESP.

> Note: Runtime security hardening & cryptographic manifest signing are tracked separately in [Issue #79](https://github.com/sqlsec/Snapdragon-Hackintosh/issues/79) so Recovery and Online OTA stay focused and lightweight in this phase.

## Safety Guarantees

- **Zero raw writes to APFS / `iSC`**: macOS stages normal unprivileged files in `/Volumes/iSCBase/`; both `UniXNU.efi` (`EFI_BLOCK_IO_PROTOCOL.ReadBlocks`) and RAM Linux (`O_RDONLY`) read `iSC` strictly read-only and record consumed state on FAT32 ESP (`Updater/last_mailbox.bin` and `Updater/last_applied_ota.json`), preventing boot loops and APFS corruption.
- **Zero APFS Data writes**: RAM Linux never mounts macOS `System` or `Data` containers; it mounts only the UniXNU FAT32 boot partition, remounting `rw` solely during atomic `.NEW` payload swaps with SHA-256 read-back verification.
- **Preserves machine identity & Apple payloads**: Public OTA bundles omit `.adt` (`serial-number`, `IOPlatformUUID`, `MLB`, `ROM`) and `.trustcache`; the updater automatically retains the target machine's existing sidecars on ESP and runs full `DarwinBoot` structural preflight (`PE32+`, `MH_FILESET`, `ADT`, `TrustCache v1`, `NGPUADD2`, `boot-args <= 1023 B`).
- **Zero `BootOrder` changes**: Rebooting back to macOS arms one-shot UEFI `BootNext` via `efivarfs` (`BootOrder` is never modified).

## 1. Build Mailbox-Enabled `UniXNU.efi` & ARM64 RAM Recovery Bundle

```bash
# Build UniXNU.efi (with patches/efi/unixnu-isc-boot-mailbox.patch) + DarwinBoot.efi on Linux or macOS
bash tools/build-unixnu-efi.sh

# Build the ~75 MiB on-ESP RAM Recovery & Updater bundle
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

## 3. Standalone macOS Online Updates (`remote_ota.py` / `x1e-ota`)

After the one-time ESP Recovery install above, daily updates and recovery need **zero other computers and zero other OSes**:

```bash
# 0. Save your default GitHub Release repository once (~/.config/x1e-ota/config.json)
python3 tools/wifi-updater/remote_ota.py config --github-repo <owner>/Snapdragon-Hackintosh

# A. Check online for new releases (compares remote kernel LC_UUID vs running `kern.uuid`)
python3 tools/wifi-updater/remote_ota.py check

# B. Download, preflight-verify, stage to /Volumes/iSCBase, and auto-reboot to apply
#    (Omit --execute first to inspect the read-only dry-run plan)
python3 tools/wifi-updater/remote_ota.py update --execute --reboot

# C. Reboot once directly into the On-ESP Wi-Fi Recovery TUI (`x1e-updater`)
python3 tools/wifi-updater/remote_ota.py recovery --execute --reboot

# D. Reboot once into the previous fallback kernel (`macos-prev`)
python3 tools/wifi-updater/remote_ota.py rollback --execute --reboot
```

## 4. Publish or Serve OTA Releases (`publish_release.py`)

```bash
# Publish privacy-safe OTA assets to GitHub Releases
python3 tools/wifi-updater/publish_release.py github \
  --repo <owner>/Snapdragon-Hackintosh \
  --tag v2026.12.23

# Or serve directly on LAN over HTTP
python3 tools/wifi-updater/publish_release.py serve --port 8765
```

## Verification

```bash
python3 tools/test_update.py
python3 tools/wifi-updater/test_wifi_updater.py
```
