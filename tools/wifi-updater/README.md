# X1E On-ESP Wi-Fi Updater & Recovery (`EFI/UniXNU/Updater/`)

Self-contained ARM64 RAM Linux environment (~75 MiB on `XBOOTLDR` / ESP) booted directly from the UniXNU boot menu (`macOS 27 (Wi-Fi Updater & Recovery)`). Once installed onto the internal boot partition **one time**, Lenovo Yoga Slim 7x (`83ED`) can download and apply incremental kernel / bootloader updates over Wi-Fi (or rollback to `Payloads.prev` and export XNU kernel logs) without requiring an installed Linux partition or a second computer.

## Safety Guarantees

- **Zero APFS Data writes**: Only mounts the UniXNU FAT32 boot partition (`EFI/UniXNU/`), keeping it read-only except during atomic `.NEW` payload swaps with SHA-256 read-back verification.
- **Preserves machine identity & Apple payloads**: Public OTA bundles (`publish_release.py`) omit machine-specific `.adt` (`serial-number`, `IOPlatformUUID`, `MLB`, `ROM`) and Apple-derived `.trustcache`; the updater automatically retains the target machine's existing sidecars on ESP and runs `DarwinBoot` structural preflight (`PE32+`, `MH_FILESET`, `ADT`, `TrustCache v1`, `NGPUADD2`, `boot-args <= 1023 B`) before touching ESP.
- **Zero `BootOrder` changes**: Rebooting back to macOS arms one-shot UEFI `BootNext` via `efivarfs` (`BootOrder` is never modified). Includes a 15-minute unattended idle watchdog and `< 25%` battery write-protection guard.

## 1. Build the ARM64 RAM Updater Bundle (macOS or Linux, rootless)

```bash
python3 tools/wifi-updater/build_ram_updater.py \
  --out-dir build/wifi-updater-bundle \
  --firmware-dir /path/to/local/lib-firmware \
  --github-repo <owner>/Snapdragon-Hackintosh \
  --lan-url http://<dev-mac-lan-ip>:8765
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

This copies `EFI/UniXNU/Updater/{vmlinuz, initramfs.img, x1e80100-lenovo-yoga-slim7x.dtb, sources.json}` and registers the `macOS 27 (Wi-Fi Updater & Recovery)` entry in `EFI/UniXNU/unixnu.toml`.

## 3. Publish or Serve Incremental OTA Updates

- **Option A — Publish to your GitHub Fork Releases (anywhere over Wi-Fi)**:
  ```bash
  python3 tools/wifi-updater/publish_release.py github \
    --repo <owner>/Snapdragon-Hackintosh \
    --tag v2026.12.21 \
    --efi-dir build/efi \
    --kc-dir build/kc
  ```
- **Option B — Serve directly on LAN from your Mac mini / build host**:
  ```bash
  python3 tools/wifi-updater/publish_release.py serve \
    --efi-dir build/efi \
    --kc-dir build/kc \
    --port 8765
  ```

On Yoga Slim 7x, select **`macOS 27 (Wi-Fi Updater & Recovery)`** at the UniXNU menu, press **`[1]`** once to connect Wi-Fi (credentials are saved on ESP for automatic reconnect next time), press **`[2]`** to inspect the SHA-256 delta and apply the update, and press **`[6]`** to reboot directly into macOS 27.

## Verification

```bash
python3 tools/test_update.py
python3 tools/wifi-updater/test_wifi_updater.py
```
