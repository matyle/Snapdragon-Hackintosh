# 安装教程

**简体中文** · [繁體中文](../zh-TW/install.md) · [English](../en/install.md)

本教程带你在联想 Yoga Slim 7x 上从零构建并启动 macOS 27。熟悉 Linux 命令行的话，第一次完整走完大约需要半天，其中大部分时间花在下载和编译上。

> [!WARNING]
> - **只在备用机上实验**。下面的操作会改分区表和 EFI 系统分区（ESP），出错可能导致系统无法启动或数据丢失。
> - 全程**不写固件分区**，**不改 BootOrder**，每次只用一次性的 `BootNext` 启动 macOS。下次重启会自动回到原来的系统。
> - 项目不分发任何 Apple 系统文件或厂商固件。IPSW 需要你自己从 Apple 获取，固件取自你本机的 Linux / Windows。

## 目录

1. [准备工作](#1-准备工作)
2. [备份与恢复路径](#2-备份与恢复路径)
3. [给 macOS 分区](#3-给-macos-分区)
4. [准备工具链、内核缓存和系统盘](#4-准备工具链内核缓存和系统盘)
5. [生成本机配置（序列号与磁盘）](#5-生成本机配置序列号与磁盘)
6. [构建引导器与内核](#6-构建引导器与内核)
   - [6.2 灵动岛按需显示](#dynamic-island)
   - [6.3 压低菜单栏](#compact-menubar)
7. [部署并启动](#7-部署并启动)
   - [7.1 无损增量更新与回退](#incremental-update)
8. [进入桌面后的设置](#8-进入桌面后的设置)
9. [恢复与排错](#9-恢复与排错)

---

## 1. 准备工作

### 硬件

| 项目 | 要求 |
| --- | --- |
| 笔记本 | 联想 Yoga Slim 7x Gen 9（型号 **83ED**，国内名 YOGA Air 14s 骁龙版），X1E-78-100（12 核 / 32 GB 默认配置；16 GB 用 `X1E_SOC=x1e-78-100-16g`）。同型号 83ED 的 **X1P-64-100（10 核 4+3+3 / 16 GB）** 可用 `X1E_SOC=x1p-64-100-16g` 构建，见第 6 节；其他内存 / 核心组合未验证 |
| 存储 | NVMe 上至少 **100 GB** 未分配空间给 macOS（仅够最小验证，日常装软件建议 **≥ 200 GB**），Linux 侧另需约 **60 GB** 存放构建产物 |
| Mac | 一台 Apple 芯片 Mac：制作系统盘（第 4.2 步）必须用到，之后还用来编译 GPU Metal 插件、音频 HAL 插件和视频守护进程 |
| 可选 | 一个 USB-C 有线网卡（方便调试） |

### 软件

- Yoga 上保留 **Windows 11**，另装一个 **aarch64 Linux**（Arch / Omarchy、Ubuntu、Fedora 都可以），用 Limine、systemd-boot 或 GRUB 引导。之后所有命令都在这个 Linux 里执行。如果不想在 Yoga 本机划出第三个 Linux 分区，也可以仅保留 Windows 11 + macOS，在另一台 Linux / WSL2 主机上完成编译，再通过 Ubuntu Live U 盘部署到 ESP。
- Linux 软件包：`git`、`clang`、`lld`、`llvm`、`python3`、`make`、`patch`、`gptfdisk`（提供 `sgdisk`）、`efibootmgr`、`rsync`，以及 `uuid` 开发头文件。
- `/lib/firmware` 中需要有本机固件（项目只在本地读取，不会分发）：
  - `qcom/gen70500_gmu.bin`、`qcom/gen70500_sqe.fw`（GPU，来自 linux-firmware。只有 `.zst` 压缩版也可以，构建时用 `zstd` 解压；缺少任何一个 GPU 固件，构建会报错停下）
  - `qcom/x1e80100/LENOVO/83ED/`（GPU ZAP、ADSP、CDSP 等，来自发行版的 X1E 支持包，或从 Windows 驱动中提取）
  - `ath12k/WCN7850/hw2.0/` 和 `qca/`（Wi-Fi / 蓝牙，来自 linux-firmware）
- macOS **27.3（26C60）** UniversalMac IPSW。本项目实测基线为 **26C60**（[Issue #11](https://github.com/sqlsec/Snapdragon-Hackintosh/issues/11) 已反馈 `ipsw.me` 当前 `27.3` 默认返回 `26C62`）。若使用 `26C62` 等其他小版本：务必使用同一版本 IPSW 配套生成 `trustcache`（设置 `X1E_MACOS_BUILD=custom`）并核对 `vma2` 内核缓存与符号，不要与 `26C60` 产物混用。可用 [blacktop/ipsw](https://github.com/blacktop/ipsw) 查询最新下载地址：

```bash
ipsw download ipsw --macos --version 27.3 --urls
```

## 2. 备份与恢复路径

开始之前，先确认**至少有一个系统**能通过 Windows Boot Manager 或 Linux 引导器正常启动，再备份 ESP、GPT 和 UEFI 启动项：

```bash
git clone https://github.com/sqlsec/Snapdragon-Hackintosh.git ~/Snapdragon-Hackintosh
```

```bash
cd ~/Snapdragon-Hackintosh && sudo tools/backup-boot.sh
```

备份默认放在 `~/boot-backups/<时间>/`，里面有 `RESTORE.md`，写明了恢复命令。**把整个目录复制到另一台设备上。**

## 3. 给 macOS 分区

1. 如果 Windows 开了 BitLocker，先**暂停 BitLocker**。然后在 Windows 的“磁盘管理”里压缩 C 盘，腾出至少 100 GB 未分配空间。
2. 回到 Linux，确认未分配空间的位置：

```bash
sudo sgdisk -p /dev/nvme0n1
```

3. 在这段空间里依次新建两个分区：先是 APFS 分区，紧接着是 **501 MiB** 的 iSC 分区。iSC 分区前 500 MiB 放 iBootSystemContainer，最后 1 MiB 留给内核日志环。两个分区必须相邻，中间不能夹别的分区。下面的例子给 APFS 分 100 GiB：

```bash
sudo sgdisk -n 0:0:+100G -t 0:7C3457EF-0000-11AA-AA11-00306543ECAC -c 0:"macOS" /dev/nvme0n1
```

```bash
sudo sgdisk -n 0:0:+501M -t 0:69646961-6700-11AA-AA11-00306543ECAC -c 0:"iSC" /dev/nvme0n1
```

4. 再看一次分区表，记下新分区的编号（下文用 `pA` 表示 APFS 分区，`pI` 表示 iSC 分区）：

```bash
lsblk -o NAME,SIZE,PARTTYPENAME,PARTLABEL /dev/nvme0n1
```

> [!NOTE]
> 内置盘的 NVMe 驱动只允许写入**这两个 Apple 分区**，而且写入范围必须落在第 5 步算出的安全区间内。其他所有写入（Windows、Linux、ESP、GPT）都会在驱动里被拒绝。

## 4. 准备工具链、内核缓存和系统盘

这一步有两个来源：工具链和 Apple 内核缓存来自 DroidVM（Linux 上），系统盘来自一台 Apple Silicon Mac 上的 Apple 安装器。

### 4.1 工具链与内核缓存（DroidVM）

内核编译器、Kernel Collection 链接器和 IPSW 解包工具都来自 [macOS-DroidVM](https://github.com/Droid-VM/macOS-DroidVM)。本项目默认它在 `~/Documents/Github/xnulinux-dvm`，放在别处的话请设置 `DVM_DIR`。

```bash
git clone https://github.com/Droid-VM/macOS-DroidVM.git ~/Documents/Github/xnulinux-dvm
```

按 DroidVM 仓库的 `REPO-LAYOUT.md` 完成下面两步：

| 步骤 | DroidVM 命令 | 本项目用到的产物 |
| --- | --- | --- |
| 构建环境 | `scripts/setup-env.py toolchain`、`x12377`、`sources` | `toolchains/`、`out/x12377/`、`out/k27/xnu` |
| Apple 内核缓存 | `scripts/product.py inputs`，用 DroidVM 自带的 `configs/macos-27.2-26B123.json` | `out/kc/kc27.bin` |

- 默认 `legacy` 使用 27.2（26B123）vma2 驱动搭配 27.3 系统盘。实验配置 `26C60` 使用同版 27.3 驱动，`26C60-control` 用 27.2 驱动做对照。
- DroidVM 仓库没有许可证，本项目不分发它的代码或补丁。维护者机器上对它的本地改动只是宿主环境适配：改用发行版自带 LLVM 的路径、不装 Darling / AppleClang、给较新的 clang 加 `-Wno-unused-but-set-global`。KC 保留哪些 Apple kext（`tools/stage1-kc/kc-keep-x1e.txt`）和 `__BOOTDATA` 段布局由 `build-kc-x1e.sh` 自己处理，不需要改 DroidVM 的 `kc-keep.txt` 或 `kc27-layout.py`。

### 4.2 系统盘（在 Apple Silicon Mac 上制作）

系统盘**不是**用 DroidVM 的 `product.py disk` 做的。维护者的做法（实测）：

1. 在 Mac 上用你自己下载的 `UniversalMac_27.3_26C60_Restore.ipsw` 通过 [tart](https://github.com/cirruslabs/tart) 安装一台虚拟机。这走的是 Apple 自己的安装器（Virtualization.framework），磁盘大小不要超过第 3 步的 `pA`：

   ```bash
   tart create x1e-mac --from-ipsw UniversalMac_27.3_26C60_Restore.ipsw --disk-size 100
   ```

   装出的 `~/.tart/vms/x1e-mac/disk.img` 是完整的 Apple Silicon 布局：第 1 个分区是 iBootSystemContainer（里面有 iSCPreboot、xART、Hardware 三个卷，都由 Apple 安装器生成，本项目不自己造），第 2 个分区是主 APFS 容器（System、Data、带 cryptex 的 Preboot），第 3 个分区是 Recovery（不需要）。维护者最初装的是更早的版本，后来在 Mac 上离线升级到 26C60；直接用 26C60 的 IPSW 安装应得到同样的结果（推断）。
2. 用 [xnulinux](https://github.com/AFK-surf/xnulinux) 的 `scripts/mk-macvm-disk.sh`（GPL-2.0，在 Mac 上运行）定制 Data 卷：本地用户与自动登录、跳过设置助理、关掉没有对应硬件的守护进程、把 cryptex 内容放到 dyld 不嫁接也能找到的位置等。`SRC=~/.tart/vms/x1e-mac/disk.img` 指定输入，产物是 `../macvm/mac.img`，同目录的 `mac.conf` 里有第 5 步要用的 `ROOT_UUID` 和 `BOOT_UUID`。这个脚本是为 xnulinux 的 hosted 场景写的：它需要 `GPU=` 指向一个 CPU Metal bundle（xnulinux 的 `gpu/xnu-cpu-metal`），最后几行会把镜像传进 xnulinux 虚拟机，没有那台虚拟机时这几行会失败，此时 `mac.img` 和 `mac.conf` 已经写好，可以忽略。

   > 如需[灵动岛按需显示](#dynamic-island)，在复制镜像前完成第 6.2 节的 Mac 操作。

3. 把 `mac.img` 拷到 Yoga 的 Linux 上，写入第 3 步建好的分区（**写之前务必再核对一次分区编号**）：

```bash
sudo losetup -Pf --show mac.img
```

假设上面输出 `/dev/loop0`，镜像里第 1 个分区是 iSC，第 2 个是 APFS：

```bash
sudo dd if=/dev/loop0p2 of=/dev/nvme0n1pA bs=4M conv=fsync status=progress
```

```bash
sudo dd if=/dev/loop0p1 of=/dev/nvme0n1pI bs=4M conv=fsync status=progress
```

```bash
sudo losetup -d /dev/loop0
```

APFS 容器比分区小没关系，第一次进入桌面后可以在线扩容（见第 8 步）。

## 5. 生成本机配置（序列号与磁盘）

本机专属的配置都放在 `config/machine.env` 里。这个文件已在 `.gitignore` 中，**不要提交，也不要分享给别人**。

**① 生成全新的序列号、MLB、ECID 和 MAC 前缀**（随机生成，格式合法，每台机器都不一样）：

```bash
tools/gen-identity.py
```

**② 读取磁盘布局**（只读）。脚本会算出安全写入区间、日志环位置和 APFS 容器 UUID：

```bash
sudo tools/detect-disk-layout.py /dev/nvme0n1 --write
```

**③ 填入 APFS 卷 UUID。** 4.2 第 2 步生成的 `mac.conf` 里已经有这两个值（`ROOT_UUID`、`BOOT_UUID`）；也可以在挂载了这个镜像的 Mac 上运行 `diskutil apfs list` 查看：

- `X1E_ROOT_UUID`：`Macintosh HD`（Role: System）卷的 UUID
- `X1E_BOOT_UUID`：Data 卷所在卷组（Volume Group）的 UUID，也就是 `Preboot/` 下那个目录的名字

打开 `config/machine.env`，确认 10 个字段都已填好。

## 6. 构建引导器与内核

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

- `fetch-refs.sh` 浅克隆 UniXNU、DarwinBoot、Ath12kWifi 等参考仓库，放到 `refs/`。构建要用的几个固定在发布版本所用的提交上：UniXNU `60f7305`、DarwinBoot `5243c68`（`patches/efi/` 只能打在这个提交上）、lenzhang/UniXNU-xiaomipad8pro `223b22c`、NativeMetal `f884d7e`、Ath12kWifi `61c3fac`；`--update` 不会移动它们。`build-unixnu-efi.sh` 另外把 mu_basecore 固定在 `20fa8d2`，并在 refs 不在固定提交时停下。
- `build-unixnu-efi.sh` 生成 `build/efi/UniXNU.efi` 和 `DarwinBoot.efi`。
- `prepare-tree.sh` 把 `patches/xnu-x1e/` 打到 DroidVM 的 k27 内核树上。
- `prepare-ath12k.sh` 克隆 UniXNU/Ath12kWifi 的固定提交 `61c3fac`，打上 [Ath12kWifi-x1e-overlay.patch](../../patches/drivers/Ath12kWifi-x1e-overlay.patch)（AWDL / 隔空投送引擎和 WCN7850 数据通路修复），再下载锁定版本的 Linux、wpa_supplicant 源码，生成 `build/ath12k/src`。Wi-Fi 驱动 X1EWifi 和 wpa_supplicant 都从这里编译。
- `build-kc-x1e.sh` 编译内核和全部原生 kext，再与 Apple kext 链接成 `build/efi/kc-x1e.macho`，同时生成 `.adt`（设备树，包含你的序列号）和 `.gpuaddon`（Wi-Fi / 蓝牙固件包）。
- `build-kc-x1e.sh` 会自动把 Apple 开源的 [IONetworkingFamily-188](https://github.com/apple-oss-distributions/IONetworkingFamily/tree/IONetworkingFamily-188) 头文件克隆到 `build/`（APSL；已有副本可用 `IONETWORKING_DIR` 指定）。
- **X1E-78-100 / 16 GB 机型（可选配置）**：默认 ADT 按 12 核 X1E-78-100（4+4+4）和 32 GiB DRAM 生成。若是同款 12 核 X1E-78-100 搭配 16 GB（Yoga Slim 7x 83ED），在构建命令前设置 `X1E_SOC=x1e-78-100-16g`（等价于 `build_x1e_adt.py --soc x1e-78-100-16g`：12 个 MPIDR、14 GiB 高 DRAM、8P+4E）。对应启动项保持 `cpus=12`；补丁 0035 会把 `hw.memsize` 报告为精确 16 GiB。不设置 `X1E_SOC` 时默认行为不变。
- **X1P-64-100 / 16 GB 机型（可选配置）**：默认 ADT 按 12 核 X1E-78-100（4+4+4）和 32 GiB DRAM 生成。若是 10 核 4+3+3 的 X1P-64-100 + 16 GB（如 Yoga Slim 7 14Q8X9 83ED），在构建命令前设置 `X1E_SOC=x1p-64-100-16g`（等价于 `build_x1e_adt.py --soc x1p-64-100-16g`：10 个 MPIDR、14 GiB 高 DRAM、7P+3E）。CPU 调频的利用率分簇取样（`x1e-cpufreq`）和内存调频（`x1e-memlat`）的 SCMI 掩码会在运行时通过 `ml_get_cpu_number()` 探测 CPU 拓扑，探测失败时回退 12 核默认。对应启动项还需把 `cpus=12` 改为 `cpus=10`，并把 `x1e-gpu-va-gib=7` 改为 `x1e-gpu-va-gib=4`（16 GB 内存）；不设置 `X1E_SOC` 时行为不变。 贡献者在 26C62 上测试的 10 核构建还包含本地显示、NVRAM 和 ADSP 修复。仅合入机型适配时曾出现 WindowServer 循环崩溃。纯主线构建在 X1P 上的启动仍待验证。[社区实测 #59](https://github.com/sqlsec/Snapdragon-Hackintosh/pull/59)
- USB4 身份校验按构建配置匹配 SMEM 中的 SoC ID。仅 83ED 的 `X1E_SOC=x1p-64-100-16g` 和 `X1E_SOC=x1p-64-100-32g` 构建接受 615，默认构建只接受 555。更换配置时一同重建 KC 和 ADT。此检查不读取 DMI，`local-roundtrip` 仅确认本地身份数据往返校验成功。
- `X1E_MACOS_BUILD=custom` 跳过只对维护者那份 26C60 信任缓存的哈希校验。信任缓存要和系统盘是同一个 macOS 版本，用 4.2 里那个 IPSW 生成（只在本机 `build/` 里用，不要提交或分享）：

```bash
tools/build-trustcache.py --ipsw UniversalMac_27.3_26C60_Restore.ipsw
```

  工具从 IPSW 提取 StaticTrustCache 和 Cryptex1 的 SystemOS、AppOS 两个信任缓存，写入 `build/efi/kc-x1e.macho.trustcache`。默认保留原版 MenuBarAgent。若已按[第 6.2 节](#dynamic-island)修改镜像，请改用该节带 `--extra` 的命令。

> 构建脚本检测到 hosted `xnu.ko` 正在运行时会拒绝编译，防止把宿主机卡死。

### 6.1 可选的 26C60 内核与驱动

完成依赖和源码树准备后，以下步骤可替换默认 KC 构建。旧源码树需先备份本地改动，再用 `FORCE=1 tools/stage1-kernel/prepare-tree.sh` 重建，确保打入 0040–0042。从自备 27.3 IPSW 解出 `kernelcache.release.vma2`，解开 IM4P 内的 LZFSE 数据，存为 `build/26C60/kc-26C60-vma2.bin`。构建时校验 SHA-256。需要相机时，先把 `X1E_CAMERA_LINUX` 导出为本地 Linux v7.3.8 源码根目录，构建脚本只读取两组硬件寄存器规格，在构建目录生成表。

```bash
profile=26C60
tools/build-trustcache.py --ipsw UniversalMac_27.3_26C60_Restore.ipsw --out "build/xnu-x1e/$profile/efi/kc-x1e.macho.trustcache"
X1E_KC_PROFILE="$profile" tools/stage1-kc/build-kc-x1e.sh
```

如果 WindowServer 每约 5 秒中止一次，崩溃报告提到 `b3a8` 帧缓冲（菜单栏空白、没有桌面），或使用预编译 `XnuCpuMetal.bundle` 启动 `macos-safe` 时出现 `b3a8` 黑屏仅见鼠标（#102），用 `X1E_ADT_GAMUT=sRGB` 重新构建。其他情况不要设置，27.3 默认色域是 Rec2020。这个办法来自社区（#63、#102），我们的 83ED 在默认 GPU 启动项下不需要。

`26C60-control` 对照组使用步骤 4.1 的输入。将 `profile` 改为该值，重新生成配套信任缓存并构建。各组产物分别位于 `build/xnu-x1e/<profile>/efi/`。部署前按步骤 2 备份，在步骤 7 用 `sudo tools/deploy-esp.sh --kc-profile 26C60` 选择实验组。回退时从 Linux 用默认命令部署已备好的 `legacy` 套件。首次上机曾意外复位，详见[实测记录](benchmarks.md)。

- **电池**。充电上限需将 `tools/macos/x1e-smc-boot.sh` 放到 `/usr/local/libexec/`，配套的 `com.x1e.smc-enable.plist` 放到 `/Library/LaunchDaemons/`，两者归 `root:wheel`。自启脚本激活 SMC 时还会写入 `SMCMonitorCadence=0`（`/Library/Preferences/com.apple.powerlogd.plist`）并重启 `PerfPowerServices`，否则 PowerLog 轮询 SMC 仿真会占满一个核（CPU 发热、风扇常转）。重启后检查 `system_profiler SPPowerDataType`。如需命令行读写限充阈值，可在 Yoga 上编译 `clang -O2 -arch arm64 -framework IOKit -framework CoreFoundation -o /usr/local/bin/x1e-battery-set tools/macos/x1e-battery-set.c` 并做 ad-hoc 签名。`x1e-powerlog.sh` 提供 `status`、`enable`、`disable`、`guard 300 60`，用于可选的历史记录和 CPU 监测。
- **电池**。充电上限需将 `tools/macos/x1e-smc-boot.sh` 放到 `/usr/local/libexec/`，配套的 `com.x1e.smc-enable.plist` 放到 `/Library/LaunchDaemons/`，两者归 `root:wheel`。重启后检查 `system_profiler SPPowerDataType`。如需命令行读写限充阈值，可在 Yoga 上编译 `clang -O2 -arch arm64 -o /usr/local/bin/x1e-battery-set tools/macos/x1e-battery-set.c` 并做 ad-hoc 签名。`x1e-powerlog.sh` 提供 `status`、`enable`、`disable`、`guard 300 60`，用于可选的历史记录和 CPU 监测。
- **跨系统时钟保底与开机 Wi-Fi DHCP 稳定**。高通 PMIC RTC 只读计数器在冷启动或 Linux/Windows 双系统切换间不共享系统墙钟偏移；若 macOS 开机初始时间落后实际时间数天，`timed` 首次大幅向前跳变会超过路由器 DHCP 租期，导致开机首次获取的 Wi-Fi 租约失效掉线。将 `tools/macos/x1e-clock-floor.sh`（`0755`）放入 `/usr/local/libexec/`，配套的 `tools/macos/com.x1e.clock-floor.plist`（`0644`）放入 `/Library/LaunchDaemons/`（均归 `root:wheel`），可在开机早期维持单调递增 UTC 时钟下限（`/private/var/db/x1e-clock-floor.epoch`）。
- **摄像头**。在所选启动项追加 `x1e-camera=3`。用 `bash tools/stage5-camera/build-macos.sh` 构建本地预览，`bash tools/stage5-camera/cmio/build.sh` 构建扩展和安装器。若没有 Apple 付费开发者签名环境，已在两台 83ED（`26C60`）实测可行的免开发者账号激活流程如下：
  1. 在 `unixnu.toml` 保留原默认项（`lp-sip0=2050`）不变，另增一条非默认临时维护项，仅将 `lp-sip0=2050` 改为 `lp-sip0=2051`（放开 `CSR_ALLOW_UNTRUSTED_KEXTS` 单个 bit，使 `sysextd` 放行 ad-hoc 签名，无需开启 `systemextensionsctl developer on`）。
  2. 为避免系统相机激活后 `WindowServer` 渲染隐私指示灯（`CASecureIndicatorLayer`）因缺少 `ExclaveOS` 资产而崩溃，挂载 `/System/Volumes/Preboot` 可写并补建软链接指向系统自带原版框架（重启后 `Preboot` 自动恢复只读，不修改任何 Apple 二进制）：
     `sudo ln -s /System/Library/PrivateFrameworks/SILManagerAssets.framework /System/Volumes/Preboot/Cryptexes/ExclaveOS/System/ExclaveKit/System/Library/PrivateFrameworks/SILManagerAssets.framework`（先 `mkdir -p` 创建父目录）。
  3. 手动从临时 `lp-sip0=2051` 入口启动一次，运行 `"/Applications/X1E Camera Extension.app/Contents/MacOS/X1ECameraInstaller"`，并在「系统设置 → 通用 → 登录项与扩展 → 相机扩展」启用 **X1E Camera**。
  4. 重启切回未修改的默认项（`lp-sip0=2050`），`systemextensionsctl list` 仍自动保持 `[activated enabled]` 并枚举 `X1E FaceTime HD Camera`，无永久性 SIP 降级。
- **NPU 实验**。两种 26C60 配置都包含 CDSP 驱动。在带 Hexagon 后端的 Linux LLVM 环境和 arm64 Mac 上分别运行 `bash tools/cdsp-npu/build.sh`，产物位于 `build/cdsp-npu/`。运行时另需本机 CDSP 固件、DSP 模块、RPC 库及签名的 `x1e-aned`。`ane_system/install-aned.sh` 会切换系统服务，配套回退脚本为 `rollback-aned.sh`。 [**Hexagon NPU 编译、部署与复测**](npu.md)

<a id="dynamic-island"></a>

**GPU 跨队列等待**默认打开。`x1e-gpu-preempt=3` 让 WindowServer 独占高优先级的环 0，它可以插到其他程序的两次提交之间。如果这时读取对方还没画完的共享画面，屏幕上会出现上一页的残块。现在，提交前会先查对方对这些页面的写入是否完成，没完成就等，最长 80 ms；对方仍有进展时最长 240 ms。等不到就照常提交，不会拒绝。

计数在 IORegistry：`X1EGpuRawWaitFromR0` / `FromR1` 是等待次数，`X1EGpuRawWaitUs` 是累计微秒，`X1EGpuRawProceeded` 是没等到就放行的次数。放行次数持续增加，说明有程序长时间占住 GPU。如需对照，加 `x1e-gpu-raw=0` 后重启即可关闭。显式栅栏同步不受影响。

### 6.2 可选：灵动岛按需显示（仅限 26C60）

**历史实测**（Yoga Slim 7x，macOS 27.3，默认机型 `Mac17,11`）：空闲时隐藏小黑胶囊，隔空投送或屏幕共享时仍显示活动卡片。保持默认启动参数即可。`x1e-notch-mode` 只改变面板几何，无法控制空闲状态。复核 4.95 和 4.96 的实机截图，活动胶囊上沿（`y=16` 行居中 145 像素）露出的黑色像素数从 48 降到 0（RGB 各通道均小于 10）。

**在 Mac 上制作镜像（第 4.2 步写盘前）**。以下是按实机记录整理的复现步骤，新脚本尚待真机复测。保留未修改的 `mac.img` 和原信任缓存，用镜像副本 `build/mac.img` 操作。已安装的机器应使用当前系统的离线副本，切勿用新镜像覆盖现有数据。需要 Python 3 和能识别 `arm64e.x1` 的 macOS 签名工具。以下命令在仓库根目录执行，任一步失败就停止。

```bash
hdiutil attach -imagekey diskimage-class=CRawDiskImage -nomount build/mac.img
diskutil apfs list
```

将 `diskN` 替换为刚挂接的镜像整盘编号，`diskXsY` 替换为其第 2 分区对应的 APFS 容器内角色为 **System** 的卷。核对 Physical Store 为 `diskNs2`，避开宿主系统和 Data 卷。仅在镜像可写时继续。

```bash
SYS="$PWD/build/island-system"
mkdir -p "$SYS" &&
sudo mount -t apfs -o rw,nobrowse /dev/diskXsY "$SYS" &&
python3 tools/macos/dynamic_island.py --system "$SYS"
```

[脚本](../../tools/macos/dynamic_island.py)检查系统版本、架构和五处原始指令，仅在副本中去掉硬件黑遮罩并将空闲胶囊的尺寸和圆角归零。它重新签名完整的 `.app`，校验签名，并将两个架构的 CDHash 写入同一模块。单独签名可执行文件会漏掉 `Info.plist` 绑定，实测会导致菜单栏进程崩溃。若输出目录已存在，先移走旧产物。

**将重签后的两个文件一起装入镜像**，检查通过后卸载。回到第 4.2 步时，使用修改后的镜像。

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

**在 Yoga 的 Linux 上配套生成信任缓存**。把同一次生成的 `MenuBarAgent.module` 复制到 Linux 仓库的 `build/dynamic-island/`。用下方命令替换第 6 或 6.1 节的信任缓存命令。默认 `legacy` 使用 `build/efi`。第 6.1 节需先设好 `profile`，将第一行改为 `out="build/xnu-x1e/$profile/efi"`，在构建 KC 前执行。

```bash
out=build/efi
export X1E_MACOS_BUILD=custom
tools/build-trustcache.py --ipsw UniversalMac_27.3_26C60_Restore.ipsw \
  --extra build/dynamic-island/MenuBarAgent.module \
  --out "$out/kc-x1e.macho.trustcache"
```

确认输出包含 `26C60` 和 `4 modules`，再按第 2、7 步备份 ESP 和 GPT，部署对应配置。重新签名后需重新生成配套缓存。镜像、应用和缓存只留在本地。

**验证与回退**。在 Yoga 的 macOS 终端确认依次输出 `26C60`、`Mac17,11` 和进程号。

```bash
sw_vers -buildVersion
sysctl -n hw.model
pgrep -x MenuBarAgent
```

发起屏幕共享，确认活动卡片出现。断开后等至少 15 秒，在内屏观察空闲状态。若菜单栏消失或要恢复常驻显示，离线恢复同版原始 `MenuBarAgent.app`，恢复配套的原信任缓存（或去掉本模块的 `--extra` 后重建），再按第 7 步部署。升级系统后不要复用旧补丁或模块。

<a id="compact-menubar"></a>

### 6.3 可选：压低菜单栏并保留灵动岛（26C60、26C62）

**26C60 实测**（Yoga Slim 7x，macOS 27.3，`Mac17,11`，1472×920 HiDPI）。菜单栏从 45 pt 降至 35 pt，活动卡片约 57×28 pt，上方留约 4 pt 空隙。这一步只替换一个资源文件，沿用原信任缓存。

**26C62 社区实测**。原始 SVG 的 SHA-256 与 26C60 相同。贡献者在已安装 MenuBarAgent 补丁的机器上重启后，测得 `NSScreen.visibleFrame` 顶部内缩 35 pt。开机后 5 分钟内 WindowServer 和 MenuBarAgent 的新增错误数为 0。该版本的活动卡片仍待目视确认。 [社区实测 #65](https://github.com/sqlsec/Snapdragon-Hackintosh/pull/65)

**原理**。WindowServer 从 `SystemAppearance.bundle/Contents/Resources/Assets.car` 里的矢量图 `Eraserhead_1986` 读取屏幕形状：
- 只有灵动岛时，菜单栏固定约 92 个物理像素（45 pt）；
- 有刘海时，菜单栏高度为刘海高度加 1 pt。

[脚本](../../tools/macos/compact_menubar.py)在这张图里加一个约 10.6×7.5 mm 的刘海，藏在灵动岛的位置；同时把灵动岛缩到原来的 85%，并上移到新菜单栏以内。脚本只读取你本机的 `Assets.car`，先用 SHA-256 核对其中的原始矢量图，再在副本中原位替换这一个数据块，并确认其余数据逐字节不变。结果写入 `build/compact-menubar/`。仓库不包含任何 Apple 文件，产物也只留在本地。macOS 自带 `compression_tool`，脚本用它做 LZFSE 编解码。

**在 Mac 上制作镜像（第 4.2 步写盘前）**。仿照第 6.2 节，挂接 `build/mac.img` 副本，并以读写方式挂载 System 卷，然后执行以下命令。也可以与第 6.2 节共用同一个挂载点。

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

**已安装的机器（在 Yoga 的 macOS 终端里）**。需要 Python 3（命令行工具自带）。先在系统卷上生成产物，再备份原文件、替换并重启。实测本项目的引导方式下，`mount -uw /` 可以临时改写系统卷，重启后系统卷恢复只读。若这条命令报错，改走上面的镜像流程。

```bash
python3 tools/macos/compact_menubar.py --system /
```

脚本成功后再执行下一步。以下命令按系统构建号创建备份目录。如果目录已存在，命令会停止。此时先核对原备份与 `SHA256SUMS` 中 `original/Assets.car` 的校验值。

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

**验证与回退**。重启后菜单栏应明显变矮。发起屏幕共享或隔空投送，确认灵动岛活动卡片仍会出现。`shasum -a 256` 的结果应与 `build/compact-menubar/SHA256SUMS` 中 `Assets.car` 一行一致。对已改过的系统再运行脚本会报 `already patched`，不会叠加修改。要恢复原样，用备份覆盖回去，然后重启：

```bash
car=/System/Library/CoreServices/SystemAppearance.bundle/Contents/Resources/Assets.car
os_build=$(sw_vers -buildVersion) &&
backup="/var/root/SystemAppearance-$os_build-orig" &&
sudo test -f "$backup/Assets.car" &&
sudo mount -uw / &&
sudo install -o root -g wheel -m 644 "$backup/Assets.car" "$car" &&
sudo reboot
```

恢复后的哈希应与 `SHA256SUMS` 中 `original/Assets.car` 一行一致。升级系统后请根据新系统卷重新生成产物。`--island-scale`、`--depth` 等参数可以微调形状，但只有默认值经过实测。

## 7. 部署并启动

部署脚本在写入 ESP 前会检查各启动项的参数。按 [DarwinBoot 源码](https://github.com/UniXNU/DarwinBoot/blob/5243c68/DarwinBootPkg/Driver/DarwinBoot.c)，参数只能用 ASCII，含空格最多 1023 字节。可先运行 `python3 tools/check-bootargs-len.py`。`macos-dp` 还剩 22 字节，临时扩容请在 `macos` 项追加 `x1e-apfs-grow=1`，扩容后移除。

```bash
sudo tools/deploy-esp.sh
```

脚本会：

1. 备份 ESP 上已有的 `EFI/UniXNU/`；
2. 复制 `UniXNU.efi`、`DarwinBoot.efi`、`kc-x1e.macho*` 和 [config/unixnu.toml](../../config/unixnu.toml)，并逐个校验 SHA-256；
3. 用 `efibootmgr --create-only` 新建 “UniXNU (macOS)” 启动项（**不会加入 BootOrder**），再设置一次性的 `BootNext`。

重启后进入 UniXNU 菜单：

- **第一次启动请选 `macOS 27 (safe …)`**：使用 CPU 渲染，60 Hz，驱动最少。
- 进入桌面、装好 GPU 插件后，再改用默认的 `macOS 27 (90 Hz, native GPU)`。

第一次启动会输出很多详细日志，这是正常现象。想再次进入 macOS 时，在 Linux 里重新执行 `sudo efibootmgr --bootnext <编号>`，或者在固件启动菜单（开机按 F12）里选 “UniXNU (macOS)”。

<a id="incremental-update"></a>

### 7.1 无损增量更新与回退

日常更新引导器、内核集合（`kc-x1e.macho*`）或 macOS 用户态组件时，可使用 `tools/update.py`。工具默认**只读预览**（对比已安装与候选产物的 SHA-256，不写入磁盘），加上 `--execute` 才会执行原子替换，且全程不触碰 APFS `Data` 卷、其他系统分区或 `BootOrder`。

1. **增量更新 ESP 引导器与内核**（在 Yoga 的 Linux 上自动识别 ESP；在 Windows 11 WSL2 挂载 ESP/XBOOTLDR 或外置 USB FAT32 启动盘时传入 `--esp <挂载点> --no-bootnext`）：

   ```bash
   sudo python3 tools/update.py esp
   sudo python3 tools/update.py esp --execute
   ```

   执行时工具会先离线核验 PE32+、`MH_FILESET`、ADT / `GpuAddon` 一致性、TrustCache 以及启动参数长度（≤ 1,023 字节），跳过 SHA-256 未变的文件，写前自动将整个 ESP 文件与主/备 GPT 分区表备份到 `build/update-backup/`，将内核套件（`KC`、ADT、`TrustCache`、`GpuAddon`）与菜单作为同一轮事务更新（中断时保留 `macos-prev` 可启动，重试时复用已校验的 `EFI/UniXNU/Payloads.prev/` 完整回退快照），保留 `unixnu.toml` 中用户自定义的 `[boot]` 设置、未知自定义 `[[entry]]` 条目与机型参数（如 `cpus=10`），并在双 ESP 环境下按目标分区 GUID 与加载器路径精确设置一次性 `BootNext`。若需切换实验配置可加 `--kc-profile 26C60`。
2. **增量更新 macOS 用户态组件**（覆盖已构建的 `NativeAdrenoMetalV2.bundle`、`X1EAudio.driver`、`x1e-vt-encoderd`、`x1e-bluetool`、`x1e-absentd`、`x1e-dp0d`，在 Yoga 本机或通过 SSH 远程执行）：

   ```bash
   python3 tools/update.py macos --target user@<Yoga 的 IP>
   python3 tools/update.py macos --target user@<Yoga 的 IP> --execute
   ```

3. **一键回退**：若新内核异常，开机在 UniXNU 菜单直接选择 `macOS 27 (previous kernel, rollback)` 即可启动上一版内核；需要永久回退 ESP 或用户态组件时（同样先预览、加 `--execute` 生效）：

   ```bash
   sudo python3 tools/update.py rollback esp --execute
   python3 tools/update.py rollback macos --target user@<Yoga 的 IP> --execute
   ```

   从备份目录回退时（`--from-backup`），只恢复 UniXNU 自己的文件，并补回 ESP 上缺失的其他引导文件。备份之后被其他系统更新过的引导文件保持不变。

## 8. 进入桌面后的设置

### 自动亮度

X1E 环境光传感器通过 ADSP FastRPC `sensor_pd` listener 工作。启用电池/QRTR 开机初始化后，显示驱动会延迟启动 listener，并每 5 秒重试 listener 和传感器探测。自动亮度无响应时，可检查 `sysctl debug.x1e_fastrpc_status` 和 `sysctl debug.x1e_als_status`。

| 项目 | 做法 |
| --- | --- |
| **APFS 扩容** | 在启动参数里临时加上 `x1e-apfs-grow=1`，启动一次，容器就会扩满整个分区；**扩容完成后务必从 `unixnu.toml` 移除该参数** |
| **启动参数长度限制** | 仅限 ASCII，有效长度 **≤ 1,023 字节**（XNU `BOOT_LINE_LENGTH` = 1,024；`macos-dp` 占 1,001 字节，最长启动项占 1,012 字节，余 11 字节）。追加 `x1e-camera=3`、`x1e-apfs-grow=1` 等参数前先运行 `python3 tools/check-bootargs-len.py` |
| **关闭系统自动更新** | 避免 macOS 自动升级破坏已配套的 `26C60` 信任缓存与驱动基线：将 `/Library/Preferences/com.apple.SoftwareUpdate.plist` 中 `AutomaticDownload`、`AutomaticallyInstallMacOSUpdates`、`ConfigDataInstall`、`CriticalUpdateInstall` 设为 `0` |
| **新盘必查配置（自制盘防踩坑）** | 若按第 4.2 步自制全新系统盘，核对：① launchd 已禁用 `com.apple.watchdogd`（漏配会在开机 ~90 秒触发 `watchdogd exited` panic）；② `/Library/Preferences/com.apple.windowserver.plist` 与 `.GlobalPreferences.plist` 已设 `CAEnableFramebufferCompression=0`、`CAEnableIOSurfaceCompression=0`、`CAEnableDeepFramebuffer=0`（防黑屏仅见鼠标）；③ 已安装并签名 `x1e-absentd` |
| **GPU 加速** | 在 Mac（Apple Silicon 或 Intel `x86_64`）上先运行一次 `MAC_HOST=<你的 Mac> tools/stage4-native-metal/prepare-sources-on-mac.sh`（拉取 NativeMetal `f884d7e` 与 Mesa `85fda3b`，打上 `v59` 和 `NativeMetal-x1e-fix-*` 补丁并编译 Mesa；更新仓库后若提示源码需要刷新，加 `--force` 重跑一次），再运行 `MAC_HOST=<你的 Mac> tools/stage4-native-metal/build-bundle-on-mac.sh` 生成 `NativeAdrenoMetalV2.bundle`，再运行 `TARGET=user@<Yoga 的 IP> tools/macos/install-native-metal.sh` 安装 |
| **外接显示器 / 触控屏** | 在 Mac 上执行 `clang -O2 -arch arm64 -o x1e-dp0d tools/stage1-kc/native-display/x1e-dp0d.c`，把 `x1e-dp0d` 和 `x1e-display-ready.sh` 复制到 Yoga 的 `/usr/local/libexec/`，把 `org.x1e.dp0.plist`、`org.x1e.display-ready.plist` 复制到 `/Library/LaunchDaemons/`（属主 `root:wheel`），再从启动菜单选 `macOS 27 (90 Hz, native GPU, USB-C displays)`。3 个 USB-C 口都能接 DP 显示器，带触控的显示器一根线即可 |
| **Wi-Fi** | 在 Yoga 的终端执行 `sysctl -b debug.x1e_wifi_install > /tmp/i.sh && sudo sh /tmp/i.sh`，然后在菜单栏选择网络 |
| **蓝牙** | 在 Mac 或 Yoga 的 macOS 上运行 `tools/stage5-bt/build-bluetool-macos.sh`，在 Yoga 上安装 `sudo install -o root -g wheel -m 755 build/stage5-bt/x1e-bluetool /usr/local/libexec/x1e-bluetool`（若在 Linux 交叉编译，需在靶机补做 `sudo codesign -s - -f /usr/local/libexec/x1e-bluetool`）和 `sudo install -o root -g wheel -m 644 tools/stage5-bt/org.x1e.bluetool.plist /Library/LaunchDaemons/org.x1e.bluetool.plist`，再执行 `sudo launchctl disable system/com.apple.BlueTool && sudo launchctl bootout system /System/Library/LaunchDaemons/com.apple.BlueTool.plist 2>/dev/null; sudo launchctl enable system/org.x1e.bluetool && sudo launchctl bootstrap system /Library/LaunchDaemons/org.x1e.bluetool.plist && sudo launchctl kickstart -k system/com.apple.bluetoothd`（避免系统原版 `BlueTool` 退出码 `1` 致蓝牙停在 `Address: NULL / State: Off`） |
| **音频 / 传感器固件** | 把 `/lib/firmware/qcom/x1e80100/LENOVO/83ED/` 复制到 macOS 的 `/private/var/firmware/qcom/x1e80100/LENOVO/83ED/` |
| **音频 HAL / 视频硬件加速** | 在 Mac 上分别运行 `tools/stage1-kc/native-audio/hal/build-hal-on-mac.sh` 和 `tools/stage1-kc/native-video/daemon/build-daemon-on-mac.sh` |
| **守护替身与 Apple 账户（`x1e-absentd`）** | `config/unixnu.toml` 的 `k27-deny-exec` 会将 `mobileactivationd`、`ospredictiond` 重定向到 `/usr/local/libexec/x1e-absentd`（立即关闭其 Mach 服务连接）；`/usr/libexec/dasd` 保持启用，以便 DuetActivityScheduler 与 iCloud 照片同步正常工作。在 Mac 或 Yoga 上运行 `tools/stage4-absentd/build.sh`，安装已签名的 `sudo install -o root -g wheel -m 755 build/stage4-absentd/x1e-absentd /usr/local/libexec/x1e-absentd`；若复用的旧系统盘曾在 `launchd` 禁用过 `com.apple.mobileactivationd`、`com.apple.apsd` 或 `com.apple.fairplayd`，需执行 `sudo launchctl enable` 重新启用（否则登录 Apple 账户时 `akd` 会在同步 XPC 等待 `mobileactivationd` 上每次卡满 60s × 3 超时转圈） |
| **共享 Metal 着色器 / PCM 缓存** | 可选：在 macOS 上运行 `sudo tools/stage4-native-metal/prewarm-ro-pcm-cache.sh` 预热 `/Library/GPUBundles/NativeAdrenoMetal.cache/msl-modules-<osversion>`（供 Chromium/WebKit 等沙盒进程只读复用），并用 `tools/stage4-native-metal/sync-shared-air-cache.sh` 同步共享 IR3 缓存 |

<a id="usb4"></a>

### USB4、雷电和外接显示器

只接屏幕时，先按上表安装两个显示辅助程序，再选 `macos-dp`。使用 USB4 硬盘盒或雷电网桥时，先按 6.1 节准备 26C60 内核和信任缓存。在 Linux 下把 `/mnt/windows-ro` 换成自己的 Windows **只读**挂载点，用下面的 KC 构建命令替换 6.1 节对应命令。提取的固件保存在本机 `build/` 目录。

```bash
tools/usb4/extract-uc-fw.sh "/mnt/windows-ro/Windows/System32/drivers/QcUsb4Filter8380.sys"
X1E_KC_PROFILE=26C60 X1E_USB4=1 tools/stage1-kc/build-kc-x1e.sh
python3 tools/check-bootargs-len.py
```

采用默认的 `WIFI_ADDON=1`，让构建脚本打包 USB4 微控制器固件。脚本会运行 `verify_26c60.py --usb4-u1`。按第 7 节一起部署配套的 KC、ADT、信任缓存及 GPU 附件。按上表安装 ADSP 所需的音频和传感器固件以及显示辅助程序。启动时选择 `macos-usb4`，其中已包含 `x1e-usb4=7` 和 DP 参数，占用 1023 字节中的 1012 字节。

**4K 级显示器 120 Hz**　`macos-dp` 和 `macos-usb4` 已包含 `x1e-dpr=2`。显示器和线缆支持 HBR3 四通道，且有 HBR2 带不动的模式时，外屏会直接以该刷新率启动，60 Hz 仍可在系统设置里选。带宽放不下 24 位色时，改用每通道 6 位加抖动。显示器声明的时序超出显示引擎的能力时，驱动保持分辨率和刷新率不变，缩短消隐区，这个时序不是显示器声明的。启动失败会退回 HBR2，直到下次插拔。部分应用的动画会跟随主显示器的刷新率，把外屏设为主显示器后可达到约 120 帧。画面不稳定时，可改选 60 Hz，或把参数改为 `x1e-dpr=1`，让链路保持 HBR2。[实测](benchmarks.md#release-26c60)

**在 macOS 核对连接**　左上为 Port 0，左下为 Port 1，右侧为 Port 2。显示器通过 USB-C 直连。换盘时拔下显示器线，接入硬盘盒。换回显示器前先弹出整块外置硬盘，等所有卷消失再拔线。

```bash
sysctl debug.x1e_typec_status debug.x1e_dp0_status
sysctl -n debug.x1e_usb4_status
diskutil list external
system_profiler SPDisplaysDataType
```

使用实测的 ASM246x 硬盘盒和 WD Blue SN570 时，核对目标口 `m=4`、`ds=1`、`spd=40G` 和 `link=G3x4`，再从访达确认预期的卷都已挂载。断开后可能仍显示上一次的速度。接屏时核对 `m=2`、`hpd=1` 和当前分辨率、刷新率。[实测数据](benchmarks.md#dec23)

在装有 Python 3 的 Yoga 上运行 `python3 tools/usb4/check_panel.py`，可对照 IORegistry 与系统信息中的雷电设备树，输出仅含状态和数量。检查硬盘盒时加 `--require-device`，检查雷电网桥直连时加 `--require-peer`。

**ASM246x 重插后能看到硬盘盒但找不到磁盘**。在 P0 或 P1，若 USB4 路由器为 `174c:2463`，且初次扫描只发现两级 `1b21:2463` PCIe 桥，驱动会每隔 50 毫秒复查一次 `03:00.0`，最多 30 次。只有连接代次和路由仍匹配、连续两次读到同一 NVMe 端点，才配置它。用 `diskutil list external` 和访达核对磁盘及挂载状态。单凭 `spd=40G` 或雷电面板中的硬盘盒无法确认磁盘已就绪。P2 沿用原流程。

若 USB4 启动失败，留空该口，显示器改用工作正常的端口。下次启动可选 `macos-dp` 回到单独使用 DP 的配置。默认构建为 `X1E_USB4=0`。手动写寄存器、强制断链等硬件实验需要在 `X1E_USB4=1` 的基础上另加 `X1E_USB4_LAB=1` 编译。

## 9. 恢复与排错

- **Metal 着色器 / Clang PCM 缓存排错**：沙盒浏览器会将编译后的 MSL/IR3 着色器持久化到 `<应用缓存>/com.apple.metal/x1e-nmv2-v1/`，并只读复用 `/Library/GPUBundles/NativeAdrenoMetal.cache/msl-modules-<osversion>`。如需排查缓存问题，可设置 `NATIVE_METAL_DISABLE_RO_PCM=1` 关闭只读共享 PCM，或设置 `NATIVE_METAL_DISABLE_DISK_CACHE=1` 禁用磁盘着色器缓存。
- **Metal 旧版 `.metallib`（LLVM Bitcode v1）兼容性**：`prepare-air-sources.py` 现已在 `bitcode_reader.cpp` 中解析模块级 `BLK_VALUE_SYMTAB`（`VST_CODE_ENTRY` 与 `VST_CODE_FNENTRY`），使旧 Xcode 预编译的 Bitcode v1 `.metallib`（例如 Telegram.app）能够正确解析着色器函数与全局变量名；Bitcode v2（`STRTAB`）路径保持不变，无需额外开关。
- **Metal AIR-to-IR3 并行着色器编译调优**：`NativeAdrenoMetalV2` 默认启用 4 槽并行 AIR-to-IR3 编译池（`NATIVE_METAL_AIR_COMPILER_WORKERS=1..8`）并并行编译冷启动 VS/FS 管线阶段。调试时可设 `NATIVE_METAL_AIR_COMPILER_WORKERS=1` 退回单槽串行编译，或通过 `NATIVE_METAL_AIR_COMPILER_IDLE_MS=<ms>` 调整空闲释放超时。
- **“照片”启动退出或图库缩略图空白（[社区实测 #5](https://github.com/sqlsec/Snapdragon-Hackintosh/issues/5)）**。主线已合入 Photos/Color XR 像素与色域修复（PR #10，`b7acd86`），可选 `X1E_PHOTOS_XR=1` 构建现已同时修复 Color LCD 下“所有照片 / 月 / 年”图库缩略图空白与 NEON 554 写回（详见 [Photos XR 说明](../../tools/stage4-native-metal/photos/README.md)；默认仍为 `X1E_PHOTOS_XR=0`）。若仍在使用旧版或日志出现 `unsupported extended range format`，可将内屏颜色描述文件从 Color LCD 临时切为 sRGB IEC61966-2.1，再打开“照片”，遇到恢复提示选“不重新打开”。
- **16 GiB / X1E-78-100 的 83ED（社区实测）**。Yoga Slim 7x（83ED，X1E-78-100，12 核 4+4+4，16 GB）使用 `X1E_SOC=x1e-78-100-16g` 构建 ADT（`dram-base=0x880000000`、`dram-size=0x380000000`、12 个 MPIDR、8P+4E），启动项保持 `cpus=12`，`hw.memsize = 17,179,869,184`；补丁 0035 在 12–16 GiB 区间把 `hw.memsize` / `mem_actual` 归整为 16 GiB。16 GiB Slim 7x 的物理 DRAM 区间为 `0x800000000 .. 0xC00000000`（32 GiB 为 `0x800000000 .. 0x1000000000`）。
- **16 GiB / X1P-64-100 的 83ED（社区实测）**。Yoga Slim 7 14Q8X9（83ED，X1P-64-100，10 核 4+3+3，16 GB）使用 `X1E_SOC=x1p-64-100-16g` 构建 ADT（`dram-base=0x880000000`、`dram-size=0x380000000`、10 个 MPIDR、7P+3E），启动项设 `cpus=10` 和 `x1e-gpu-va-gib=4`；补丁 0035 在 12–16 GiB 区间把 `hw.memsize` / `mem_actual` 归整为 16 GiB。仅 16 GiB 内存的 Slim 7x 物理 DRAM 区间见[社区实测 #9](https://github.com/sqlsec/Snapdragon-Hackintosh/issues/9)（`0x800000000 .. 0xC00000000`，32 GiB 为 `0x800000000 .. 0x1000000000`）。
- **其他机型（[移植讨论 #7](https://github.com/sqlsec/Snapdragon-Hackintosh/issues/7)）**。在 Linux 下运行 `python3 tools/board-info.py` 读取板型、CPU 拓扑、NVMe 控制器和内屏模式。ADT 默认仍为 83ED 的 12 核 X1E-78-100 和 32 GiB 布局，可用 `build_x1e_adt.py --soc` 选择内置配置，或用 `--mpidrs`、`--dram-base`、`--dram-size`、`--ecore-count` 覆盖；X1P-42-100 等其他机型适配欢迎在 #7 汇总。

- **冷启动后时钟停在 `2026-12-02` 无法同步（实测）**。`ArmDTPlatform` 在无硬件 RTC 读回时以 `2026-12-02` 作为开机底值，联网后由 `timed` 通过 NTP 校回。若本机代理工具开启了 **TUN + Fake-IP** 模式，需对 UDP 123 配置直连（`DST-PORT,123,DIRECT`）并在 `fake-ip-filter` 中排除 `time.apple.com`、`time.asia.apple.com`、`time.euro.apple.com` 与 `time*.g.aaplimg.com`，否则 `timed` 会因 Fake-IP 超时无法校时。
- **「系统设置 → 用户与群组」修改登录密码报 `5103`（实测）**。由于缺少 Apple SEP，`SecureToken` 不可用，属于当前架构限制而非装机损坏。
  新建账户或改密码后登录总显示密码错误时，用管理员账户运行 `sudo bash tools/macos/x1e-fix-user.sh 用户名`，按提示重新设置密码。它会先备份原记录，失败时还原。
- **Apple 账户登录卡住并超时（`akd` 返回 `-7029`）或 iCloud 照片不同步（[社区实测 #69](https://github.com/sqlsec/Snapdragon-Hackintosh/issues/69)）**。Wi-Fi 驱动必须上报 en0 链路质量；可用 `echo 'show State:/Network/Interface/en0/LinkQuality' | scutil` 检查（应返回 20、50 或 100，而不是缺失或 -2）。iCloud 照片同步还需要 DuetActivityScheduler：不要把 `/usr/libexec/dasd` 放进 `k27-deny-exec`（默认 `config/unixnu.toml` 已不包含它）。
- **已知预期现象（勿误判为故障）**。冷启动 Wi-Fi 自动关联约需 90–100 秒；开机偶发一次 `locationd` 报告（系统自动拉起）与日志里的 `MTLAssetUpgraderD` / `akd BAA failed` 均属已知背景噪声，不影响日常使用。
- **Chromium / Electron 大内存保留区自然对齐（39-bit VA）**：补丁 `0051-x1e-large-anon-mmap-natural-align.patch` 默认对 `>= 256 MiB` 的非固定 64 位 `PROT_NONE` 匿名 `mmap()` 按最大 2 的幂因子（上限 128 GiB）自然对齐，并在碎片化时逐级减半回退至原版 16 KiB 对齐，避免 V8 / Oilpan / PartitionAlloc 触发 2 倍超额保留导致 448 GiB VA 耗尽崩溃。如需临时回退到原版分配策略，可执行 `sudo sysctl -w debug.x1e_mmap_large_align=0`（可用 `sysctl debug.x1e_mmap_large_align_hits` 查看命中次数）。
- **macOS 卡住或黑屏**：长按电源键关机，再开机就会按原来的 BootOrder 回到 Windows 或 Linux。
- **查看上一次启动的内核日志**：macOS 的驱动会把日志写到 iSC 分区尾部的 512 KiB 环形缓冲区。回到 Linux 后执行：

```bash
sudo tools/fetch-xnu-log.sh
```

- **启动项弄乱了**：按备份里 `RESTORE.md` 的说明恢复 ESP 和启动项。
- **只想卸载 macOS**：删除 ESP 上的 `EFI/UniXNU/`，用 `efibootmgr -b <编号> -B` 删除 UniXNU 启动项，再删掉 APFS 和 iSC 两个分区。

提交 Issue 时请附上 `fetch-xnu-log.sh` 的输出和你的 macOS 版本，**删掉其中的序列号和 UUID**。
