# 安裝教學

[简体中文](../zh-CN/install.md) · **繁體中文** · [English](../en/install.md)

本教學帶你在 Lenovo Yoga Slim 7x 上從零建置並開機進入 macOS 27。熟悉 Linux 命令列的話，第一次完整走完約需半天，大部分時間花在下載與編譯。

> [!WARNING]
> - **只在備用機上實驗**。以下操作會修改分割表與 EFI 系統分割區（ESP），出錯可能導致無法開機或資料遺失。
> - 全程**不寫入韌體分割區**、**不修改 BootOrder**，每次只用一次性的 `BootNext` 開機進入 macOS。下次重新開機會自動回到原本的系統。
> - 專案不散布任何 Apple 系統檔案或廠商韌體。IPSW 需自行向 Apple 取得，韌體取自你本機的 Linux / Windows。

## 目錄

1. [事前準備](#1-事前準備)
2. [備份與還原路徑](#2-備份與還原路徑)
3. [為 macOS 分割磁碟](#3-為-macos-分割磁碟)
4. [準備工具鏈、核心快取與系統碟](#4-準備工具鏈核心快取與系統碟)
5. [產生本機設定（序號與磁碟）](#5-產生本機設定序號與磁碟)
6. [建置開機程式與核心](#6-建置開機程式與核心)
   - [6.2 靈動島按需顯示](#dynamic-island)
   - [6.3 壓低選單列](#compact-menubar)
7. [部署並開機](#7-部署並開機)
   - [7.1 無損增量更新與回退](#incremental-update)
8. [進入桌面後的設定](#8-進入桌面後的設定)
9. [還原與疑難排解](#9-還原與疑難排解)

---

## 1. 事前準備

### 硬體

| 項目 | 需求 |
| --- | --- |
| 筆電 | Lenovo Yoga Slim 7x Gen 9（型號 **83ED**，中國大陸名稱 YOGA Air 14s 驍龍版），X1E-78-100（12 核 / 32 GB 預設配置；16 GB 用 `X1E_SOC=x1e-78-100-16g`）。同型號 83ED 的 **X1P-64-100（10 核 4+3+3 / 16 GB）** 可用 `X1E_SOC=x1p-64-100-16g` 建置，見第 6 節；其他記憶體 / 核心組合未驗證 |
| 儲存 | NVMe 上至少 **100 GB** 未配置空間給 macOS（僅夠最小驗證，日常安裝軟體建議 **≥ 200 GB**），Linux 端另需約 **60 GB** 存放建置產物 |
| Mac | 一台 Apple 晶片 Mac：製作系統碟（第 4.2 步）必須用到，之後還用來編譯 GPU Metal 外掛、音訊 HAL 外掛與影片常駐程式 |
| 選用 | 一個 USB-C 有線網路卡（方便除錯） |

### 軟體

- Yoga 上保留 **Windows 11**，另安裝一套 **aarch64 Linux**（Arch / Omarchy、Ubuntu、Fedora 皆可），以 Limine、systemd-boot 或 GRUB 開機。之後所有指令都在這套 Linux 中執行。若不想在 Yoga 本機切出第三個 Linux 分割區，也可僅保留 Windows 11 + macOS，在另一台 Linux / WSL2 主機完成編譯，再透過 Ubuntu Live USB 隨身碟部署到 ESP。
- Linux 套件：`git`、`clang`、`lld`、`llvm`、`python3`、`make`、`patch`、`gptfdisk`（提供 `sgdisk`）、`efibootmgr`、`rsync`，以及 `uuid` 開發標頭檔。
- `/lib/firmware` 中需有本機韌體（專案只在本機讀取，不會散布）：
  - `qcom/gen70500_gmu.bin`、`qcom/gen70500_sqe.fw`（GPU，來自 linux-firmware。只有 `.zst` 壓縮版也可以，建置時用 `zstd` 解壓；缺少任何一個 GPU 韌體，建置會報錯停下）
  - `qcom/x1e80100/LENOVO/83ED/`（GPU ZAP、ADSP、CDSP 等，來自發行版的 X1E 支援套件，或從 Windows 驅動程式擷取）
  - `ath12k/WCN7850/hw2.0/` 與 `qca/`（Wi-Fi / 藍牙，來自 linux-firmware）
- macOS **27.3（26C60）** UniversalMac IPSW。本專案實測基線為 **26C60**（[Issue #11](https://github.com/sqlsec/Snapdragon-Hackintosh/issues/11) 已回報 `ipsw.me` 目前 `27.3` 預設回傳 `26C62`）。若使用 `26C62` 等其他小版本：務必使用同版本 IPSW 配套產生 `trustcache`（設定 `X1E_MACOS_BUILD=custom`）並核對 `vma2` 核心快取與符號，切勿與 `26C60` 產物混用。可用 [blacktop/ipsw](https://github.com/blacktop/ipsw) 查詢最新下載網址：

```bash
ipsw download ipsw --macos --version 27.3 --urls
```

## 2. 備份與還原路徑

開始之前，先確認**至少有一個系統**能透過 Windows Boot Manager 或 Linux 開機程式正常開機，再備份 ESP、GPT 與 UEFI 開機項目：

```bash
git clone https://github.com/sqlsec/Snapdragon-Hackintosh.git ~/Snapdragon-Hackintosh
```

```bash
cd ~/Snapdragon-Hackintosh && sudo tools/backup-boot.sh
```

備份預設存放在 `~/boot-backups/<時間>/`，其中的 `RESTORE.md` 寫有還原指令。**請把整個目錄複製到另一台裝置。**

## 3. 為 macOS 分割磁碟

1. 若 Windows 啟用了 BitLocker，先**暫停 BitLocker**。接著在 Windows「磁碟管理」中壓縮 C 槽，騰出至少 100 GB 未配置空間。
2. 回到 Linux，確認未配置空間的位置：

```bash
sudo sgdisk -p /dev/nvme0n1
```

3. 在這段空間中依序新增兩個分割區：先建 APFS 分割區，緊接著建 **501 MiB** 的 iSC 分割區。iSC 分割區前 500 MiB 放 iBootSystemContainer，最後 1 MiB 保留給核心日誌環。兩個分割區必須相鄰，中間不能有其他分割區。以下範例給 APFS 100 GiB：

```bash
sudo sgdisk -n 0:0:+100G -t 0:7C3457EF-0000-11AA-AA11-00306543ECAC -c 0:"macOS" /dev/nvme0n1
```

```bash
sudo sgdisk -n 0:0:+501M -t 0:69646961-6700-11AA-AA11-00306543ECAC -c 0:"iSC" /dev/nvme0n1
```

4. 再看一次分割表，記下新分割區的編號（下文以 `pA` 代表 APFS 分割區，`pI` 代表 iSC 分割區）：

```bash
lsblk -o NAME,SIZE,PARTTYPENAME,PARTLABEL /dev/nvme0n1
```

> [!NOTE]
> 內建磁碟的 NVMe 驅動程式只允許寫入**這兩個 Apple 分割區**，而且寫入範圍必須落在第 5 步算出的安全區間內。其他所有寫入（Windows、Linux、ESP、GPT）都會在驅動程式中被拒絕。

## 4. 準備工具鏈、核心快取與系統碟

這一步有兩個來源：工具鏈和 Apple 核心快取來自 DroidVM（Linux 上），系統碟來自一台 Apple Silicon Mac 上的 Apple 安裝器。

### 4.1 工具鏈與核心快取（DroidVM）

核心編譯器、Kernel Collection 連結器和 IPSW 解包工具都來自 [macOS-DroidVM](https://github.com/Droid-VM/macOS-DroidVM)。本專案預設它在 `~/Documents/Github/xnulinux-dvm`，放在別處的話請設定 `DVM_DIR`。

```bash
git clone https://github.com/Droid-VM/macOS-DroidVM.git ~/Documents/Github/xnulinux-dvm
```

按 DroidVM 儲存庫的 `REPO-LAYOUT.md` 完成下面兩步：

| 步驟 | DroidVM 命令 | 本專案用到的產物 |
| --- | --- | --- |
| 建置環境 | `scripts/setup-env.py toolchain`、`x12377`、`sources` | `toolchains/`、`out/x12377/`、`out/k27/xnu` |
| Apple 核心快取 | `scripts/product.py inputs`，用 DroidVM 自帶的 `configs/macos-27.2-26B123.json` | `out/kc/kc27.bin` |

- 預設 `legacy` 使用 27.2（26B123）vma2 驅動程式搭配 27.3 系統碟。實驗設定 `26C60` 使用同版 27.3 驅動程式，`26C60-control` 用 27.2 驅動程式作對照。
- DroidVM 儲存庫沒有許可證，本專案不分發它的程式碼或補丁。維護者機器上對它的本地改動只是宿主環境適配：改用發行版自帶 LLVM 的路徑、不裝 Darling / AppleClang、給較新的 clang 加 `-Wno-unused-but-set-global`。KC 保留哪些 Apple kext（`tools/stage1-kc/kc-keep-x1e.txt`）和 `__BOOTDATA` 段佈局由 `build-kc-x1e.sh` 自己處理，不需要改 DroidVM 的 `kc-keep.txt` 或 `kc27-layout.py`。

### 4.2 系統碟（在 Apple Silicon Mac 上製作）

系統碟**不是**用 DroidVM 的 `product.py disk` 做的。維護者的做法（實測）：

1. 在 Mac 上用你自己下載的 `UniversalMac_27.3_26C60_Restore.ipsw` 透過 [tart](https://github.com/cirruslabs/tart) 安裝一台虛擬機。這走的是 Apple 自己的安裝器（Virtualization.framework），磁碟大小不要超過第 3 步的 `pA`：

   ```bash
   tart create x1e-mac --from-ipsw UniversalMac_27.3_26C60_Restore.ipsw --disk-size 100
   ```

   裝出的 `~/.tart/vms/x1e-mac/disk.img` 是完整的 Apple Silicon 佈局：第 1 個分割區是 iBootSystemContainer（裡面有 iSCPreboot、xART、Hardware 三個卷宗，都由 Apple 安裝器生成，本專案不自己造），第 2 個分割區是主 APFS 容器（System、Data、帶 cryptex 的 Preboot），第 3 個分割區是 Recovery（不需要）。維護者最初裝的是更早的版本，後來在 Mac 上離線升級到 26C60；直接用 26C60 的 IPSW 安裝應得到同樣的結果（推斷）。
2. 用 [xnulinux](https://github.com/AFK-surf/xnulinux) 的 `scripts/mk-macvm-disk.sh`（GPL-2.0，在 Mac 上執行）定製 Data 卷：本地使用者與自動登入、跳過設定助理、關掉沒有對應硬體的守護程序、把 cryptex 內容放到 dyld 不嫁接也能找到的位置等。`SRC=~/.tart/vms/x1e-mac/disk.img` 指定輸入，產物是 `../macvm/mac.img`，同目錄的 `mac.conf` 裡有第 5 步要用的 `ROOT_UUID` 和 `BOOT_UUID`。這個指令碼是為 xnulinux 的 hosted 場景寫的：它需要 `GPU=` 指向一個 CPU Metal bundle（xnulinux 的 `gpu/xnu-cpu-metal`），最後幾行會把映像傳進 xnulinux 虛擬機，沒有那臺虛擬機時這幾行會失敗，此時 `mac.img` 和 `mac.conf` 已經寫好，可以忽略。

   > 如需[靈動島按需顯示](#dynamic-island)，請在複製映像前完成第 6.2 節的 Mac 操作。

3. 把 `mac.img` 拷到 Yoga 的 Linux 上，寫入第 3 步建好的分割區（**寫之前務必再核對一次分割區編號**）：

```bash
sudo losetup -Pf --show mac.img
```

假設上面輸出 `/dev/loop0`，映像裡第 1 個分割區是 iSC，第 2 個是 APFS：

```bash
sudo dd if=/dev/loop0p2 of=/dev/nvme0n1pA bs=4M conv=fsync status=progress
```

```bash
sudo dd if=/dev/loop0p1 of=/dev/nvme0n1pI bs=4M conv=fsync status=progress
```

```bash
sudo losetup -d /dev/loop0
```

APFS 容器比分割區小沒關係，第一次進入桌面後可以線上擴容（見第 8 步）。

## 5. 產生本機設定（序號與磁碟）

本機專屬的設定都放在 `config/machine.env`。這個檔案已列入 `.gitignore`，**不要提交，也不要分享給別人**。

**① 產生全新的序號、MLB、ECID 與 MAC 前綴**（隨機產生，格式合法，每台機器都不同）：

```bash
tools/gen-identity.py
```

**② 讀取磁碟配置**（唯讀）。腳本會算出安全寫入區間、日誌環位置與 APFS 容器 UUID：

```bash
sudo tools/detect-disk-layout.py /dev/nvme0n1 --write
```

**③ 填入 APFS 卷宗 UUID。** 4.2 第 2 步生成的 `mac.conf` 裡已經有這兩個值（`ROOT_UUID`、`BOOT_UUID`）；也可以在掛載了這個映像的 Mac 上執行 `diskutil apfs list` 檢視：

- `X1E_ROOT_UUID`：`Macintosh HD`（Role: System）卷宗的 UUID
- `X1E_BOOT_UUID`：Data 卷宗所屬卷宗群組（Volume Group）的 UUID，也就是 `Preboot/` 底下那個目錄的名稱

打開 `config/machine.env`，確認 10 個欄位都已填好。

## 6. 建置開機程式與核心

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

- `fetch-refs.sh` 淺層複製 UniXNU、DarwinBoot、Ath12kWifi 等參考儲存庫，放到 `refs/`。建置要用的幾個固定在釋出版本所用的提交上：UniXNU `60f7305`、DarwinBoot `5243c68`（`patches/efi/` 只能打在這個提交上）、lenzhang/UniXNU-xiaomipad8pro `223b22c`、NativeMetal `f884d7e`、Ath12kWifi `61c3fac`；`--update` 不會移動它們。`build-unixnu-efi.sh` 另外把 mu_basecore 固定在 `20fa8d2`，並在 refs 不在固定提交時停下。
- `build-unixnu-efi.sh` 產生 `build/efi/UniXNU.efi` 與 `DarwinBoot.efi`。
- `prepare-tree.sh` 把 `patches/xnu-x1e/` 套用到 DroidVM 的 k27 核心樹。
- `prepare-ath12k.sh` 複製 UniXNU/Ath12kWifi 的固定提交 `61c3fac`，套用 [Ath12kWifi-x1e-overlay.patch](../../patches/drivers/Ath12kWifi-x1e-overlay.patch)（AWDL / AirDrop 引擎與 WCN7850 資料路徑修正），再下載鎖定版本的 Linux、wpa_supplicant 原始碼，產生 `build/ath12k/src`。Wi-Fi 驅動 X1EWifi 與 wpa_supplicant 都由此編譯。
- `build-kc-x1e.sh` 編譯核心與所有原生 kext，再與 Apple kext 連結成 `build/efi/kc-x1e.macho`，同時產生 `.adt`（裝置樹，含你的序號）與 `.gpuaddon`（Wi-Fi / 藍牙韌體包）。
- `build-kc-x1e.sh` 會自動把 Apple 開源的 [IONetworkingFamily-188](https://github.com/apple-oss-distributions/IONetworkingFamily/tree/IONetworkingFamily-188) 標頭檔克隆到 `build/`（APSL；已有副本可用 `IONETWORKING_DIR` 指定）。
- **X1E-78-100 / 16 GB 機型（選配配置）**：預設 ADT 按 12 核 X1E-78-100（4+4+4）與 32 GiB DRAM 產生。若是同款 12 核 X1E-78-100 搭配 16 GB（Yoga Slim 7x 83ED），在建置指令前設定 `X1E_SOC=x1e-78-100-16g`（等價於 `build_x1e_adt.py --soc x1e-78-100-16g`：12 個 MPIDR、14 GiB 高 DRAM、8P+4E）。對應開機項目保持 `cpus=12`；補丁 0035 會把 `hw.memsize` 回報為精確 16 GiB。不設定 `X1E_SOC` 時預設行為不變。
- **X1P-64-100 / 16 GB 機型（選配配置）**：預設 ADT 按 12 核 X1E-78-100（4+4+4）與 32 GiB DRAM 產生。若是 10 核 4+3+3 的 X1P-64-100 + 16 GB（如 Yoga Slim 7 14Q8X9 83ED），在建置指令前設定 `X1E_SOC=x1p-64-100-16g`（等價於 `build_x1e_adt.py --soc x1p-64-100-16g`：10 個 MPIDR、14 GiB 高 DRAM、7P+3E）。CPU 調頻的利用率分叢集取樣（`x1e-cpufreq`）與記憶體調頻（`x1e-memlat`）的 SCMI 遮罩會在執行時透過 `ml_get_cpu_number()` 探測 CPU 拓撲，探測失敗時回到 12 核預設。對應開機項目還需把 `cpus=12` 改為 `cpus=10`，並把 `x1e-gpu-va-gib=7` 改為 `x1e-gpu-va-gib=4`（16 GB 記憶體）；不設定 `X1E_SOC` 時行為不變。 貢獻者在 26C62 上測試的 10 核版本另含本機顯示、NVRAM 和 ADSP 修正。僅合入機型適配時曾出現 WindowServer 反覆當機。純主線版本在 X1P 上的啟動仍待驗證。[社群實測 #59](https://github.com/sqlsec/Snapdragon-Hackintosh/pull/59)
- USB4 身分驗證依建置設定比對 SMEM 中的 SoC ID。僅 83ED 的 `X1E_SOC=x1p-64-100-16g` 和 `X1E_SOC=x1p-64-100-32g` 建置接受 615，預設建置只接受 555。更換設定時一同重建 KC 和 ADT。此檢查不讀取 DMI，`local-roundtrip` 僅確認本機身分資料往返驗證成功。
- `X1E_MACOS_BUILD=custom` 跳過只對維護者那份 26C60 信任快取的雜湊校驗。信任快取要和系統碟是同一個 macOS 版本，用 4.2 裡那個 IPSW 生成（只在本機 `build/` 裡用，不要提交或分享）：

```bash
tools/build-trustcache.py --ipsw UniversalMac_27.3_26C60_Restore.ipsw
```

  工具從 IPSW 擷取 StaticTrustCache 和 Cryptex1 的 SystemOS、AppOS 兩個信任快取，寫入 `build/efi/kc-x1e.macho.trustcache`。預設保留原版 MenuBarAgent。若已依[第 6.2 節](#dynamic-island)修改映像，請改用該節含 `--extra` 的指令。

> 建置腳本偵測到 hosted `xnu.ko` 正在執行時會拒絕編譯，避免宿主機當機。

### 6.1 選配的 26C60 核心與驅動程式

準備相依項目與原始碼樹後，以下步驟可取代預設 KC 建置。舊原始碼樹請先備份本機變更，再用 `FORCE=1 tools/stage1-kernel/prepare-tree.sh` 重建，以套用 0040–0042。從自備 27.3 IPSW 解出 `kernelcache.release.vma2`，解開 IM4P 內的 LZFSE 資料，存為 `build/26C60/kc-26C60-vma2.bin`。建置時驗證 SHA-256。需要相機時，先將 `X1E_CAMERA_LINUX` 匯出為本機 Linux v7.3.8 原始碼根目錄，建置指令稿只讀取兩組硬體暫存器規格，在建置目錄產生表格。

```bash
profile=26C60
tools/build-trustcache.py --ipsw UniversalMac_27.3_26C60_Restore.ipsw --out "build/xnu-x1e/$profile/efi/kc-x1e.macho.trustcache"
X1E_KC_PROFILE="$profile" tools/stage1-kc/build-kc-x1e.sh
```

如果 WindowServer 每約 5 秒中止一次，當機報告提到 `b3a8` 影格緩衝（選單列空白、沒有桌面），或使用預編譯 `XnuCpuMetal.bundle` 啟動 `macos-safe` 時出現 `b3a8` 黑畫面僅見滑鼠（#102），用 `X1E_ADT_GAMUT=sRGB` 重新建置。其他情況不要設定，27.3 預設色域是 Rec2020。這個辦法來自社群（#63、#102），我們的 83ED 在預設 GPU 啟動項下不需要。

`26C60-control` 對照組使用步驟 4.1 的輸入。將 `profile` 改為該值，重新產生配套信任快取並建置。各組產物分別位於 `build/xnu-x1e/<profile>/efi/`。部署前依步驟 2 備份，在步驟 7 用 `sudo tools/deploy-esp.sh --kc-profile 26C60` 選擇實驗組。回復時從 Linux 用預設指令部署已備妥的 `legacy` 套件。首次開機後曾意外重啟，詳見[實測紀錄](benchmarks.md)。

- **電池**。充電上限需將 `tools/macos/x1e-smc-boot.sh` 放到 `/usr/local/libexec/`，配套的 `com.x1e.smc-enable.plist` 放到 `/Library/LaunchDaemons/`，兩者擁有者均為 `root:wheel`。自啟腳本啟用 SMC 時還會寫入 `SMCMonitorCadence=0`（`/Library/Preferences/com.apple.powerlogd.plist`）並重啟 `PerfPowerServices`，否則 PowerLog 輪詢 SMC 仿真會佔滿一個核心（CPU 發熱、風扇常轉）。重開機後檢查 `system_profiler SPPowerDataType`。如需命令列讀寫限充門檻，可在 Yoga 上編譯 `clang -O2 -arch arm64 -framework IOKit -framework CoreFoundation -o /usr/local/bin/x1e-battery-set tools/macos/x1e-battery-set.c` 並做 ad-hoc 簽署。`x1e-powerlog.sh` 提供 `status`、`enable`、`disable`、`guard 300 60`，用於選配的歷史紀錄與 CPU 監測。
- **電池**。充電上限需將 `tools/macos/x1e-smc-boot.sh` 放到 `/usr/local/libexec/`，配套的 `com.x1e.smc-enable.plist` 放到 `/Library/LaunchDaemons/`，兩者擁有者均為 `root:wheel`。重開機後檢查 `system_profiler SPPowerDataType`。如需命令列讀寫限充門檻，可在 Yoga 上編譯 `clang -O2 -arch arm64 -o /usr/local/bin/x1e-battery-set tools/macos/x1e-battery-set.c` 並做 ad-hoc 簽署。`x1e-powerlog.sh` 提供 `status`、`enable`、`disable`、`guard 300 60`，用於選配的歷史紀錄與 CPU 監測。
- **跨系統時鐘保底與開機 Wi-Fi DHCP 穩定**。高通 PMIC RTC 唯讀計數器在冷開機或 Linux/Windows 雙系統切換間不共用系統牆鐘偏移；若 macOS 開機初始時間落後實際時間數天，`timed` 首次大幅向前跳變會超過路由器 DHCP 租期，導致開機首次取得的 Wi-Fi 租約失效斷線。將 `tools/macos/x1e-clock-floor.sh`（`0755`）放入 `/usr/local/libexec/`，配套的 `tools/macos/com.x1e.clock-floor.plist`（`0644`）放入 `/Library/LaunchDaemons/`（擁有者均為 `root:wheel`），可在開機早期維持單調遞增 UTC 時鐘下限（`/private/var/db/x1e-clock-floor.epoch`）。
- **相機**。在所選開機項目加上 `x1e-camera=3`。用 `bash tools/stage5-camera/build-macos.sh` 建置本機預覽，`bash tools/stage5-camera/cmio/build.sh` 建置延伸功能與安裝程式。若沒有 Apple 付費開發者簽署環境，已在兩台 83ED（`26C60`）實測可行的免開發者帳號啟用流程如下：
  1. 在 `unixnu.toml` 保留原預設項目（`lp-sip0=2050`）不變，另增一條非預設臨時維護項目，僅將 `lp-sip0=2050` 改為 `lp-sip0=2051`（放開 `CSR_ALLOW_UNTRUSTED_KEXTS` 單一位元，使 `sysextd` 放行 ad-hoc 簽署，無需開啟 `systemextensionsctl developer on`）。
  2. 為避免系統相機啟用後 `WindowServer` 繪製隱私指示燈（`CASecureIndicatorLayer`）因缺少 `ExclaveOS` 資產而當機，掛載 `/System/Volumes/Preboot` 為可寫並補建符號連結指向系統內建原版架構（重開機後 `Preboot` 自動恢復唯讀，不修改任何 Apple 二進位檔）：
     `sudo ln -s /System/Library/PrivateFrameworks/SILManagerAssets.framework /System/Volumes/Preboot/Cryptexes/ExclaveOS/System/ExclaveKit/System/Library/PrivateFrameworks/SILManagerAssets.framework`（先以 `mkdir -p` 建立上層目錄）。
  3. 手動從臨時 `lp-sip0=2051` 項目開機一次，執行 `"/Applications/X1E Camera Extension.app/Contents/MacOS/X1ECameraInstaller"`，並在「系統設定 → 一般 → 登入項目與延伸功能 → 相機延伸功能」開啟 **X1E Camera**。
  4. 重開機切回未修改的預設項目（`lp-sip0=2050`），`systemextensionsctl list` 仍自動維持 `[activated enabled]` 並枚舉 `X1E FaceTime HD Camera`，無永久性 SIP 降級。
- **NPU 實驗**。兩種 26C60 設定都包含 CDSP 驅動程式。在具備 Hexagon 後端的 Linux LLVM 環境和 arm64 Mac 上分別執行 `bash tools/cdsp-npu/build.sh`，產物位於 `build/cdsp-npu/`。執行時另需本機 CDSP 韌體、DSP 模組、RPC 函式庫和已簽署的 `x1e-aned`。`ane_system/install-aned.sh` 會切換系統服務，配套回復指令稿為 `rollback-aned.sh`。 [**Hexagon NPU 編譯、部署與複測**](npu.md)

<a id="dynamic-island"></a>

**GPU 跨佇列等待**預設開啟。`x1e-gpu-preempt=3` 讓 WindowServer 獨占高優先權的環 0，它可以插到其他程式的兩次提交之間。如果這時讀取對方還沒畫完的共享畫面，螢幕上會出現上一頁的殘塊。現在，提交前會先檢查對方對這些頁面的寫入是否完成，沒完成就等待，最長 80 ms；對方仍有進展時最長 240 ms。等不到就照常提交，不會拒絕。

計數在 IORegistry：`X1EGpuRawWaitFromR0` / `FromR1` 是等待次數，`X1EGpuRawWaitUs` 是累計微秒，`X1EGpuRawProceeded` 是沒等到就放行的次數。放行次數持續增加，表示有程式長時間占用 GPU。如需對照，加上 `x1e-gpu-raw=0` 後重新開機即可關閉。明確的柵欄同步不受影響。

### 6.2 選配：靈動島按需顯示（僅限 26C60）

**歷史實測**（Yoga Slim 7x，macOS 27.3，預設機型 `Mac17,11`）：閒置時隱藏小黑膠囊，使用 AirDrop 或螢幕共享時仍顯示活動卡片。保留預設開機參數即可。`x1e-notch-mode` 只改變面板幾何，無法控制閒置狀態。重新檢查 4.95 和 4.96 的實機截圖，活動膠囊上緣（`y=16` 列置中 145 像素）露出的黑色像素數從 48 降到 0（RGB 各通道均小於 10）。

**在 Mac 上製作映像（第 4.2 步寫入磁碟前）**。以下是依實機紀錄整理的重現步驟，新指令碼尚待實機複測。保留未修改的 `mac.img` 和原信任快取，使用映像副本 `build/mac.img` 操作。已安裝的機器應使用目前系統的離線副本，切勿用新映像覆蓋現有資料。需要 Python 3 和可辨識 `arm64e.x1` 的 macOS 簽署工具。以下指令在儲存庫根目錄執行，任一步失敗就停止。

```bash
hdiutil attach -imagekey diskimage-class=CRawDiskImage -nomount build/mac.img
diskutil apfs list
```

將 `diskN` 換成剛掛接的映像整碟編號，`diskXsY` 換成其第 2 分割區對應的 APFS 容器內角色為 **System** 的卷宗。核對 Physical Store 為 `diskNs2`，避開主機系統和 Data 卷宗。僅在映像可寫入時繼續。

```bash
SYS="$PWD/build/island-system"
mkdir -p "$SYS" &&
sudo mount -t apfs -o rw,nobrowse /dev/diskXsY "$SYS" &&
python3 tools/macos/dynamic_island.py --system "$SYS"
```

[指令碼](../../tools/macos/dynamic_island.py)檢查系統版本、架構和五處原始指令，僅在副本中移除硬體黑色遮罩並將閒置膠囊的尺寸和圓角歸零。它重新簽署完整的 `.app`，驗證簽章，並將兩個架構的 CDHash 寫入同一模組。單獨簽署執行檔會漏掉 `Info.plist` 綁定，實測會導致選單列程序當機。若輸出目錄已存在，請先移走舊產物。

**將重新簽署後的兩個檔案一起裝入映像**，檢查通過後卸載。回到第 4.2 步時，使用修改後的映像。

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

**在 Yoga 的 Linux 上產生配套信任快取**。把同一次產生的 `MenuBarAgent.module` 複製到 Linux 儲存庫的 `build/dynamic-island/`。以下方指令取代第 6 或 6.1 節的信任快取指令。預設 `legacy` 使用 `build/efi`。第 6.1 節需先設定 `profile`，將第一行改為 `out="build/xnu-x1e/$profile/efi"`，在建置 KC 前執行。

```bash
out=build/efi
export X1E_MACOS_BUILD=custom
tools/build-trustcache.py --ipsw UniversalMac_27.3_26C60_Restore.ipsw \
  --extra build/dynamic-island/MenuBarAgent.module \
  --out "$out/kc-x1e.macho.trustcache"
```

確認輸出包含 `26C60` 和 `4 modules`，再依第 2、7 步備份 ESP 和 GPT，部署對應設定。重新簽署後需重新產生配套快取。映像、應用程式和快取只留在本機。

**驗證與還原**。在 Yoga 的 macOS 終端機確認依序輸出 `26C60`、`Mac17,11` 和程序編號。

```bash
sw_vers -buildVersion
sysctl -n hw.model
pgrep -x MenuBarAgent
```

啟動螢幕共享，確認活動卡片出現。中斷連線後等至少 15 秒，在內建螢幕觀察閒置狀態。若選單列消失或想恢復常駐顯示，請離線還原同版原始 `MenuBarAgent.app`，還原配套的原信任快取（或移除此模組的 `--extra` 後重建），再依第 7 步部署。升級系統後請勿沿用舊修補程式或模組。

<a id="compact-menubar"></a>

### 6.3 選配：壓低選單列並保留靈動島（26C60、26C62）

**26C60 實測**（Yoga Slim 7x，macOS 27.3，`Mac17,11`，1472×920 HiDPI）。選單列從 45 pt 降至 35 pt，活動卡片約 57×28 pt，上方留約 4 pt 空隙。此步驟只替換一個資源檔，沿用原信任快取。

**26C62 社群實測**。原始 SVG 的 SHA-256 與 26C60 相同。貢獻者在已安裝 MenuBarAgent 補丁的機器上重新開機後，測得 `NSScreen.visibleFrame` 頂端內縮 35 pt。開機後 5 分鐘內 WindowServer 和 MenuBarAgent 的新增錯誤數為 0。該版本的活動卡片仍待目視確認。 [社群實測 #65](https://github.com/sqlsec/Snapdragon-Hackintosh/pull/65)

**原理**。WindowServer 從 `SystemAppearance.bundle/Contents/Resources/Assets.car` 裡的向量圖 `Eraserhead_1986` 讀取螢幕形狀：
- 只有靈動島時，選單列固定約 92 個實體像素（45 pt）；
- 有瀏海時，選單列高度為瀏海高度加 1 pt。

[腳本](../../tools/macos/compact_menubar.py)在這張圖裡加一個約 10.6×7.5 mm 的瀏海，藏在靈動島的位置；同時把靈動島縮到原來的 85%，並上移到新選單列以內。腳本只讀取你本機的 `Assets.car`，先以 SHA-256 核對其中的原始向量圖，再於副本中原位替換這一個資料區塊，並確認其餘資料逐位元組不變。結果寫入 `build/compact-menubar/`。儲存庫不含任何 Apple 檔案，產物也只留在本機。macOS 內建 `compression_tool`，腳本用它做 LZFSE 編解碼。

**在 Mac 上製作映像（第 4.2 步寫入磁碟前）**。仿照第 6.2 節，掛接 `build/mac.img` 副本，並以讀寫方式掛載 System 卷宗，然後執行以下指令。也可以與第 6.2 節共用同一個掛載點。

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

**已安裝的機器（在 Yoga 的 macOS 終端機裡）**。需要 Python 3（命令列工具內附）。先在系統卷宗上產生產物，再備份原檔、替換並重新開機。實測本專案的開機方式下，`mount -uw /` 可以暫時改寫系統卷宗，重新開機後系統卷宗恢復唯讀。若這條指令報錯，改走上面的映像流程。

```bash
python3 tools/macos/compact_menubar.py --system /
```

腳本成功後再執行下一步。以下指令會依系統組建編號建立備份目錄。如果目錄已存在，指令會停止。此時先核對原備份與 `SHA256SUMS` 中 `original/Assets.car` 的校驗值。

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

**驗證與回退**。重新開機後選單列應明顯變矮。發起螢幕共享或 AirDrop，確認靈動島活動卡片仍會出現。`shasum -a 256` 的結果應與 `build/compact-menubar/SHA256SUMS` 中 `Assets.car` 一行一致。對已修改的系統再執行腳本會回報 `already patched`，不會疊加修改。要恢復原狀，用備份覆蓋回去，然後重新開機：

```bash
car=/System/Library/CoreServices/SystemAppearance.bundle/Contents/Resources/Assets.car
os_build=$(sw_vers -buildVersion) &&
backup="/var/root/SystemAppearance-$os_build-orig" &&
sudo test -f "$backup/Assets.car" &&
sudo mount -uw / &&
sudo install -o root -g wheel -m 644 "$backup/Assets.car" "$car" &&
sudo reboot
```

恢復後的雜湊應與 `SHA256SUMS` 中 `original/Assets.car` 一行一致。升級系統後請依新系統卷宗重新產生檔案。`--island-scale`、`--depth` 等參數可以微調形狀，但只有預設值經過實測。

## 7. 部署並開機

部署指令碼在寫入 ESP 前會檢查各開機項目的參數。依 [DarwinBoot 原始碼](https://github.com/UniXNU/DarwinBoot/blob/5243c68/DarwinBootPkg/Driver/DarwinBoot.c)，參數只能使用 ASCII，含空格最多 1023 位元組。可先執行 `python3 tools/check-bootargs-len.py`。`macos-dp` 還有 22 位元組，暫時擴充容量請在 `macos` 項目附加 `x1e-apfs-grow=1`，完成後移除。

```bash
sudo tools/deploy-esp.sh
```

腳本會：

1. 備份 ESP 上既有的 `EFI/UniXNU/`；
2. 複製 `UniXNU.efi`、`DarwinBoot.efi`、`kc-x1e.macho*` 與 [config/unixnu.toml](../../config/unixnu.toml)，並逐一校驗 SHA-256；
3. 用 `efibootmgr --create-only` 新增「UniXNU (macOS)」開機項目（**不會加入 BootOrder**），再設定一次性的 `BootNext`。

重新開機後進入 UniXNU 選單：

- **第一次開機請選 `macOS 27 (safe …)`**：使用 CPU 繪圖，60 Hz，驅動程式最少。
- 進入桌面並裝好 GPU 外掛後，再改用預設的 `macOS 27 (90 Hz, native GPU)`。

第一次開機會輸出大量詳細日誌，這是正常現象。想再次進入 macOS 時，在 Linux 中重新執行 `sudo efibootmgr --bootnext <編號>`，或在韌體開機選單（開機時按 F12）選擇「UniXNU (macOS)」。

<a id="incremental-update"></a>

### 7.1 無損增量更新與回退

日常更新開機程式、核心集合（`kc-x1e.macho*`）或 macOS 使用者空間元件時，可使用 `tools/update.py`。工具預設為**唯讀預覽**（比對已安裝與候選產物的 SHA-256，不寫入磁碟），加上 `--execute` 才會執行原子替換，且全程不觸碰 APFS `Data` 卷、其他系統分割區或 `BootOrder`。

1. **增量更新 ESP 開機程式與核心**（在 Yoga 的 Linux 上自動偵測 ESP；在 Windows 11 WSL2 掛載 ESP/XBOOTLDR 或外接 USB FAT32 開機碟時傳入 `--esp <掛載點> --no-bootnext`）：

   ```bash
   sudo python3 tools/update.py esp
   sudo python3 tools/update.py esp --execute
   ```

   執行時工具會先離線核驗 PE32+、`MH_FILESET`、ADT / `GpuAddon` 一致性、TrustCache 以及開機參數長度（≤ 1,023 位元組），略過 SHA-256 未變的檔案，寫入前自動將整個 ESP 檔案與主/備 GPT 分割表備份至 `build/update-backup/`，將核心套件（`KC`、ADT、`TrustCache`、`GpuAddon`）與選單作為同一輪事務更新（中斷時保留 `macos-prev` 可啟動，重試時複用已校驗的 `EFI/UniXNU/Payloads.prev/` 完整回退快照），保留 `unixnu.toml` 中使用者自訂的 `[boot]` 設定、未知自訂 `[[entry]]` 項目與機型參數（如 `cpus=10`），並在雙 ESP 環境下依目標分割區 GUID 與載入器路徑精確設定一次性 `BootNext`。若需切換實驗設定可加上 `--kc-profile 26C60`。
2. **增量更新 macOS 使用者空間元件**（涵蓋已建置的 `NativeAdrenoMetalV2.bundle`、`X1EAudio.driver`、`x1e-vt-encoderd`、`x1e-bluetool`、`x1e-absentd`、`x1e-dp0d`，於 Yoga 本機或透過 SSH 遠端執行）：

   ```bash
   python3 tools/update.py macos --target user@<Yoga 的 IP>
   python3 tools/update.py macos --target user@<Yoga 的 IP> --execute
   ```

3. **一鍵回退**：若新核心異常，開機時在 UniXNU 選單直接選擇 `macOS 27 (previous kernel, rollback)` 即可啟動上一版核心；需要永久回退 ESP 或使用者空間元件時（同樣先預覽、加 `--execute` 生效）：

   ```bash
   sudo python3 tools/update.py rollback esp --execute
   python3 tools/update.py rollback macos --target user@<Yoga 的 IP> --execute
   ```

   從備份目錄回退時（`--from-backup`），只恢復 UniXNU 自己的檔案，並補回 ESP 上缺少的其他開機檔案。備份之後被其他系統更新過的開機檔案保持不變。

## 8. 進入桌面後的設定

### 自動亮度

X1E 環境光感測器透過 ADSP FastRPC `sensor_pd` listener 運作。啟用電池/QRTR 開機初始化後，顯示驅動會延遲啟動 listener，並每 5 秒重試 listener 與感測器探測。自動亮度沒有反應時，可檢查 `sysctl debug.x1e_fastrpc_status` 和 `sysctl debug.x1e_als_status`。

| 項目 | 做法 |
| --- | --- |
| **APFS 擴充** | 在開機參數中暫時加入 `x1e-apfs-grow=1`，開機一次，容器就會擴充至整個分割區；**擴充完成後務必從 `unixnu.toml` 移除該參數** |
| **開機參數長度上限** | 僅限 ASCII，有效長度 **≤ 1,023 位元組**（XNU `BOOT_LINE_LENGTH` = 1,024；`macos-dp` 佔 1,001 位元組，最長開機項目佔 1,012 位元組，餘 11 位元組）。追加 `x1e-camera=3`、`x1e-apfs-grow=1` 等參數前先執行 `python3 tools/check-bootargs-len.py` |
| **關閉系統自動更新** | 避免 macOS 自動升級破壞已配套的 `26C60` 信任快取與驅動基線：將 `/Library/Preferences/com.apple.SoftwareUpdate.plist` 中 `AutomaticDownload`、`AutomaticallyInstallMacOSUpdates`、`ConfigDataInstall`、`CriticalUpdateInstall` 設為 `0` |
| **新碟必查設定（自製碟避坑）** | 若依第 4.2 步自製全新系統碟，核對：① launchd 已停用 `com.apple.watchdogd`（漏設會在開機 ~90 秒觸發 `watchdogd exited` panic）；② `/Library/Preferences/com.apple.windowserver.plist` 與 `.GlobalPreferences.plist` 已設 `CAEnableFramebufferCompression=0`、`CAEnableIOSurfaceCompression=0`、`CAEnableDeepFramebuffer=0`（防黑畫面只見游標）；③ 已安裝並簽署 `x1e-absentd` |
| **GPU 加速** | 在 Mac（Apple Silicon 或 Intel `x86_64`）上先執行一次 `MAC_HOST=<你的 Mac> tools/stage4-native-metal/prepare-sources-on-mac.sh`（取得 NativeMetal `f884d7e` 與 Mesa `85fda3b`，套用 `v59` 和 `NativeMetal-x1e-fix-*` 修補並編譯 Mesa；更新儲存庫後若提示原始碼需要重新整理，加上 `--force` 重新執行一次），再執行 `MAC_HOST=<你的 Mac> tools/stage4-native-metal/build-bundle-on-mac.sh` 產生 `NativeAdrenoMetalV2.bundle`，再執行 `TARGET=user@<Yoga 的 IP> tools/macos/install-native-metal.sh` 安裝 |
| **外接顯示器 / 觸控螢幕** | 在 Mac 上執行 `clang -O2 -arch arm64 -o x1e-dp0d tools/stage1-kc/native-display/x1e-dp0d.c`，把 `x1e-dp0d` 與 `x1e-display-ready.sh` 複製到 Yoga 的 `/usr/local/libexec/`，把 `org.x1e.dp0.plist`、`org.x1e.display-ready.plist` 複製到 `/Library/LaunchDaemons/`（擁有者 `root:wheel`），再從開機選單選 `macOS 27 (90 Hz, native GPU, USB-C displays)`。3 個 USB-C 埠都能接 DP 顯示器，帶觸控的顯示器一條線即可 |
| **Wi-Fi** | 在 Yoga 的終端機執行 `sysctl -b debug.x1e_wifi_install > /tmp/i.sh && sudo sh /tmp/i.sh`，然後在選單列選擇網路 |
| **藍牙** | 在 Mac 或 Yoga 的 macOS 上執行 `tools/stage5-bt/build-bluetool-macos.sh`，在 Yoga 上安裝 `sudo install -o root -g wheel -m 755 build/stage5-bt/x1e-bluetool /usr/local/libexec/x1e-bluetool`（若於 Linux 交叉編譯，需在目標機補做 `sudo codesign -s - -f /usr/local/libexec/x1e-bluetool`）與 `sudo install -o root -g wheel -m 644 tools/stage5-bt/org.x1e.bluetool.plist /Library/LaunchDaemons/org.x1e.bluetool.plist`，再執行 `sudo launchctl disable system/com.apple.BlueTool && sudo launchctl bootout system /System/Library/LaunchDaemons/com.apple.BlueTool.plist 2>/dev/null; sudo launchctl enable system/org.x1e.bluetool && sudo launchctl bootstrap system /Library/LaunchDaemons/org.x1e.bluetool.plist && sudo launchctl kickstart -k system/com.apple.bluetoothd`（避免系統原版 `BlueTool` 結束碼 `1` 導致藍牙停在 `Address: NULL / State: Off`） |
| **音訊 / 感測器韌體** | 把 `/lib/firmware/qcom/x1e80100/LENOVO/83ED/` 複製到 macOS 的 `/private/var/firmware/qcom/x1e80100/LENOVO/83ED/` |
| **音訊 HAL / 影片硬體加速** | 在 Mac 上分別執行 `tools/stage1-kc/native-audio/hal/build-hal-on-mac.sh` 與 `tools/stage1-kc/native-video/daemon/build-daemon-on-mac.sh` |
| **守護替身與 Apple 帳號（`x1e-absentd`）** | `config/unixnu.toml` 的 `k27-deny-exec` 會將 `mobileactivationd`、`ospredictiond` 重新導向至 `/usr/local/libexec/x1e-absentd`（立即關閉其 Mach 服務連線）；`/usr/libexec/dasd` 維持啟用，讓 DuetActivityScheduler 與 iCloud 照片同步正常運作。在 Mac 或 Yoga 上執行 `tools/stage4-absentd/build.sh`，安裝已簽署的 `sudo install -o root -g wheel -m 755 build/stage4-absentd/x1e-absentd /usr/local/libexec/x1e-absentd`；若沿用的舊系統碟曾在 `launchd` 停用過 `com.apple.mobileactivationd`、`com.apple.apsd` 或 `com.apple.fairplayd`，需執行 `sudo launchctl enable` 重新啟用（否則登入 Apple 帳號時 `akd` 會在同步 XPC 等待 `mobileactivationd` 上每次卡滿 60s × 3 逾時轉圈） |
| **共享 Metal 著色器 / PCM 快取** | 選用：在 macOS 上執行 `sudo tools/stage4-native-metal/prewarm-ro-pcm-cache.sh` 預熱 `/Library/GPUBundles/NativeAdrenoMetal.cache/msl-modules-<osversion>`（供 Chromium/WebKit 等沙盒程序唯讀復用），並用 `tools/stage4-native-metal/sync-shared-air-cache.sh` 同步共享 IR3 快取 |

<a id="usb4"></a>

### USB4、Thunderbolt 與外接螢幕

只接螢幕時，先依上表安裝兩個顯示輔助程式，再選 `macos-dp`。使用 USB4 外接盒或 ThunderboltIP 網路橋接時，先依 6.1 節準備 26C60 核心與信任快取。在 Linux 下將 `/mnt/windows-ro` 換成自己的 Windows **唯讀**掛載點，將 6.1 節的 KC 建置指令換成下方指令。擷取的韌體存放在本機 `build/` 目錄。

```bash
tools/usb4/extract-uc-fw.sh "/mnt/windows-ro/Windows/System32/drivers/QcUsb4Filter8380.sys"
X1E_KC_PROFILE=26C60 X1E_USB4=1 tools/stage1-kc/build-kc-x1e.sh
python3 tools/check-bootargs-len.py
```

採用預設的 `WIFI_ADDON=1`，讓建置指令碼封裝 USB4 微控制器韌體。指令碼會執行 `verify_26c60.py --usb4-u1`。依第 7 節一併部署配套的 KC、ADT、信任快取與 GPU 附加檔。依上表安裝 ADSP 所需的音訊與感測器韌體以及顯示輔助程式。開機時選擇 `macos-usb4`，其中已包含 `x1e-usb4=7` 和 DP 參數，占用 1023 位元組中的 1012 位元組。

**4K 級螢幕 120 Hz**　`macos-dp` 和 `macos-usb4` 已包含 `x1e-dpr=2`。螢幕與線材支援 HBR3 四通道，且有 HBR2 無法承載的模式時，外接螢幕會直接以該更新率啟動，60 Hz 仍可在系統設定中選擇。頻寬放不下 24 位元色彩時，改用每通道 6 位元加抖動。螢幕宣告的時序超出顯示引擎的能力時，驅動程式維持解析度和更新率不變，縮短消隱區，這個時序並非螢幕所宣告。啟動失敗會退回 HBR2，直到下次插拔。部分應用程式的動畫會跟隨主要顯示器的更新率，把外接螢幕設為主要顯示器後可達到約 120 幀。畫面不穩定時，可改選 60 Hz，或將參數改為 `x1e-dpr=1`，讓連結維持 HBR2。[實測](benchmarks.md#release-26c60)

**在 macOS 確認連線**　左上為 Port 0，左下為 Port 1，右側為 Port 2。螢幕透過 USB-C 直連。換接硬碟時拔下螢幕線，接上外接盒。換回螢幕前先退出整顆外接硬碟，等所有卷宗消失再拔線。

```bash
sysctl debug.x1e_typec_status debug.x1e_dp0_status
sysctl -n debug.x1e_usb4_status
diskutil list external
system_profiler SPDisplaysDataType
```

使用實測的 ASM246x 外接盒與 WD Blue SN570 時，確認目標埠 `m=4`、`ds=1`、`spd=40G` 及 `link=G3x4`，再從 Finder 確認預期的卷宗都已掛載。斷線後可能仍顯示上一次的速度。接螢幕時確認 `m=2`、`hpd=1` 和目前的解析度與更新率。[實測資料](benchmarks.md#dec23)

在裝有 Python 3 的 Yoga 上執行 `python3 tools/usb4/check_panel.py`，可比對 IORegistry 與系統資訊中的 Thunderbolt 裝置樹，輸出僅含狀態與數量。檢查外接盒時加上 `--require-device`，檢查 ThunderboltIP 直連時加上 `--require-peer`。

**重新插入 ASM246x 後看得到硬碟盒卻找不到磁碟**。在 P0 或 P1，若 USB4 路由器為 `174c:2463`，且初次掃描只找到兩級 `1b21:2463` PCIe 橋接器，驅動程式會每隔 50 毫秒重新檢查一次 `03:00.0`，最多 30 次。只有連線世代和路由仍相符、連續兩次讀到同一個 NVMe 端點，才設定該端點。請用 `diskutil list external` 與 Finder 核對磁碟和掛載狀態。單靠 `spd=40G` 或雷電面板中的硬碟盒無法確認磁碟已就緒。P2 沿用原流程。

若 USB4 啟動失敗，請讓該埠保持空置，將螢幕接至運作正常的連接埠。下次開機可選 `macos-dp` 回到單獨使用 DP 的設定。預設建置為 `X1E_USB4=0`。手動寫入暫存器、強制斷線等硬體實驗需要在 `X1E_USB4=1` 的基礎上另加 `X1E_USB4_LAB=1` 編譯。

## 9. 還原與疑難排解

- **Metal 著色器 / Clang PCM 快取排錯**：沙盒瀏覽器會將編譯後的 MSL/IR3 著色器持久化至 `<應用程式快取>/com.apple.metal/x1e-nmv2-v1/`，並唯讀復用 `/Library/GPUBundles/NativeAdrenoMetal.cache/msl-modules-<osversion>`。如需排查快取問題，可設定 `NATIVE_METAL_DISABLE_RO_PCM=1` 關閉唯讀共享 PCM，或設定 `NATIVE_METAL_DISABLE_DISK_CACHE=1` 停用磁碟著色器快取。
- **Metal 舊版 `.metallib`（LLVM Bitcode v1）相容性**：`prepare-air-sources.py` 現已在 `bitcode_reader.cpp` 中解析模組級 `BLK_VALUE_SYMTAB`（`VST_CODE_ENTRY` 與 `VST_CODE_FNENTRY`），使舊 Xcode 預先編譯的 Bitcode v1 `.metallib`（例如 Telegram.app）能正確解析著色器函式與全域變數名稱；Bitcode v2（`STRTAB`）路徑維持不變，無需額外開關。
- **Metal AIR-to-IR3 平行著色器編譯調校**：`NativeAdrenoMetalV2` 預設啟用 4 槽平行 AIR-to-IR3 編譯池（`NATIVE_METAL_AIR_COMPILER_WORKERS=1..8`）並重疊冷啟動 VS/FS 管線階段編譯。除錯時可設 `NATIVE_METAL_AIR_COMPILER_WORKERS=1` 退回單槽序列編譯，或以 `NATIVE_METAL_AIR_COMPILER_IDLE_MS=<ms>` 調整閒置釋放逾時。
- **「照片」啟動退出或圖庫縮圖空白（[社群實測 #5](https://github.com/sqlsec/Snapdragon-Hackintosh/issues/5)）**。主線已合入 Photos/Color XR 像素與色域修復（PR #10，`b7acd86`），選用 `X1E_PHOTOS_XR=1` 建置現已同時修復 Color LCD 下「所有照片 / 月 / 年」圖庫縮圖空白與 NEON 554 寫回（詳見 [Photos XR 說明](../../tools/stage4-native-metal/photos/README.zh-TW.md)；預設仍為 `X1E_PHOTOS_XR=0`）。若仍在使用舊版或紀錄出現 `unsupported extended range format`，可將內建螢幕色彩描述檔從 Color LCD 暫時切為 sRGB IEC61966-2.1，再開啟「照片」，遇到回復提示選擇不重新開啟視窗。
- **16 GiB / X1E-78-100 的 83ED（社群實測）**。Yoga Slim 7x（83ED，X1E-78-100，12 核 4+4+4，16 GB）使用 `X1E_SOC=x1e-78-100-16g` 建置 ADT（`dram-base=0x880000000`、`dram-size=0x380000000`、12 個 MPIDR、8P+4E），開機項目保持 `cpus=12`，`hw.memsize = 17,179,869,184`；補丁 0035 在 12–16 GiB 區間將 `hw.memsize` / `mem_actual` 歸整為 16 GiB。16 GiB Slim 7x 的實體 DRAM 區間為 `0x800000000 .. 0xC00000000`（32 GiB 為 `0x800000000 .. 0x1000000000`）。
- **16 GiB / X1P-64-100 的 83ED（社群實測）**。Yoga Slim 7 14Q8X9（83ED，X1P-64-100，10 核 4+3+3，16 GB）使用 `X1E_SOC=x1p-64-100-16g` 建置 ADT（`dram-base=0x880000000`、`dram-size=0x380000000`、10 個 MPIDR、7P+3E），開機項目設 `cpus=10` 與 `x1e-gpu-va-gib=4`；補丁 0035 在 12–16 GiB 區間將 `hw.memsize` / `mem_actual` 歸整為 16 GiB。僅 16 GiB 記憶體的 Slim 7x 實體 DRAM 區間見[社群實測 #9](https://github.com/sqlsec/Snapdragon-Hackintosh/issues/9)（`0x800000000 .. 0xC00000000`，32 GiB 為 `0x800000000 .. 0x1000000000`）。
- **其他機型（[移植討論 #7](https://github.com/sqlsec/Snapdragon-Hackintosh/issues/7)）**。在 Linux 下執行 `python3 tools/board-info.py` 讀取板型、CPU 拓撲、NVMe 控制器和內建螢幕模式。ADT 預設仍為 83ED 的 12 核 X1E-78-100 與 32 GiB 配置，可用 `build_x1e_adt.py --soc` 選擇內建設定，或用 `--mpidrs`、`--dram-base`、`--dram-size`、`--ecore-count` 覆寫；X1P-42-100 等其他機型適配歡迎於 #7 彙整。

- **冷開機後時鐘停在 `2026-12-02` 無法同步（實測）**。`ArmDTPlatform` 在無硬體 RTC 讀回時以 `2026-12-02` 作為開機底值，連網後由 `timed` 透過 NTP 校回。若本機代理工具開啟了 **TUN + Fake-IP** 模式，需對 UDP 123 設定直連（`DST-PORT,123,DIRECT`）並在 `fake-ip-filter` 中排除 `time.apple.com`、`time.asia.apple.com`、`time.euro.apple.com` 與 `time*.g.aaplimg.com`，否則 `timed` 會因 Fake-IP 逾時無法校時。
- **「系統設定 → 使用者與群組」變更登入密碼報 `5103`（實測）**。由於缺少 Apple SEP，`SecureToken` 無法使用，屬於目前架構限制而非裝機損壞。
  新增帳號或變更密碼後，登入一直顯示密碼錯誤時，用管理員帳號執行 `sudo bash tools/macos/x1e-fix-user.sh 使用者名稱`，依提示重新設定密碼。它會先備份原記錄，失敗時還原。
- **Apple 帳號登入卡住並逾時（`akd` 回傳 `-7029`）或 iCloud 照片不同步（[社群實測 #69](https://github.com/sqlsec/Snapdragon-Hackintosh/issues/69)）**。Wi-Fi 驅動必須回報 en0 鏈路品質；可用 `echo 'show State:/Network/Interface/en0/LinkQuality' | scutil` 檢查（應回傳 20、50 或 100，而不是缺失或 -2）。iCloud 照片同步還需要 DuetActivityScheduler：不要把 `/usr/libexec/dasd` 放進 `k27-deny-exec`（預設 `config/unixnu.toml` 已不包含它）。
- **已知預期現象（勿誤判為故障）**。冷開機 Wi-Fi 自動連線約需 90–100 秒；開機偶發一次 `locationd` 報告（系統自動重啟）與日誌中的 `MTLAssetUpgraderD` / `akd BAA failed` 皆屬已知背景雜訊，不影響日常使用。
- **Chromium / Electron 大記憶體保留區自然對齊（39-bit VA）**：補丁 `0051-x1e-large-anon-mmap-natural-align.patch` 預設對 `>= 256 MiB` 的非固定 64 位元 `PROT_NONE` 匿名 `mmap()` 依最大 2 的冪因數（上限 128 GiB）自然對齊，並在碎片化時逐級減半退回原版 16 KiB 對齊，避免 V8 / Oilpan / PartitionAlloc 觸發 2 倍超額保留導致 448 GiB VA 耗盡崩潰。如需暫時退回原版配置策略，可執行 `sudo sysctl -w debug.x1e_mmap_large_align=0`（可用 `sysctl debug.x1e_mmap_large_align_hits` 查看命中次數）。
- **macOS 卡住或黑畫面**：長按電源鍵關機，再開機就會依原本的 BootOrder 回到 Windows 或 Linux。
- **查看上一次開機的核心日誌**：macOS 的驅動程式會把日誌寫到 iSC 分割區尾端的 512 KiB 環狀緩衝區。回到 Linux 後執行：

```bash
sudo tools/fetch-xnu-log.sh
```

- **開機項目亂掉了**：依備份中 `RESTORE.md` 的說明還原 ESP 與開機項目。
- **只想移除 macOS**：刪除 ESP 上的 `EFI/UniXNU/`，用 `efibootmgr -b <編號> -B` 刪除 UniXNU 開機項目，再刪除 APFS 與 iSC 兩個分割區。

回報 Issue 時請附上 `fetch-xnu-log.sh` 的輸出與你的 macOS 版本，**並刪除其中的序號與 UUID**。
