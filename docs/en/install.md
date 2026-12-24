# Install guide

[简体中文](../zh-CN/install.md) · [繁體中文](../zh-TW/install.md) · **English**

This guide takes you from nothing to a working macOS 27 boot on a Lenovo Yoga Slim 7x. If you're comfortable on the Linux command line, the first full run takes about half a day, mostly spent downloading and compiling.

> [!WARNING]
> - **Only experiment on a spare machine.** These steps modify the partition table and the EFI System Partition (ESP); a mistake can leave the laptop unbootable or lose data.
> - Nothing here writes to firmware partitions or changes **BootOrder**. macOS is started only through a one-time `BootNext`, so the next reboot goes back to your usual OS.
> - The project ships no Apple system files and no vendor firmware. You get the IPSW from Apple yourself; firmware is read from your own Linux / Windows install.

## Contents

1. [Prerequisites](#1-prerequisites)
2. [Backup and a recovery path](#2-backup-and-a-recovery-path)
3. [Partition for macOS](#3-partition-for-macos)
4. [Toolchain, kernelcache and system disk](#4-toolchain-kernelcache-and-system-disk)
5. [Per-machine config (serial and disk)](#5-per-machine-config-serial-and-disk)
6. [Build the bootloader and kernel](#6-build-the-bootloader-and-kernel)
   - [6.2 On-demand Dynamic Island](#dynamic-island)
   - [6.3 Lower menu bar](#compact-menubar)
7. [Deploy and boot](#7-deploy-and-boot)
   - [7.1 Lossless incremental updates and rollback](#incremental-update)
8. [After you reach the desktop](#8-after-you-reach-the-desktop)
9. [Recovery and troubleshooting](#9-recovery-and-troubleshooting)

---

## 1. Prerequisites

### Hardware

| Item | Requirement |
| --- | --- |
| Laptop | Lenovo Yoga Slim 7x Gen 9 (type **83ED**; sold in China as YOGA Air 14s Snapdragon), X1E-78-100 (12-core / 32 GB default build, or 16 GB with `X1E_SOC=x1e-78-100-16g`). The same 83ED type with **X1P-64-100 (10-core 4+3+3 / 16 GB)** builds with `X1E_SOC=x1p-64-100-16g`, see section 6. Other memory / core combinations are untested |
| Storage | At least **100 GB** of unallocated NVMe space for macOS (minimum for bring-up; **≥ 200 GB** recommended for daily use with apps), plus about **60 GB** on the Linux side for build output |
| Mac | An Apple Silicon Mac. It is required to make the system disk (step 4.2) and later builds the GPU Metal plugin, the audio HAL plugin and the video daemon |
| Optional | A USB-C Ethernet adapter (handy for debugging) |

### Software

- Keep **Windows 11** on the Yoga and install an **aarch64 Linux** alongside it (Arch / Omarchy, Ubuntu and Fedora all work), booted by Limine, systemd-boot or GRUB. Every command below runs in that Linux. Alternatively, to avoid a third partition on the Yoga, keep only Windows 11 + macOS on the laptop, build on a separate Linux / WSL2 machine, and deploy to the ESP from an Ubuntu Live USB.
- Linux packages: `git`, `clang`, `lld`, `llvm`, `python3`, `make`, `patch`, `gptfdisk` (for `sgdisk`), `efibootmgr`, `rsync`, plus the `uuid` development headers.
- Your machine's firmware in `/lib/firmware` (read locally, never redistributed):
  - `qcom/gen70500_gmu.bin`, `qcom/gen70500_sqe.fw` (GPU, from linux-firmware; `.zst` files also work, the build decompresses them with `zstd`. The build stops if any GPU firmware is missing)
  - `qcom/x1e80100/LENOVO/83ED/` (GPU ZAP, ADSP, CDSP, …, from your distro's X1E support package or extracted from the Windows drivers)
  - `ath12k/WCN7850/hw2.0/` and `qca/` (Wi-Fi / Bluetooth, from linux-firmware)
- The macOS **27.3 (26C60)** UniversalMac IPSW. **26C60** is the tested baseline ([Issue #11](https://github.com/sqlsec/Snapdragon-Hackintosh/issues/11) notes that `ipsw.me` now defaults `27.3` queries to `26C62`). If you use `26C62` or another point build, generate the matching `trustcache` (`X1E_MACOS_BUILD=custom`) and verify `vma2` kernelcache symbols from the same IPSW—do not mix builds with `26C60`. [blacktop/ipsw](https://github.com/blacktop/ipsw) lists the latest download URL:

```bash
ipsw download ipsw --macos --version 27.3 --urls
```

## 2. Backup and a recovery path

Before anything else, make sure **at least one OS** boots normally through Windows Boot Manager or your Linux bootloader. Then back up the ESP, the GPT and the UEFI boot entries:

```bash
git clone https://github.com/sqlsec/Snapdragon-Hackintosh.git ~/Snapdragon-Hackintosh
```

```bash
cd ~/Snapdragon-Hackintosh && sudo tools/backup-boot.sh
```

The backup goes to `~/boot-backups/<timestamp>/` and includes a `RESTORE.md` with the matching restore commands. **Copy the whole folder to another device.**

## 3. Partition for macOS

1. If BitLocker is on, **suspend BitLocker** first. Then shrink C: in Windows Disk Management to free at least 100 GB.
2. Back in Linux, find the unallocated space:

```bash
sudo sgdisk -p /dev/nvme0n1
```

3. Create two partitions in that space: the APFS partition first, then a **501 MiB** iSC partition right after it. The first 500 MiB of the iSC partition hold the iBootSystemContainer, and the last 1 MiB is reserved for the kernel log ring. The two partitions must be adjacent, with nothing in between. This example gives APFS 100 GiB:

```bash
sudo sgdisk -n 0:0:+100G -t 0:7C3457EF-0000-11AA-AA11-00306543ECAC -c 0:"macOS" /dev/nvme0n1
```

```bash
sudo sgdisk -n 0:0:+501M -t 0:69646961-6700-11AA-AA11-00306543ECAC -c 0:"iSC" /dev/nvme0n1
```

4. Check the table again and note the new partition numbers (`pA` = APFS and `pI` = iSC below):

```bash
lsblk -o NAME,SIZE,PARTTYPENAME,PARTLABEL /dev/nvme0n1
```

> [!NOTE]
> The internal NVMe driver in the kernel only writes to **these two Apple partitions**, and only inside the safe range computed in step 5. The driver rejects every other write (Windows, Linux, ESP, GPT).

## 4. Toolchain, kernelcache and system disk

This step has two sources: the toolchain and Apple's kernelcache come from DroidVM (on Linux), and the system disk comes from Apple's installer on an Apple Silicon Mac.

### 4.1 Toolchain and kernelcache (DroidVM)

The kernel compiler, the Kernel Collection linker and the IPSW tooling all come from [macOS-DroidVM](https://github.com/Droid-VM/macOS-DroidVM). This project expects it at `~/Documents/Github/xnulinux-dvm`; if you put it somewhere else, set `DVM_DIR`.

```bash
git clone https://github.com/Droid-VM/macOS-DroidVM.git ~/Documents/Github/xnulinux-dvm
```

Follow DroidVM's `REPO-LAYOUT.md` for these two steps:

| Step | DroidVM command | What this project uses |
| --- | --- | --- |
| Build environment | `scripts/setup-env.py toolchain`, `x12377`, `sources` | `toolchains/`, `out/x12377/`, `out/k27/xnu` |
| Apple kernelcache | `scripts/product.py inputs` with DroidVM's own `configs/macos-27.2-26B123.json` | `out/kc/kc27.bin` |

- The default `legacy` build pairs 27.2 (26B123) vma2 drivers with the 27.3 system disk. The experimental `26C60` profile uses matching 27.3 drivers. `26C60-control` uses the 27.2 drivers for comparison.
- DroidVM has no license, so this project does not ship any of its code or patches. The maintainer's local changes to it are host tweaks only: the distribution's LLVM path, no Darling / AppleClang, and `-Wno-unused-but-set-global` for newer clang. Which Apple kexts the KC keeps (`tools/stage1-kc/kc-keep-x1e.txt`) and the `__BOOTDATA` segment layout are handled by `build-kc-x1e.sh` itself, so DroidVM's `kc-keep.txt` and `kc27-layout.py` need no changes.

### 4.2 System disk (made on an Apple Silicon Mac)

The system disk is **not** made with DroidVM's `product.py disk`. What the maintainer did (measured):

1. On the Mac, install a VM with [tart](https://github.com/cirruslabs/tart) from a `UniversalMac_27.3_26C60_Restore.ipsw` you downloaded yourself. This runs Apple's own installer (Virtualization.framework). Keep the disk no larger than `pA` from step 3:

   ```bash
   tart create x1e-mac --from-ipsw UniversalMac_27.3_26C60_Restore.ipsw --disk-size 100
   ```

   The resulting `~/.tart/vms/x1e-mac/disk.img` has the full Apple Silicon layout. Partition 1 is the iBootSystemContainer, holding three volumes (iSCPreboot, xART, Hardware), all made by Apple's installer; this project does not build them. Partition 2 is the main APFS container (System, Data, and Preboot with the cryptexes). Partition 3 is Recovery, which is not needed. The maintainer first installed an earlier build and later upgraded it offline to 26C60 on the Mac. Installing from the 26C60 IPSW directly should give the same result (inferred).
2. Customize the Data volume with [xnulinux](https://github.com/AFK-surf/xnulinux)'s `scripts/mk-macvm-disk.sh` (GPL-2.0, runs on the Mac). It sets up:
   - the local user and automatic login, with Setup Assistant skipped;
   - daemons for missing hardware turned off;
   - the cryptex contents where dyld finds them without a graft;
   - and a few more changes.

   Point it at the input with `SRC=~/.tart/vms/x1e-mac/disk.img`. It writes `../macvm/mac.img`, plus a `mac.conf` next to it that holds the `ROOT_UUID` and `BOOT_UUID` used in step 5.

   The script was written for xnulinux's hosted setup, so two things differ here. It needs `GPU=` pointing at a CPU Metal bundle (xnulinux's `gpu/xnu-cpu-metal`). Its last lines copy the image into the xnulinux VM; without that VM they fail, but by then `mac.img` and `mac.conf` are already written, so the error can be ignored.

   > For the [on-demand Dynamic Island](#dynamic-island), complete the Mac part of step 6.2 before copying the image.

3. Copy `mac.img` to Linux on the Yoga and write it into the partitions from step 3 (**check the partition numbers again before writing**):

```bash
sudo losetup -Pf --show mac.img
```

Assuming that printed `/dev/loop0`, and that partition 1 of the image is iSC and partition 2 is APFS:

```bash
sudo dd if=/dev/loop0p2 of=/dev/nvme0n1pA bs=4M conv=fsync status=progress
```

```bash
sudo dd if=/dev/loop0p1 of=/dev/nvme0n1pI bs=4M conv=fsync status=progress
```

```bash
sudo losetup -d /dev/loop0
```

It's fine if the APFS container is smaller than the partition: you can grow it online after the first boot (see step 8).

## 5. Per-machine config (serial and disk)

Everything specific to your machine lives in `config/machine.env`. It is listed in `.gitignore`: **never commit it or share it.**

**① Generate a fresh serial, MLB, ECID and MAC prefix** (random but correctly formatted, unique per machine):

```bash
tools/gen-identity.py
```

**② Read the disk layout** (read-only). The script works out the safe write range, the log-ring location and the APFS container UUID:

```bash
sudo tools/detect-disk-layout.py /dev/nvme0n1 --write
```

**③ Fill in the APFS volume UUIDs.** The `mac.conf` from 4.2 step 2 already has both (`ROOT_UUID`, `BOOT_UUID`); you can also run `diskutil apfs list` on a Mac with the image attached:

- `X1E_ROOT_UUID`: the UUID of the `Macintosh HD` volume (Role: System)
- `X1E_BOOT_UUID`: the UUID of the Data volume's Volume Group, which is also the name of the folder under `Preboot/`

Open `config/machine.env` and check that all 10 fields are filled in.

## 6. Build the bootloader and kernel

```bash
tools/fetch-refs.sh
```

```bash
tools/build-unixnu-efi.sh
```

```bash
tools/stage1-kernel/prepare-tree.sh
```

```bash
tools/stage5-wifi/prepare-ath12k.sh
```

```bash
export X1E_MACOS_BUILD=custom
```

```bash
tools/stage1-kc/build-kc-x1e.sh
```

- `fetch-refs.sh` shallow-clones UniXNU, DarwinBoot, Ath12kWifi and the other reference repos into `refs/`.
  - The repos the build reads are pinned to the commits the releases were built from: UniXNU `60f7305`, DarwinBoot `5243c68` (`patches/efi/` only applies there), lenzhang/UniXNU-xiaomipad8pro `223b22c`, NativeMetal `f884d7e` and Ath12kWifi `61c3fac`. `--update` leaves them where they are.
  - `build-unixnu-efi.sh` also pins mu_basecore to `20fa8d2`, and stops if the refs are not at their pinned commits.
- `build-unixnu-efi.sh` produces `build/efi/UniXNU.efi` and `DarwinBoot.efi`.
- `prepare-tree.sh` applies `patches/xnu-x1e/` on top of DroidVM's k27 kernel tree.
- `prepare-ath12k.sh` clones UniXNU/Ath12kWifi at the pinned commit `61c3fac`, applies [Ath12kWifi-x1e-overlay.patch](../../patches/drivers/Ath12kWifi-x1e-overlay.patch) (the AWDL / AirDrop engine and WCN7850 datapath fixes), downloads the locked Linux and wpa_supplicant sources and lays out `build/ath12k/src`. The X1EWifi driver and wpa_supplicant are both built from it.
- `build-kc-x1e.sh` compiles the kernel and every native kext, links them with Apple's kexts into `build/efi/kc-x1e.macho`, and writes the `.adt` (device tree, which carries your serial) and the `.gpuaddon` (Wi-Fi / Bluetooth firmware package).
- `build-kc-x1e.sh` clones Apple's open-source [IONetworkingFamily-188](https://github.com/apple-oss-distributions/IONetworkingFamily/tree/IONetworkingFamily-188) headers into `build/` by itself (APSL; point `IONETWORKING_DIR` at a copy you already have).
- **X1E-78-100 / 16 GB variant (opt-in)**: the default ADT targets the 12-core X1E-78-100 (4+4+4) with 32 GiB DRAM. For the same 12-core X1E-78-100 with 16 GB (Yoga Slim 7x 83ED), set `X1E_SOC=x1e-78-100-16g` before the build command (equivalent to `build_x1e_adt.py --soc x1e-78-100-16g`: 12 MPIDRs, 14 GiB high DRAM, 8P+4E). The matching boot entries keep `cpus=12`; patch 0035 reports `hw.memsize` as exact 16 GiB. Leaving `X1E_SOC` unset keeps the default behavior unchanged.
- **X1P-64-100 / 16 GB variant (opt-in)**: the default ADT targets the 12-core X1E-78-100 (4+4+4) with 32 GiB DRAM. For the 10-core 4+3+3 X1P-64-100 with 16 GB (e.g. Yoga Slim 7 14Q8X9 83ED), set `X1E_SOC=x1p-64-100-16g` before the build command (equivalent to `build_x1e_adt.py --soc x1p-64-100-16g`: 10 MPIDRs, 14 GiB high DRAM, 7P+3E). Per-cluster CPU frequency sampling (`x1e-cpufreq`) and the `x1e-memlat` SCMI masks detect the CPU topology at runtime through `ml_get_cpu_number()`, falling back to the 12-core default when detection fails. On the matching boot entries also change `cpus=12` to `cpus=10` and `x1e-gpu-va-gib=7` to `x1e-gpu-va-gib=4` (16 GB RAM). Leaving `X1E_SOC` unset keeps the default behavior unchanged. A contributor tested the 10-core profile on 26C62 with additional display, NVRAM and ADSP fixes. They reported a WindowServer crash loop on a build with only the profile changes. A clean mainline boot on X1P remains unverified. [Community report #59](https://github.com/sqlsec/Snapdragon-Hackintosh/pull/59)
- USB4 checks the SMEM SoC ID against the build profile. Only the 83ED `X1E_SOC=x1p-64-100-16g` and `X1E_SOC=x1p-64-100-32g` builds accept 615. The default build accepts only 555. Rebuild the KC and ADT together when changing profiles. This check does not read DMI. `local-roundtrip` verifies only the local identity data.
- `X1E_MACOS_BUILD=custom` skips the hash check that only matches the maintainer's own 26C60 trust cache. The trust cache must be from the same macOS build as the system disk, so make it from the IPSW used in 4.2. Keep it in your local `build/`; don't commit or share it:

```bash
tools/build-trustcache.py --ipsw UniversalMac_27.3_26C60_Restore.ipsw
```

  It extracts three trust caches from the IPSW (StaticTrustCache, plus the Cryptex1 SystemOS and AppOS ones) and writes them to `build/efi/kc-x1e.macho.trustcache`.

  The default setup keeps the original MenuBarAgent. If you modified the image in [step 6.2](#dynamic-island), use the command with `--extra` there instead.

> The build scripts refuse to run while a hosted `xnu.ko` is loaded, so a heavy build can't freeze the host.

### 6.1 Optional 26C60 kernel and drivers

After preparing dependencies and the source tree, substitute the following for the default KC build. For an existing tree, back up local edits and recreate it with `FORCE=1 tools/stage1-kernel/prepare-tree.sh` to apply 0040–0042. Extract `kernelcache.release.vma2` from your 27.3 IPSW, decompress the LZFSE payload inside IM4P and save it as `build/26C60/kc-26C60-vma2.bin`. The build checks its SHA-256. For camera support, first export `X1E_CAMERA_LINUX` pointing to a local Linux v7.3.8 source root. The build reads two hardware register specifications and generates tables in the build directory.

```bash
profile=26C60
tools/build-trustcache.py --ipsw UniversalMac_27.3_26C60_Restore.ipsw --out "build/xnu-x1e/$profile/efi/kc-x1e.macho.trustcache"
X1E_KC_PROFILE="$profile" tools/stage1-kc/build-kc-x1e.sh
```

If WindowServer aborts in a loop of about 5 seconds and its crash report names a `b3a8` framebuffer (menu bar blank, no desktop), or if `macos-safe` with the prebuilt `XnuCpuMetal.bundle` shows a black screen with only a cursor on `b3a8` (#102), rebuild with `X1E_ADT_GAMUT=sRGB`. Leave it unset otherwise: the default gamut is Rec2020 on 27.3. The workaround comes from the community (#63, #102) and was not needed for the default GPU entry on our 83ED.

For the control, set `profile` to `26C60-control` and repeat both commands with the input from step 4.1. Each profile writes to `build/xnu-x1e/<profile>/efi/`. Back up as in step 2 and use `sudo tools/deploy-esp.sh --kc-profile 26C60` in step 7 to select the experimental build. To roll back, boot Linux and use the default command with a prepared `legacy` build. The first hardware boot had an unexpected reset. See [measurements](benchmarks.md).

- **Battery**. For charge limits, place `tools/macos/x1e-smc-boot.sh` in `/usr/local/libexec/` and `com.x1e.smc-enable.plist` in `/Library/LaunchDaemons/`, both owned by `root:wheel`. On activation the boot script also writes `SMCMonitorCadence=0` to `/Library/Preferences/com.apple.powerlogd.plist` and restarts `PerfPowerServices`; without it PowerLog polls the SMC stand-in and keeps one core at ~100% (hot CPU, loud fan). After reboot check `system_profiler SPPowerDataType`. To query or adjust charge thresholds from the CLI, compile and ad-hoc sign `clang -O2 -arch arm64 -framework IOKit -framework CoreFoundation -o /usr/local/bin/x1e-battery-set tools/macos/x1e-battery-set.c` on the Yoga. For optional battery history and CPU monitoring, `x1e-powerlog.sh` supports `status`, `enable`, `disable` and `guard 300 60`.
- **Battery**. For charge limits, place `tools/macos/x1e-smc-boot.sh` in `/usr/local/libexec/` and `com.x1e.smc-enable.plist` in `/Library/LaunchDaemons/`, both owned by `root:wheel`. After reboot check `system_profiler SPPowerDataType`. To query or adjust charge thresholds from the CLI, compile and ad-hoc sign `clang -O2 -arch arm64 -o /usr/local/bin/x1e-battery-set tools/macos/x1e-battery-set.c` on the Yoga. For optional battery history and CPU monitoring, `x1e-powerlog.sh` supports `status`, `enable`, `disable` and `guard 300 60`.
- **Cross-OS boot clock & Wi-Fi DHCP**. Qualcomm's PMIC RTC counter does not share its OS wall-clock offset across cold boots or Linux/Windows dual-boot transitions. If macOS boots days behind real time, `timed`'s initial multi-day NTP step can exceed the router's DHCP lease duration and drop `ipconfigd`'s initial Wi-Fi lease. Place `tools/macos/x1e-clock-floor.sh` (`0755`) in `/usr/local/libexec/` and `tools/macos/com.x1e.clock-floor.plist` (`0644`) in `/Library/LaunchDaemons/` (both owned by `root:wheel`) to enforce a monotonic UTC floor (`/private/var/db/x1e-clock-floor.epoch`) at early boot.
- **Camera**. Append `x1e-camera=3` to the chosen boot entry. Run `bash tools/stage5-camera/build-macos.sh` for local preview and `bash tools/stage5-camera/cmio/build.sh` for the extension and installer. Without a paid Apple Developer signing certificate, the following ad-hoc activation flow has been measured on two Yoga 83ED (`26C60`) units:
  1. Keep your default `unixnu.toml` entry (`lp-sip0=2050`) untouched and add a non-default maintenance entry changing only `lp-sip0=2050` to `lp-sip0=2051` (sets `CSR_ALLOW_UNTRUSTED_KEXTS`, allowing `sysextd` to accept ad-hoc signing without enabling `systemextensionsctl developer on`).
  2. To prevent `WindowServer` from aborting in `CASecureIndicatorLayer` when rendering the privacy indicator without an `ExclaveOS` cryptex, mount `/System/Volumes/Preboot` read-write and symlink the stock system framework (no Apple binaries modified; `Preboot` remounts read-only automatically on reboot):
     `sudo ln -s /System/Library/PrivateFrameworks/SILManagerAssets.framework /System/Volumes/Preboot/Cryptexes/ExclaveOS/System/ExclaveKit/System/Library/PrivateFrameworks/SILManagerAssets.framework` (create parent directories with `mkdir -p` first).
  3. Boot the temporary `lp-sip0=2051` entry once, run `"/Applications/X1E Camera Extension.app/Contents/MacOS/X1ECameraInstaller"`, and enable **X1E Camera** in System Settings → General → Login Items & Extensions → Camera Extensions.
  4. Reboot back into the unchanged default `lp-sip0=2050` entry: `systemextensionsctl list` retains `[activated enabled]` and enumerates `X1E FaceTime HD Camera`, with zero permanent SIP downgrade.
- **NPU experiments**. Both 26C60 profiles include the CDSP driver. Run `bash tools/cdsp-npu/build.sh` on Linux with Hexagon LLVM and on an arm64 Mac for the respective components in `build/cdsp-npu/`. Runtime requires local CDSP firmware, the DSP module, the RPC library and a signed `x1e-aned`. `ane_system/install-aned.sh` switches system services and `rollback-aned.sh` reverts the switch. [**Build, deploy and benchmark the Hexagon NPU**](npu.md)

<a id="dynamic-island"></a>

**Waiting across the two GPU queues** is on by default. `x1e-gpu-preempt=3` gives WindowServer the high-priority ring 0, so it can run between two submissions of another program. If it reads a shared surface that the other program is still drawing, blocks of the previous page appear on screen. A submission now checks first whether the other ring has finished writing those pages and waits if it has not: 80 ms at most, or 240 ms while the other ring keeps making progress. If that is not enough, the submission goes ahead; it is never rejected.

The counters are in IORegistry: `X1EGpuRawWaitFromR0` / `FromR1` count the waits, `X1EGpuRawWaitUs` is the total in microseconds, and `X1EGpuRawProceeded` counts submissions that went ahead without the result. If that last number keeps growing, some program is holding the GPU for a long time. To compare, add `x1e-gpu-raw=0` and reboot; that turns the check off. Explicit fences are not affected.

### 6.2 Optional on-demand Dynamic Island (26C60 only)

**Previously measured** on the Yoga Slim 7x with macOS 27.3 and the default `Mac17,11` identity. The small black pill disappears at idle. Activities such as AirDrop and Screen Sharing still appear. Keep the default boot arguments. `x1e-notch-mode` changes panel geometry only. In screenshots from builds 4.95 and 4.96, the number of black pixels protruding above the active pill fell from 48 to 0 (center 145 pixels at `y=16`, all RGB channels below 10).

**Prepare the image on the Mac before writing it in step 4.2.** These steps reproduce the recorded procedure. The new script still needs a hardware retest. Keep the original `mac.img` and trust cache, and work on a copy at `build/mac.img`. For an existing installation use an offline copy of the current system to avoid overwriting your data with a fresh image. Use Python 3 and macOS signing tools that recognize `arm64e.x1`. Run from the repository root and stop on any error.

```bash
hdiutil attach -imagekey diskimage-class=CRawDiskImage -nomount build/mac.img
diskutil apfs list
```

Substitute the newly attached whole image device for `diskN`. For `diskXsY`, choose the volume with the **System** role in the APFS container backed by the image's second partition. Confirm its Physical Store is `diskNs2`. Avoid the host OS and the Data volume. Continue only with a writable image.

```bash
SYS="$PWD/build/island-system"
mkdir -p "$SYS" &&
sudo mount -t apfs -o rw,nobrowse /dev/diskXsY "$SYS" &&
python3 tools/macos/dynamic_island.py --system "$SYS"
```

The [script](../../tools/macos/dynamic_island.py) checks the build, architectures and five original instructions. On a copy, it skips the hardware mask and sets the idle pill's size and corner radius to zero. It signs the entire `.app`, verifies the signature and writes both architectures' CDHashes into one module. Signing the executable alone left `Info.plist` unbound and crashed the menu bar process in testing. Move any previous output directory aside before rerunning.

**Install both re-signed files together in the image.** Verify the result before unmounting. Use the modified image when you resume step 4.2.

```bash
app="${SYS:?}/System/Library/CoreServices/MenuBarAgent.app"
src=build/dynamic-island/MenuBarAgent.app/Contents
python3 tools/macos/dynamic_island.py --system "$SYS" --check &&
sudo install -o root -g wheel -m 755 "$src/MacOS/MenuBarAgent" "$app/Contents/MacOS/MenuBarAgent" &&
sudo install -o root -g wheel -m 644 "$src/_CodeSignature/CodeResources" "$app/Contents/_CodeSignature/CodeResources" &&
codesign --verify --strict --all-architectures "$app"
```

```bash
sudo umount "$SYS" && hdiutil detach /dev/diskN
```

**Build the matching trust cache on the Yoga under Linux.** Copy `MenuBarAgent.module` from the same run to `build/dynamic-island/` in the Linux checkout. Replace the trust cache command in step 6 or 6.1 with the one below. The default `legacy` profile uses `build/efi`. For step 6.1, set `profile` first, change the first line to `out="build/xnu-x1e/$profile/efi"` and run this before building the KC.

```bash
out=build/efi
export X1E_MACOS_BUILD=custom
tools/build-trustcache.py --ipsw UniversalMac_27.3_26C60_Restore.ipsw \
  --extra build/dynamic-island/MenuBarAgent.module \
  --out "$out/kc-x1e.macho.trustcache"
```

Check for `26C60` and `4 modules` in the output. Back up the ESP and GPT as in step 2 and deploy the selected profile as in step 7. Rebuild the cache after each re-sign. Keep the image, app and cache local.

**Verify and roll back.** In Terminal on the Yoga running macOS, expect `26C60`, `Mac17,11` and a process ID, respectively.

```bash
sw_vers -buildVersion
sysctl -n hw.model
pgrep -x MenuBarAgent
```

Start Screen Sharing and check for the activity. Disconnect, wait at least 15 seconds and check the built-in display for the idle state. If the menu bar disappears or you want the idle pill back, restore the original matching `MenuBarAgent.app` offline and restore its original trust cache (or rebuild without this module's `--extra`). Redeploy as in step 7. After an OS update, discard the old patch and module.

<a id="compact-menubar"></a>

### 6.3 Optional: lower the menu bar and keep the Dynamic Island (26C60, 26C62)

**Measured on 26C60** (Yoga Slim 7x, macOS 27.3, `Mac17,11`, 1472×920 HiDPI). The menu bar dropped from 45 to 35 pt. The active card measured about 57×28 pt with 4 pt above it. This step replaces one resource file and uses the existing trust cache.

**Community measurement on 26C62**. The original SVG matched the same SHA-256. With the MenuBarAgent patch already installed, the contributor measured a 35 pt top inset in `NSScreen.visibleFrame` after reboot. WindowServer and MenuBarAgent logged zero new errors in the first five minutes. The activity card still needs a visual check. [Community report #65](https://github.com/sqlsec/Snapdragon-Hackintosh/pull/65)

**How it works.** WindowServer reads the screen shape from the vector image `Eraserhead_1986` in `SystemAppearance.bundle/Contents/Resources/Assets.car`:
- With only an island, the menu bar is fixed at about 92 physical pixels (45 pt).
- With a notch, the menu bar is the notch height plus 1 pt.

The [script](../../tools/macos/compact_menubar.py) adds a notch of about 10.6×7.5 mm to that image, hidden where the island sits. It also shrinks the island to 85% and moves it up inside the new menu bar.

The script reads only your own `Assets.car`. It checks the original vector image by SHA-256, then replaces that one data block in place in a copy. It confirms every other byte is unchanged and writes the result to `build/compact-menubar/`. The repository contains no Apple files, and the output stays local. The script uses macOS's built-in `compression_tool` for LZFSE.

**On the Mac, while preparing the image (before writing the disk in step 4.2).** Attach the `build/mac.img` copy and mount its System volume read-write as in step 6.2, then run the commands below. You can share one mount point with step 6.2.

```bash
SYS="$PWD/build/menubar-system"
mkdir -p "$SYS" &&
sudo mount -t apfs -o rw,nobrowse /dev/diskXsY "$SYS" &&
python3 tools/macos/compact_menubar.py --system "$SYS"
```

```bash
car=System/Library/CoreServices/SystemAppearance.bundle/Contents/Resources/Assets.car
sudo install -o root -g wheel -m 644 build/compact-menubar/Assets.car "${SYS:?}/$car" &&
sudo umount "$SYS" && hdiutil detach /dev/diskN
```

**On an installed machine (in the Yoga's macOS Terminal).** This needs Python 3, which comes with the Command Line Tools. Build the output from the running system, back up the original, replace it and reboot.

With this project's boot setup, `mount -uw /` makes the system volume writable until the next reboot (measured); it is read-only again after the reboot. If that command fails, use the image steps above instead.

```bash
python3 tools/macos/compact_menubar.py --system /
```

Continue only after the tool succeeds. It stages a copy for the current build. The commands below stop if the backup directory for that build already exists. In that case, check the saved original against `original/Assets.car` in `SHA256SUMS` before proceeding.

```bash
car=/System/Library/CoreServices/SystemAppearance.bundle/Contents/Resources/Assets.car
os_build=$(sw_vers -buildVersion) &&
backup="/var/root/SystemAppearance-$os_build-orig" &&
sudo mkdir -m 700 "$backup" &&
sudo cp -p "$car" "$backup/Assets.car" &&
sudo cmp "$car" "$backup/Assets.car" &&
sudo mount -uw / &&
sudo install -o root -g wheel -m 644 build/compact-menubar/Assets.car "$car" &&
sudo reboot
```

**Check and roll back.**
1. After the reboot, the menu bar should be visibly shorter.
2. Start screen sharing or AirDrop and confirm the island's activity card still appears.
3. Run `shasum -a 256` on `$car`. The hash should match the `Assets.car` line in `build/compact-menubar/SHA256SUMS`.

Running the script again on a patched system reports `already patched` and changes nothing.

To restore the original, copy the backup back and reboot:

```bash
car=/System/Library/CoreServices/SystemAppearance.bundle/Contents/Resources/Assets.car
os_build=$(sw_vers -buildVersion) &&
backup="/var/root/SystemAppearance-$os_build-orig" &&
sudo test -f "$backup/Assets.car" &&
sudo mount -uw / &&
sudo install -o root -g wheel -m 644 "$backup/Assets.car" "$car" &&
sudo reboot
```

The restored hash should match the `original/Assets.car` line in `SHA256SUMS`. After a system upgrade, generate fresh output from the new system volume. Options such as `--island-scale` and `--depth` adjust the shape, but only the defaults have been tested.

## 7. Deploy and boot

Deployment checks each entry before writing to the ESP. [DarwinBoot](https://github.com/UniXNU/DarwinBoot/blob/5243c68/DarwinBootPkg/Driver/DarwinBoot.c) accepts up to 1,023 ASCII bytes including spaces. Run `python3 tools/check-bootargs-len.py` to check ahead of time. The `macos-dp` entry has 22 bytes left. For APFS growth, append `x1e-apfs-grow=1` to `macos` for one boot and remove it afterward.

```bash
sudo tools/deploy-esp.sh
```

The script:

1. backs up any existing `EFI/UniXNU/` on the ESP;
2. copies `UniXNU.efi`, `DarwinBoot.efi`, `kc-x1e.macho*` and [config/unixnu.toml](../../config/unixnu.toml), verifying each file's SHA-256;
3. creates a "UniXNU (macOS)" boot entry with `efibootmgr --create-only` (**not added to BootOrder**) and sets a one-time `BootNext`.

Reboot and the UniXNU menu appears:

- **For the first boot, pick `macOS 27 (safe …)`**: CPU rendering, 60 Hz, the fewest drivers.
- Once you're on the desktop and have installed the GPU plugin, switch to the default `macOS 27 (90 Hz, native GPU)`.

The first boot prints a lot of verbose logging; that's expected. To boot macOS again later, run `sudo efibootmgr --bootnext <number>` from Linux, or choose "UniXNU (macOS)" in the firmware boot menu (F12 at power-on).

<a id="incremental-update"></a>

### 7.1 Lossless incremental updates and rollback

For day-to-day updates of the bootloader, kernel collection (`kc-x1e.macho*`), or macOS userland components, use `tools/update.py`. By default every subcommand prints a **read-only plan** comparing installed and candidate SHA-256 digests without writing to disk; add `--execute` to apply changes atomically. APFS `Data`, other OS partitions, and `BootOrder` are never touched.

1. **Incrementally update the ESP bootloader and kernel** (auto-detects the ESP on Linux on the Yoga; pass `--esp <mountpoint> --no-bootnext` from Windows 11 WSL2 or when staging onto an external USB FAT32 drive):

   ```bash
   sudo python3 tools/update.py esp
   sudo python3 tools/update.py esp --execute
   ```

   Before touching the ESP, the tool validates PE32+, `MH_FILESET`, ADT / `GpuAddon` coherence, TrustCache modules, and boot-args length (≤ 1,023 bytes). It skips SHA-256-identical files, backs up the full ESP file tree and primary/backup GPT headers under `build/update-backup/` before writing, updates the kernel bundle (`KC`, ADT, `TrustCache`, `GpuAddon`) and boot menu transactionally (publishing `macos-prev` before replacing live payloads and reusing the verified `EFI/UniXNU/Payloads.prev/` fallback set across interrupted retries), preserves custom `[boot]` settings, unknown user `[[entry]]` blocks, and per-machine parameters (such as `cpus=10`) in `unixnu.toml`, and matches `BootNext` by both target ESP partition GUID and loader path on multi-ESP setups. Pass `--kc-profile 26C60` to deploy an alternate KC profile.
2. **Incrementally update macOS userland components** (`NativeAdrenoMetalV2.bundle`, `X1EAudio.driver`, `x1e-vt-encoderd`, `x1e-bluetool`, `x1e-absentd`, `x1e-dp0d` — locally on the Yoga or remotely over SSH):

   ```bash
   python3 tools/update.py macos --target user@<Yoga IP>
   python3 tools/update.py macos --target user@<Yoga IP> --execute
   ```

3. **One-command rollback**: if a new kernel fails to boot, pick `macOS 27 (previous kernel, rollback)` directly in the UniXNU menu on next boot; to permanently restore the previous ESP or userland snapshot (read-only preview without `--execute`):

   ```bash
   sudo python3 tools/update.py rollback esp --execute
   python3 tools/update.py rollback macos --target user@<Yoga IP> --execute
   ```

   Rolling back from a backup directory (`--from-backup`) restores UniXNU's own files and any other boot files missing from the ESP. Boot files that another system has updated since the backup are left alone.

## 8. After you reach the desktop

### Automatic brightness

The X1E ambient-light sensor uses the ADSP FastRPC `sensor_pd` listener. When battery/QRTR boot initialization is enabled, the display driver schedules listener startup after a short delay and retries the listener and sensor probe every five seconds. Check `sysctl debug.x1e_fastrpc_status` and `sysctl debug.x1e_als_status` if brightness does not respond.

| Item | How |
| --- | --- |
| **Grow APFS** | Add `x1e-apfs-grow=1` to the boot args for one boot; the container grows to fill the partition. **Remove `x1e-apfs-grow=1` from `unixnu.toml` immediately afterward** |
| **Boot-args length limit** | ASCII only, **≤ 1,023 usable bytes** (XNU `BOOT_LINE_LENGTH` = 1,024; `macos-dp` uses 1,001 bytes and the longest entry 1,012 bytes, leaving 11 bytes). Run `python3 tools/check-bootargs-len.py` before appending flags such as `x1e-camera=3` or `x1e-apfs-grow=1` |
| **Disable macOS auto-updates** | To prevent an OS update from breaking your matched `26C60` trustcache and drivers, set `AutomaticDownload`, `AutomaticallyInstallMacOSUpdates`, `ConfigDataInstall`, and `CriticalUpdateInstall` to `0` in `/Library/Preferences/com.apple.SoftwareUpdate.plist` |
| **Fresh Data-volume checks** | When building a fresh disk via step 4.2, verify: (1) `com.apple.watchdogd` is disabled in launchd (missing this causes a `watchdogd exited` panic ~90 s after boot); (2) `CAEnableFramebufferCompression=0`, `CAEnableIOSurfaceCompression=0`, and `CAEnableDeepFramebuffer=0` are set in `/Library/Preferences/com.apple.windowserver.plist` and `.GlobalPreferences.plist` (avoids black screen with cursor only); (3) `x1e-absentd` is installed and signed |
| **GPU acceleration** | On a Mac (Apple Silicon or Intel `x86_64`), run `MAC_HOST=<your Mac> tools/stage4-native-metal/prepare-sources-on-mac.sh` once (fetches NativeMetal `f884d7e` and Mesa `85fda3b`, applies the `v59` and `NativeMetal-x1e-fix-*` patches and builds Mesa; if it says that the source tree needs a refresh after you update the repository, run it again with `--force`), then `MAC_HOST=<your Mac> tools/stage4-native-metal/build-bundle-on-mac.sh` to build `NativeAdrenoMetalV2.bundle`, then install it with `TARGET=user@<Yoga IP> tools/macos/install-native-metal.sh` |
| **External displays / touch monitors** | On a Mac, run `clang -O2 -arch arm64 -o x1e-dp0d tools/stage1-kc/native-display/x1e-dp0d.c`. Copy `x1e-dp0d` and `x1e-display-ready.sh` to `/usr/local/libexec/` on the Yoga and `org.x1e.dp0.plist` and `org.x1e.display-ready.plist` to `/Library/LaunchDaemons/` (owner `root:wheel`), then pick `macOS 27 (90 Hz, native GPU, USB-C displays)` in the boot menu. All 3 USB-C ports drive DP monitors; a touch monitor needs just one cable |
| **Wi-Fi** | In Terminal on the Yoga: `sysctl -b debug.x1e_wifi_install > /tmp/i.sh && sudo sh /tmp/i.sh`, then pick a network from the menu bar |
| **Bluetooth** | On a Mac or in macOS on the Yoga, run `tools/stage5-bt/build-bluetool-macos.sh`, then on the Yoga install `sudo install -o root -g wheel -m 755 build/stage5-bt/x1e-bluetool /usr/local/libexec/x1e-bluetool` (if cross-compiled on Linux, ad-hoc sign on the target with `sudo codesign -s - -f /usr/local/libexec/x1e-bluetool`) and `sudo install -o root -g wheel -m 644 tools/stage5-bt/org.x1e.bluetool.plist /Library/LaunchDaemons/org.x1e.bluetool.plist`, then run `sudo launchctl disable system/com.apple.BlueTool && sudo launchctl bootout system /System/Library/LaunchDaemons/com.apple.BlueTool.plist 2>/dev/null; sudo launchctl enable system/org.x1e.bluetool && sudo launchctl bootstrap system /Library/LaunchDaemons/org.x1e.bluetool.plist && sudo launchctl kickstart -k system/com.apple.bluetoothd` (without this, stock `BlueTool` exits with code `1` and leaves Bluetooth stuck at `Address: NULL / State: Off`) |
| **Audio / sensor firmware** | Copy `/lib/firmware/qcom/x1e80100/LENOVO/83ED/` to `/private/var/firmware/qcom/x1e80100/LENOVO/83ED/` in macOS |
| **Audio HAL / video acceleration** | On a Mac, run `tools/stage1-kc/native-audio/hal/build-hal-on-mac.sh` and `tools/stage1-kc/native-video/daemon/build-daemon-on-mac.sh` |
| **Stand-in daemon & Apple Account (`x1e-absentd`)** | `k27-deny-exec` in `config/unixnu.toml` redirects `mobileactivationd` and `ospredictiond` to `/usr/local/libexec/x1e-absentd` so their Mach service connections close immediately; `/usr/libexec/dasd` is left enabled so DuetActivityScheduler and iCloud Photos sync work. Run `tools/stage4-absentd/build.sh` on a Mac or on the Yoga and install the signed binary with `sudo install -o root -g wheel -m 755 build/stage4-absentd/x1e-absentd /usr/local/libexec/x1e-absentd`; if migrating an older system image where `com.apple.mobileactivationd`, `com.apple.apsd` or `com.apple.fairplayd` were disabled in `launchd`, re-enable them with `sudo launchctl enable` (otherwise `akd` blocks for 60s × 3 waiting on synchronous XPC to `mobileactivationd` during Apple Account sign-in) |
| **Shared Metal shader / PCM cache** | Optional: run `sudo tools/stage4-native-metal/prewarm-ro-pcm-cache.sh` on macOS to pre-seed `/Library/GPUBundles/NativeAdrenoMetal.cache/msl-modules-<osversion>` for sandboxed apps (Chromium/WebKit), and `tools/stage4-native-metal/sync-shared-air-cache.sh` to share compiled IR3 shaders |

<a id="usb4"></a>

### USB4 / Thunderbolt and external displays

For a display alone, install the two display helpers above and select `macos-dp`. For USB4 storage or ThunderboltIP, prepare the 26C60 kernel and trust cache in section 6.1. On Linux, substitute your **read-only** Windows mount for `/mnt/windows-ro` and use the following KC build command in place of the one in 6.1. The firmware stays in the local `build/` directory.

```bash
tools/usb4/extract-uc-fw.sh "/mnt/windows-ro/Windows/System32/drivers/QcUsb4Filter8380.sys"
X1E_KC_PROFILE=26C60 X1E_USB4=1 tools/stage1-kc/build-kc-x1e.sh
python3 tools/check-bootargs-len.py
```

Keep the default `WIFI_ADDON=1` to package the USB4 microcontroller firmware. The build runs `verify_26c60.py --usb4-u1`. Deploy the matching KC, ADT, trust cache and GPU addon together as described in section 7. Install the audio and sensor firmware for ADSP and the display helpers above. Choose `macos-usb4` in the boot menu. It includes `x1e-usb4=7` and the DP settings, using 1012 of the 1023 available bytes.

**120 Hz on 4K-class displays.** `macos-dp` and `macos-usb4` include `x1e-dpr=2`. When a display and cable support HBR3 on four lanes and offer a mode that HBR2 cannot carry, the display starts at that rate. The 60 Hz mode stays available in System Settings. A mode that does not fit 24 bpp runs at 6 bits per channel with dithering. If the advertised timing needs more than the display engine can supply, the driver keeps the resolution and rate and shortens the blanking interval, which the display did not advertise. A failed start falls back to HBR2 until the next plug-in. Some apps animate at the refresh rate of the main display. Setting the external display as main brings them to about 120 fps. If the picture is unstable, select 60 Hz or change the argument to `x1e-dpr=1`, which keeps the link at HBR2. [Measurements](benchmarks.md#release-26c60)

**Check the connection on macOS.** Port 0 is upper left, Port 1 lower left and Port 2 on the right. Plug the monitor directly into USB-C. To switch to storage, unplug the monitor and connect the enclosure. Eject the entire external drive and wait for all volumes to disappear before switching back.

```bash
sysctl debug.x1e_typec_status debug.x1e_dp0_status
sysctl -n debug.x1e_usb4_status
diskutil list external
system_profiler SPDisplaysDataType
```

For the tested ASM246x enclosure with a WD Blue SN570, look for `m=4` on the selected port, `ds=1`, `spd=40G` and `link=G3x4`. Check that the expected volumes mounted in Finder. The last speed can remain visible after disconnect. A display reports `m=2`, `hpd=1` and its current resolution and refresh rate. [Test results](benchmarks.md#dec23)

With Python 3 on the Yoga, `python3 tools/usb4/check_panel.py` compares the Thunderbolt tree in IORegistry with System Information and reports counts only. Add `--require-device` to check an enclosure or `--require-peer` to check a direct ThunderboltIP link.

**ASM246x enclosure appears after a reconnect but its disk is missing.** On P0 and P1, if the USB4 router is `174c:2463` and the first scan finds only two `1b21:2463` PCIe bridges, the driver checks `03:00.0` every 50 ms for up to 30 attempts. It configures the NVMe endpoint only after two matching observations with the same connection generation and route. Check the disk and mounted volumes with `diskutil list external` and Finder. Neither `spd=40G` nor an enclosure in the Thunderbolt panel confirms that the disk is ready. P2 retains its existing behavior.

If USB4 startup fails, leave that port free and use a working port for the display. To return to DP alone, choose `macos-dp` at the next boot. The build defaults to `X1E_USB4=0`. Hardware experiments such as manual register writes and forced link drops require a separate build with `X1E_USB4_LAB=1` alongside `X1E_USB4=1`.

## 9. Recovery and troubleshooting

- **Metal shader or Clang PCM cache troubleshooting**: sandboxed browsers store compiled MSL/IR3 shaders inside `<app cache>/com.apple.metal/x1e-nmv2-v1/` and reuse `/Library/GPUBundles/NativeAdrenoMetal.cache/msl-modules-<osversion>` read-only. Set `NATIVE_METAL_DISABLE_RO_PCM=1` to bypass the shared read-only PCM cache or `NATIVE_METAL_DISABLE_DISK_CACHE=1` to disable persistent shader caching for diagnostics.
- **Legacy `.metallib` (LLVM Bitcode v1) compatibility**: `prepare-air-sources.py` now parses module-level `BLK_VALUE_SYMTAB` (`VST_CODE_ENTRY` and `VST_CODE_FNENTRY`) in `bitcode_reader.cpp`, allowing apps shipping precompiled Bitcode v1 `.metallib` archives from older Xcode releases (such as Telegram.app) to resolve shader function and global names via `newFunctionWithName:`. Bitcode v2 (`STRTAB`) libraries are unchanged and no new toggle is required.
- **Parallel Metal AIR-to-IR3 shader compiler tuning**: `NativeAdrenoMetalV2` defaults to 4 parallel AIR-to-IR3 compiler workers (`NATIVE_METAL_AIR_COMPILER_WORKERS=1..8`) and overlaps cold vertex/fragment stage compilation. Set `NATIVE_METAL_AIR_COMPILER_WORKERS=1` to serialize compilation for debugging, or `NATIVE_METAL_AIR_COMPILER_IDLE_MS=<ms>` to tune idle worker teardown.
- **Photos quits on launch or shows blank thumbnails ([community measurement #5](https://github.com/sqlsec/Snapdragon-Hackintosh/issues/5))**. `main` includes Photos/Color XR extended-range pixel fixes (PR #10, `b7acd86`), and the opt-in `X1E_PHOTOS_XR=1` build now also fixes blank All Photos / Months / Years thumbnails and speeds up NEON 554 writeback under Color LCD (see [Photos XR notes](../../tools/stage4-native-metal/photos/README.en.md); default remains `X1E_PHOTOS_XR=0`). On older builds encountering `unsupported extended range format`, temporarily switch the internal display from Color LCD to sRGB IEC61966-2.1, launch Photos, and decline window restoration.
- **16 GiB / X1E-78-100 83ED (community measurement)**: a Yoga Slim 7x (83ED, X1E-78-100, 12-core 4+4+4, 16 GB) builds its ADT with `X1E_SOC=x1e-78-100-16g` (`dram-base=0x880000000`, `dram-size=0x380000000`, 12 MPIDRs, 8P+4E), keeps `cpus=12`, and reports `hw.memsize = 17,179,869,184`; patch 0035 rounds `hw.memsize` / `mem_actual` to 16 GiB for the 12–16 GiB range. The 16 GiB Slim 7x physical DRAM range is `0x800000000 .. 0xC00000000` (32 GiB spans `0x800000000 .. 0x1000000000`).
- **16 GiB / X1P-64-100 83ED (community measurement)**: a Yoga Slim 7 14Q8X9 (83ED, X1P-64-100, 10-core 4+3+3, 16 GB) builds its ADT with `X1E_SOC=x1p-64-100-16g` (`dram-base=0x880000000`, `dram-size=0x380000000`, 10 MPIDRs, 7P+3E) and boots with `cpus=10` and `x1e-gpu-va-gib=4`; patch 0035 rounds `hw.memsize` / `mem_actual` to 16 GiB for the 12–16 GiB range. For the 16 GiB Slim 7x physical DRAM range see [community measurement #9](https://github.com/sqlsec/Snapdragon-Hackintosh/issues/9) (`0x800000000 .. 0xC00000000`; 32 GiB spans `0x800000000 .. 0x1000000000`).
- **Other boards ([porting discussion #7](https://github.com/sqlsec/Snapdragon-Hackintosh/issues/7))**. Run `python3 tools/board-info.py` on Linux for board, CPU topology, NVMe controller and panel modes. The default ADT still targets the 12-core X1E-78-100 and 32 GiB layout of the 83ED; select a built-in profile with `build_x1e_adt.py --soc` or override it with `--mpidrs`, `--dram-base`, `--dram-size` and `--ecore-count`. X1P-42-100 and other porting reports are tracked in #7.

- **Clock stays at `2026-12-02` after cold boot (measured)**. Without hardware RTC readback, `ArmDTPlatform` boots with a `2026-12-02` floor until `timed` syncs via NTP. If a local proxy runs in **TUN + Fake-IP** mode, bypass UDP 123 (`DST-PORT,123,DIRECT`) and add `time.apple.com`, `time.asia.apple.com`, `time.euro.apple.com`, and `time*.g.aaplimg.com` to `fake-ip-filter`; otherwise NTP times out on Fake-IP addresses.
- **Changing the login password in System Settings fails with error `5103` (measured)**. Without an Apple SEP, `SecureToken` is unavailable; this is a known platform limitation rather than a broken install.
  If a new account, or one whose password was changed, is always told that the password is wrong, run `sudo bash tools/macos/x1e-fix-user.sh NAME` from an administrator account and enter a new password. The script backs up the record first and puts it back when it fails. Its messages are in Chinese.
- **Apple Account sign-in hangs and times out (`akd` -7029) or iCloud Photos does not sync ([community measurement #69](https://github.com/sqlsec/Snapdragon-Hackintosh/issues/69))**. The Wi-Fi driver must publish en0 link quality; check with `echo 'show State:/Network/Interface/en0/LinkQuality' | scutil` (expect 20, 50, or 100, not missing or -2). iCloud Photos also needs DuetActivityScheduler: keep `/usr/libexec/dasd` out of `k27-deny-exec` (the default `config/unixnu.toml` does).
- **Expected non-fatal boot behavior**. Cold-boot Wi-Fi auto-join takes ~90–100 s; an occasional `locationd` boot crash report (automatically restarted) and `MTLAssetUpgraderD` / `akd BAA failed` log entries are benign.
- **Large `PROT_NONE` anonymous `mmap()` natural alignment (39-bit VA)**: Patch `0051-x1e-large-anon-mmap-natural-align.patch` naturally aligns non-fixed 64-bit `PROT_NONE` anonymous `mmap()` requests `>= 256 MiB` to their largest power-of-two size divisor (capped at 128 GiB), with bounded halving fallback down to the stock 16 KiB floor so fragmented address spaces never hit false `ENOMEM`. This prevents Chromium/Electron/V8/Oilpan/PartitionAlloc 2x over-allocation from exhausting the 448 GiB VA space. To revert to stock allocation behavior at runtime, run `sudo sysctl -w debug.x1e_mmap_large_align=0` (`sysctl debug.x1e_mmap_large_align_hits` reports alignment hits).
- **macOS hangs or the screen stays black**: hold the power button to switch off. The next power-on follows your normal BootOrder back to Windows or Linux.
- **Read the kernel log from the last boot**: the macOS drivers write their log into a 512 KiB ring at the end of the iSC partition. From Linux:

```bash
sudo tools/fetch-xnu-log.sh
```

- **Boot entries got messed up**: restore the ESP and entries using the `RESTORE.md` in your backup.
- **Remove macOS**: delete `EFI/UniXNU/` from the ESP, delete the UniXNU entry with `efibootmgr -b <number> -B`, then delete the APFS and iSC partitions.

When you open an issue, attach the `fetch-xnu-log.sh` output and your macOS version, **with serials and UUIDs removed**.
