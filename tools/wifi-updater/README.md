# X1E On-ESP Wi-Fi Recovery & macOS Closed-Loop Online Updater (`EFI/UniXNU/Updater/`)

Self-contained ARM64 RAM Linux Recovery & Updater (~75 MiB on `XBOOTLDR` / ESP) plus an Apple-style **zero-external-OS macOS online ESP/kernel update pipeline** (`UniXNU.efi` one-shot `iSC` mailbox + `remote_ota.py`).

Once installed onto the internal boot partition **one time**, Lenovo Yoga Slim 7x (`83ED`) supports both **macOS Online ESP/Kernel Updates** and **Standalone Boot-Menu Wi-Fi Recovery** without needing an installed Linux partition, Windows/WSL2, or a second computer:

1. **macOS Online & SSH Remote ESP/Kernel Updates (`remote_ota.py`)**:
   Check and trigger updates directly inside Yoga's own macOS Terminal (or remotely over SSH). `remote_ota.py` auto-detects `/System/Volumes/iSCPreboot` (or `/Volumes/iSCBase`), verifies `SHA-256` and `DarwinBoot` binary preflight, writes 4 KiB per-chunk-CRC32 `X1EOTAC2` payload blocks + a 4 KiB `X1EMBOX1` one-shot boot mailbox into `.x1e-ota/`, and reboots:
   `macOS -> UniXNU.efi (reads iSC mailbox once, records dual-slot last_mailbox_{a,b}.bin) -> RAM Updater (reassembles & CRC32/SHA-256/DarwinBoot-verifies in RAM, stores persistent backup in Updater/backups/, atomically updates ESP, preserves .adt/.trustcache, rotates Payloads.prev, arms partition-matched BootNext, cleanly unmounts ESP) -> macOS`.
2. **Boot-Menu Wi-Fi Recovery & Updater (`macOS 27 (Wi-Fi Updater & Recovery)`)**:
   Select directly from the UniXNU boot menu even when macOS cannot boot — connect to Wi-Fi (kept in volatile RAM by default), pull incremental updates from GitHub Releases over HTTPS (or an opt-in server), roll back one-click to `Payloads.prev`, or decode and export the 512 KiB `X1ELOG01` circular XNU kernel log ring to ESP.

## Scope & Static TrustCache Linkage

- **ESP / Kernel vs macOS Userland Scope**:
  - `remote_ota.py` and `x1e_updater_ui.py` update **ESP boot & kernel payloads**: `UniXNU.efi`, `Drivers/DarwinBoot.efi`, `Payloads/kc-x1e.macho*`, `unixnu.toml`, and optional Recovery `Updater/{vmlinuz,initramfs.img,*.dtb}` self-updates.
  - macOS userland drivers and daemons (`NativeAdrenoMetalV2.bundle`, `X1EAudio.driver`, `x1e-vt-encoderd`, `x1e-dp0d`, `x1e-absentd`) live on APFS `Data`/`Library` and are updated directly inside macOS via `python3 tools/update.py macos` (no ESP write or Recovery reboot needed).
- **Static TrustCache Linkage & Issue #79 Readiness**:
  - Runtime security hardening and cryptographic manifest signing are tracked separately in [Issue #79](https://github.com/sqlsec/Snapdragon-Hackintosh/issues/79).
  - `Payloads/kc-x1e.macho.trustcache` is rotated and restored **atomically together with `kc-x1e.macho`** inside `Payloads.prev/`. When a release adds or updates signed modules requiring a new static TrustCache, setting `requires_trustcache_sha256` in `update-manifest.json` (`publish_release.py --require-trustcache-sha256 <sha256>`) ensures preflight aborts cleanly rather than booting a mismatched kernel/TrustCache pair.

## Safety & Transport Guarantees

- **Zero raw writes to APFS / `iSC` & CoW Tombstone Disarming**: macOS stages normal files in `<isc_mount>/.x1e-ota/`; `UniXNU.efi` (`EFI_BLOCK_IO_PROTOCOL.ReadBlocks`) and RAM Linux (`O_RDONLY`) read `iSC` strictly read-only. Consumed state is recorded in alternating **40-byte CRC32-protected dual-slot A/B files** (`Updater/last_mailbox_a.bin` / `last_mailbox_b.bin`) so mid-write power loss cannot truncate state or cause boot loops, and `remote_ota.py` writes a higher-sequence `Mode = 0` (`DISARMED`) tombstone block on cleanup so freed APFS Copy-on-Write blocks can never replay.
- **Zero cold-boot scan on stock installs**: `UniXNU.efi` skips scanning `iSC` completely unless `x1e-updater` is configured in `unixnu.toml` or `\EFI\UniXNU\Updater\mailbox.enable` exists.
- **Authenticated HTTPS & RAM-only Wi-Fi credentials by default**:
  - GitHub Release fetches and redirects are strictly pinned to `https://` on `ALLOWED_GITHUB_HOSTS` (`github.com`, `api.github.com`, `objects.githubusercontent.com`, `release-assets.githubusercontent.com`, `codeload.github.com`), and system clocks are never mutated from plaintext HTTP `Date` headers.
  - Plaintext `http://` LAN servers are disabled by default and require explicit opt-in (`--allow-insecure-http` in `remote_ota.py` or explicit confirmation in Recovery UI).
  - Wi-Fi passwords entered in Recovery stay in volatile `tmpfs` RAM by default and are never written to the unencrypted FAT32 ESP unless the user explicitly opts in.
- **Dual-ESP `BootNext` & Clean FAT32 Unmount**: `BootNext` parses binary `EFI_LOAD_OPTION` `EFI_DEVICE_PATH` nodes to match **both** the mounted ESP's GPT `PARTUUID` and `\EFI\UniXNU\UniXNU.efi` (`BootOrder` is never modified), and `/run/esp` is explicitly unmounted before `reboot -f` / `poweroff -f`.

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

After the one-time ESP Recovery install above, daily updates and recovery need **zero other computers and zero other OSes**. Two online channels are supported against `sqlsec/Snapdragon-Hackintosh` by default:
- **`stable` (default)**: official tagged GitHub Releases (`/releases/latest`).
- **`dev`**: pre-release preview builds merged into `main` or `dev` branch before an official release is cut (early access to new features/fixes, may contain bugs; roll back anytime via `rollback` / `macos-prev`).

```bash
# 0. View or switch default repository / channel (~/.config/x1e-ota/config.json)
python3 tools/wifi-updater/remote_ota.py config --github-repo sqlsec/Snapdragon-Hackintosh --channel stable
python3 tools/wifi-updater/remote_ota.py config --channel dev

# A. Check online for new releases (auto-detects /System/Volumes/iSCPreboot or /Volumes/iSCBase)
python3 tools/wifi-updater/remote_ota.py check
python3 tools/wifi-updater/remote_ota.py check --channel dev

# B. Download, preflight-verify, stage to iSC, and auto-reboot to apply
#    (Omit --execute first to inspect the read-only dry-run plan)
python3 tools/wifi-updater/remote_ota.py update --execute --reboot
python3 tools/wifi-updater/remote_ota.py update --channel dev --execute --reboot

# C. Reboot once directly into the On-ESP Wi-Fi Recovery TUI (`x1e-updater`)
python3 tools/wifi-updater/remote_ota.py recovery --execute --reboot

# D. Reboot once into the previous fallback kernel (`macos-prev`)
python3 tools/wifi-updater/remote_ota.py rollback --execute --reboot
```

### Native macOS Menu Bar & Window GUI (`X1EUpdater.app`)

Build and install the native SwiftUI menu bar & control-panel app (`/Applications/X1EUpdater.app` + `/usr/local/bin/x1e-ota`) directly on Yoga macOS:

```bash
bash tools/wifi-updater/macos-gui/install-macos-gui.sh
```

`X1EUpdater.app` provides one-click **Stable (`Release`) / Dev (`main` & `dev` branch preview)** channel switching against `sqlsec/Snapdragon-Hackintosh`, live `iSC` chunk staging progress, restart confirmation, post-update `iSC` space reclamation notification, and one-click `Wi-Fi Recovery` / `macos-prev` rollback.

## 4. Publish or Serve OTA Releases (`publish_release.py`)

```bash
# Publish an official Stable OTA Release to GitHub Releases
python3 tools/wifi-updater/publish_release.py github \
  --repo sqlsec/Snapdragon-Hackintosh \
  --channel stable \
  --tag v2026.12.24

# Publish or update the rolling Dev Preview pre-release (`dev-latest`) from `main` or `dev` branch
python3 tools/wifi-updater/publish_release.py github \
  --repo sqlsec/Snapdragon-Hackintosh \
  --channel dev \
  --branch dev

# Or serve on a trusted local network (clients must pass --allow-insecure-http for http://)
python3 tools/wifi-updater/publish_release.py serve --port 8765
```

## Verification

```bash
cc -std=c11 -Wall -Wextra -Werror -fsanitize=address,undefined tools/test_unixnu_mailbox.c -o /tmp/test_unixnu_mailbox && /tmp/test_unixnu_mailbox
python3 tools/test_update.py
python3 tools/wifi-updater/test_wifi_updater.py
```
