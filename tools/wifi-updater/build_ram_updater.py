#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Build the On-ESP RAM Linux Wi-Fi Updater & Recovery bundle for Yoga Slim 7x (83ED).

Produces a self-contained `<out>/EFI/UniXNU/Updater/` payload (`vmlinuz`, `initramfs.img`,
`x1e80100-lenovo-yoga-slim7x.dtb`, `sources.json`) plus one-command installer helpers for
Linux/WSL2 (`install-wifi-updater.sh`) and Windows 11 PowerShell (`install-wifi-updater.ps1`).

Runs natively on macOS or Linux without root or Docker:
1. Fetches and SHA-256-verifies pinned Ubuntu `arm64` `.deb` packages (`linux-image-7.0.0-14-generic`,
   `linux-modules-7.0.0-14-generic`, `busybox-static`, `wpasupplicant`, `python3.12`, `ncurses-base`,
   `ca-certificates`, and required shared libraries).
2. Resolves the exact transitive `.ko` kernel module dependency closure for Snapdragon X Elite
   (PCIe, NVMe, WCN7850 `ath12k` Wi-Fi, I2C HID keyboard/touchpad, USB-C, clocks/RPMh/PMIC/battery).
3. Embeds the user's local machine firmware (`ath12k/WCN7850/hw2.0/` and `qcom/x1e80100/LENOVO/83ED/`)
   from `--firmware-dir` (never committed to git).
4. Mathematically verifies ELF64 dynamic linker closure (`PT_INTERP` + every `DT_NEEDED` `.so`)
   before packing a reproducible `newc` `cpio.gz` initramfs.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import lzma
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]

PORTS = "https://ports.ubuntu.com/ubuntu-ports"

KERNEL_RELEASE = "7.0.0-14-generic"
KERNEL_DEBS: Tuple[Dict[str, str], ...] = (
    {
        "name": "linux-image-7.0.0-14-generic",
        "url": f"{PORTS}/pool/main/l/linux-signed/linux-image-7.0.0-14-generic_7.0.0-14.14_arm64.deb",
        "filename": "linux-image-7.0.0-14-generic_7.0.0-14.14_arm64.deb",
        "sha256": "836616ee80c53ca3f03e87ba8809aac855fa357cfd9e901247567500820e735e",
    },
    {
        "name": "linux-modules-7.0.0-14-generic",
        "url": f"{PORTS}/pool/main/l/linux/linux-modules-7.0.0-14-generic_7.0.0-14.14_arm64.deb",
        "filename": "linux-modules-7.0.0-14-generic_7.0.0-14.14_arm64.deb",
        "sha256": "3de8c40e3260fa59338cde86c80379226d4405dfe778a3ad6ff7031483f8f58f",
    },
)

USERLAND_DEBS: Tuple[Dict[str, str], ...] = (
    {
        "name": "busybox-static",
        "url": f"{PORTS}/pool/main/b/busybox/busybox-static_1.36.1-6ubuntu3_arm64.deb",
        "filename": "busybox-static_1.36.1-6ubuntu3_arm64.deb",
        "sha256": "1a8c03948f99dfbb90efd93d9214418b416ac0737ed4c90938ebbcd645f10682",
    },
    {
        "name": "ca-certificates",
        "url": f"{PORTS}/pool/main/c/ca-certificates/ca-certificates_20240203_all.deb",
        "filename": "ca-certificates_20240203_all.deb",
        "sha256": "641de77d8f142cfd62a1a6f964ba67b20754d3337c480efb529d086075a06c9a",
    },
    {
        "name": "ncurses-base",
        "url": f"{PORTS}/pool/main/n/ncurses/ncurses-base_6.4+20240113-1ubuntu2_all.deb",
        "filename": "ncurses-base_6.4+20240113-1ubuntu2_all.deb",
        "sha256": "56dbac135d58e580c2c9e33d5fd7c215b48091a54e1d9fa3d41f538f4acbac5f",
    },
    {
        "name": "wpasupplicant",
        "url": f"{PORTS}/pool/main/w/wpa/wpasupplicant_2.10-21build4_arm64.deb",
        "filename": "wpasupplicant_2.10-21build4_arm64.deb",
        "sha256": "aa64de1a5773a6417d48874398f77fb4999c521ed6bd25ccc80537fd4addbb1d",
    },
    {
        "name": "python3.12-minimal",
        "url": f"{PORTS}/pool/main/p/python3.12/python3.12-minimal_3.12.3-1_arm64.deb",
        "filename": "python3.12-minimal_3.12.3-1_arm64.deb",
        "sha256": "c5ce70a0cc04dbe9e7e6a1bdf21c0989f7d7c69ef2fd53ff98a6d3ac00d02d5f",
    },
    {
        "name": "libpython3.12-minimal",
        "url": f"{PORTS}/pool/main/p/python3.12/libpython3.12-minimal_3.12.3-1_arm64.deb",
        "filename": "libpython3.12-minimal_3.12.3-1_arm64.deb",
        "sha256": "905e0dfd142df77fe170c6a4b19512cc627d95ee1df98a7d919936a3aad265f6",
    },
    {
        "name": "libpython3.12-stdlib",
        "url": f"{PORTS}/pool/main/p/python3.12/libpython3.12-stdlib_3.12.3-1_arm64.deb",
        "filename": "libpython3.12-stdlib_3.12.3-1_arm64.deb",
        "sha256": "f5669a5361bcb028bbbcf88d5811f83298278ae8247eff249164a5e0333c9a7e",
    },
    {
        "name": "libc6",
        "url": f"{PORTS}/pool/main/g/glibc/libc6_2.39-0ubuntu8_arm64.deb",
        "filename": "libc6_2.39-0ubuntu8_arm64.deb",
        "sha256": "04d7cb73e608b41713b63ef915577f7f5d75e95b1b33174e82e05687fdb6cfaf",
    },
    {
        "name": "libgcc-s1",
        "url": f"{PORTS}/pool/main/g/gcc-14/libgcc-s1_14-20240412-0ubuntu1_arm64.deb",
        "filename": "libgcc-s1_14-20240412-0ubuntu1_arm64.deb",
        "sha256": "bb1c262f2ac9aeb357d3344a06f22f1057306694f6200896775a03ecced08b13",
    },
    {
        "name": "libbz2-1.0",
        "url": f"{PORTS}/pool/main/b/bzip2/libbz2-1.0_1.0.8-5.1_arm64.deb",
        "filename": "libbz2-1.0_1.0.8-5.1_arm64.deb",
        "sha256": "89eefec795475ab9fd9bd13d74412a4ec49b06bffb3a3fbd3af78aed60941aa9",
    },
    {
        "name": "libcap2",
        "url": f"{PORTS}/pool/main/libc/libcap2/libcap2_2.66-5ubuntu2_arm64.deb",
        "filename": "libcap2_2.66-5ubuntu2_arm64.deb",
        "sha256": "88c75467ee09a14981661782bf62f4a0029458922245d7f22225c2ca4441eeee",
    },
    {
        "name": "libcrypt1",
        "url": f"{PORTS}/pool/main/libx/libxcrypt/libcrypt1_4.4.36-4build1_arm64.deb",
        "filename": "libcrypt1_4.4.36-4build1_arm64.deb",
        "sha256": "5cd73ba112507dabd8e43b528ca9f530719a370e014b8e3e797770e6e940cccf",
    },
    {
        "name": "libdb5.3t64",
        "url": f"{PORTS}/pool/main/d/db5.3/libdb5.3t64_5.3.28+dfsg2-7_arm64.deb",
        "filename": "libdb5.3t64_5.3.28+dfsg2-7_arm64.deb",
        "sha256": "b04d246b871e2e745538fa71ce2d1a127dfd65e7b1438bc6b8e2bb86538f519e",
    },
    {
        "name": "libdbus-1-3",
        "url": f"{PORTS}/pool/main/d/dbus/libdbus-1-3_1.14.10-4ubuntu4_arm64.deb",
        "filename": "libdbus-1-3_1.14.10-4ubuntu4_arm64.deb",
        "sha256": "c269be28a2ed45d08f85ca2e7eb8a333f7ef5b01a052f4ad561e6834fe4c8964",
    },
    {
        "name": "libexpat1",
        "url": f"{PORTS}/pool/main/e/expat/libexpat1_2.6.1-2build1_arm64.deb",
        "filename": "libexpat1_2.6.1-2build1_arm64.deb",
        "sha256": "f6cea0cbe617519480ab3501166eab7092a9a75332cb186c30eee8107da381b9",
    },
    {
        "name": "libffi8",
        "url": f"{PORTS}/pool/main/libf/libffi/libffi8_3.4.6-1build1_arm64.deb",
        "filename": "libffi8_3.4.6-1build1_arm64.deb",
        "sha256": "a4d4607144bc599328a913d7312761fd8f4a650d67c7d5058f1f3667d771d37c",
    },
    {
        "name": "libgcrypt20",
        "url": f"{PORTS}/pool/main/libg/libgcrypt20/libgcrypt20_1.10.3-2build1_arm64.deb",
        "filename": "libgcrypt20_1.10.3-2build1_arm64.deb",
        "sha256": "ef72eafe2393bdc23d37750a2c8ee025b0d61f8158397bd8bca21b5319b5e2c6",
    },
    {
        "name": "libgpg-error0",
        "url": f"{PORTS}/pool/main/libg/libgpg-error/libgpg-error0_1.47-3build2_arm64.deb",
        "filename": "libgpg-error0_1.47-3build2_arm64.deb",
        "sha256": "0dd8e2b5abba5ebbdc33cbb403367cebc29db9ea0a68970689f433fcc2255c0a",
    },
    {
        "name": "liblz4-1",
        "url": f"{PORTS}/pool/main/l/lz4/liblz4-1_1.9.4-1build1_arm64.deb",
        "filename": "liblz4-1_1.9.4-1build1_arm64.deb",
        "sha256": "ca49b1a29c5fc04533248d9bbe1b7fca75e38f6b9e808683a62b569541ef9d98",
    },
    {
        "name": "liblzma5",
        "url": f"{PORTS}/pool/main/x/xz-utils/liblzma5_5.6.1+really5.4.5-1_arm64.deb",
        "filename": "liblzma5_5.6.1+really5.4.5-1_arm64.deb",
        "sha256": "649856baf5e43a011c46b0fd3a2a1bad574f4663e0b90c39a3ac609f297d60b7",
    },
    {
        "name": "libncursesw6",
        "url": f"{PORTS}/pool/main/n/ncurses/libncursesw6_6.4+20240113-1ubuntu2_arm64.deb",
        "filename": "libncursesw6_6.4+20240113-1ubuntu2_arm64.deb",
        "sha256": "b301f776112fadae74852adb953e9b3f8ce5f896a4b927a916b402e51d8b08a9",
    },
    {
        "name": "libnl-3-200",
        "url": f"{PORTS}/pool/main/libn/libnl3/libnl-3-200_3.7.0-0.3build1_arm64.deb",
        "filename": "libnl-3-200_3.7.0-0.3build1_arm64.deb",
        "sha256": "dac93582da210a157bc4d9e34c1a55214823ed94adceb43d641912b56e8e5094",
    },
    {
        "name": "libnl-genl-3-200",
        "url": f"{PORTS}/pool/main/libn/libnl3/libnl-genl-3-200_3.7.0-0.3build1_arm64.deb",
        "filename": "libnl-genl-3-200_3.7.0-0.3build1_arm64.deb",
        "sha256": "d552b44c0fd50bd1d9f3e71c1a2bae321fc7ce0d0bd924813c59e0a8853c9e1d",
    },
    {
        "name": "libnl-route-3-200",
        "url": f"{PORTS}/pool/main/libn/libnl3/libnl-route-3-200_3.7.0-0.3build1_arm64.deb",
        "filename": "libnl-route-3-200_3.7.0-0.3build1_arm64.deb",
        "sha256": "978dc9ba1f36b2813138563776c7640bd6bd86fbe0a3a7da47cb8c93bfcd3807",
    },
    {
        "name": "libpcsclite1",
        "url": f"{PORTS}/pool/main/p/pcsc-lite/libpcsclite1_2.0.3-1build1_arm64.deb",
        "filename": "libpcsclite1_2.0.3-1build1_arm64.deb",
        "sha256": "5b107b3dc85fa6f3b051c63b4cbbd064d13543e9881dd777653f0e48c3d85d51",
    },
    {
        "name": "libreadline8t64",
        "url": f"{PORTS}/pool/main/r/readline/libreadline8t64_8.2-4build1_arm64.deb",
        "filename": "libreadline8t64_8.2-4build1_arm64.deb",
        "sha256": "7f46b2f3ca588cd2f05d2cfb6844017309760b4201105cdfda4b339f9e6c69da",
    },
    {
        "name": "libsqlite3-0",
        "url": f"{PORTS}/pool/main/s/sqlite3/libsqlite3-0_3.45.1-1ubuntu2_arm64.deb",
        "filename": "libsqlite3-0_3.45.1-1ubuntu2_arm64.deb",
        "sha256": "b71c08ea650c212b2c8fa5bbcef9957e5e85c8f5c484a85cfb8961a8271bf376",
    },
    {
        "name": "libssl3t64",
        "url": f"{PORTS}/pool/main/o/openssl/libssl3t64_3.0.13-0ubuntu3_arm64.deb",
        "filename": "libssl3t64_3.0.13-0ubuntu3_arm64.deb",
        "sha256": "d2207f12435060893997880a34d7ed91d14e163862d5d1394d51918d0723d7e0",
    },
    {
        "name": "libsystemd0",
        "url": f"{PORTS}/pool/main/s/systemd/libsystemd0_255.4-1ubuntu8_arm64.deb",
        "filename": "libsystemd0_255.4-1ubuntu8_arm64.deb",
        "sha256": "f608afcee73fd60999388deaa2a88e399601f5e55f6ff301f737602e0e76977e",
    },
    {
        "name": "libtinfo6",
        "url": f"{PORTS}/pool/main/n/ncurses/libtinfo6_6.4+20240113-1ubuntu2_arm64.deb",
        "filename": "libtinfo6_6.4+20240113-1ubuntu2_arm64.deb",
        "sha256": "e8d06277be81d0f6e7d49ce796a477a9fc88e755bf3048e0afe44fc14a310b72",
    },
    {
        "name": "libuuid1",
        "url": f"{PORTS}/pool/main/u/util-linux/libuuid1_2.39.3-9ubuntu6_arm64.deb",
        "filename": "libuuid1_2.39.3-9ubuntu6_arm64.deb",
        "sha256": "f168c956126f5051136a5ce6fc43e0eab4fc762ae9488ce5d3692ce54b6f1235",
    },
    {
        "name": "libzstd1",
        "url": f"{PORTS}/pool/main/libz/libzstd/libzstd1_1.5.5+dfsg2-2build1_arm64.deb",
        "filename": "libzstd1_1.5.5+dfsg2-2build1_arm64.deb",
        "sha256": "98568129024af1a71702d5a13f2e01c53afd5e2c3f71b2ee97fdd9a19cd97eda",
    },
    {
        "name": "zlib1g",
        "url": f"{PORTS}/pool/main/z/zlib/zlib1g_1.3.dfsg-3.1ubuntu2_arm64.deb",
        "filename": "zlib1g_1.3.dfsg-3.1ubuntu2_arm64.deb",
        "sha256": "66aaebb68401a88b4f70a5f48e1a516b611fdcaae15208d8aee677c556d2cf01",
    },
)

BUSYBOX_APPLETS = (
    "sh ash mount umount mkdir rmdir ln cat sed head tail tr awk cut sleep sync stty "
    "dd base64 gzip gunzip sha256sum stat cp mv rm printf echo reboot poweroff insmod "
    "rmmod lsmod modprobe depmod readlink realpath ls ip udhcpc date chown chmod du df "
    "free env grep wc kill ps pidof dmesg touch mktemp timeout hexdump find sort uniq clear"
).split()

STDLIB_DROP = (
    "test",
    "tests",
    "idlelib",
    "tkinter",
    "turtledemo",
    "ensurepip",
    "lib2to3",
    "pydoc_data",
    "unittest",
    "venv",
    "distutils",
    "__pycache__",
)

# Module path substrings we select as roots; `resolve_module_closure` then pulls in 100% of
# their transitive dependencies from `modules.dep` in topological load order!
X1E_MODULE_PATTERNS = (
    "drivers/platform/arm64/lenovo-yoga-slim7x",
    "drivers/nvme/host/nvme",
    "drivers/net/wireless/ath/ath12k/",
    "net/mac80211/",
    "net/wireless/cfg80211",
    "drivers/bus/mhi/",
    "net/qrtr/",
    "arch/arm64/crypto/aes-",
    "arch/arm64/crypto/ghash-",
    "crypto/ccm",
    "crypto/gcm",
    "crypto/cmac",
    "crypto/sha256",
    "crypto/arc4",
    "drivers/crypto/qcom-rng",
    "drivers/hid/i2c-hid/",
    "drivers/hid/usbhid/",
    "drivers/hid/hid-generic",
    "drivers/hid/hid-multitouch",
    "drivers/input/keyboard/gpio_keys",
    "drivers/input/misc/pm8941-pwrkey",
    "drivers/i2c/busses/i2c-qcom-geni",
    "drivers/spi/spi-geni-qcom",
    "drivers/dma/qcom/gpi",
    "drivers/dma/qcom/bam_dma",
    "drivers/hwspinlock/qcom_hwspinlock",
    "drivers/mailbox/qcom-apcs-ipc-mailbox",
    "drivers/mailbox/qcom-cpucp-mbox",
    "drivers/pci/controller/dwc/pcie-qcom",
    "drivers/pci/pwrctrl/pci-pwrctrl-pwrseq",
    "drivers/power/sequencing/pwrseq-qcom-wcn",
    "drivers/power/sequencing/pwrseq-pcie-m2",
    "drivers/power/reset/qcom-pon",
    "drivers/phy/qualcomm/",
    "drivers/phy/phy-snps-eusb2",
    "drivers/clk/qcom/",
    "drivers/cpufreq/qcom-cpufreq-hw",
    "drivers/interconnect/qcom/",
    "drivers/pinctrl/qcom/",
    "drivers/regulator/qcom",
    "drivers/regulator/fixed",
    "drivers/regulator/gpio-regulator",
    "drivers/mfd/qcom-spmi-pmic",
    "drivers/base/regmap/regmap-spmi",
    "drivers/nvmem/nvmem_qcom-spmi-sdam",
    "drivers/nvmem/nvmem_qfprom",
    "drivers/rtc/rtc-pm8xxx",
    "drivers/thermal/qcom/",
    "drivers/soc/qcom/",
    "drivers/pmdomain/qcom/",
    "drivers/rpmsg/",
    "drivers/remoteproc/qcom",
    "drivers/spmi/",
    "drivers/power/supply/qcom",
    "drivers/usb/dwc3/",
    "drivers/usb/host/xhci-plat-hcd",
    "drivers/usb/typec/ucsi/",
    "drivers/usb/typec/mux/ps883x",
    "drivers/usb/storage/",
    "drivers/net/usb/r8152",
    "drivers/net/usb/cdc_ether",
    "drivers/net/usb/cdc_ncm",
    "drivers/virtio/virtio_pci",
    "drivers/virtio/virtio_input",
    "drivers/net/virtio_net",
    "drivers/gpu/drm/virtio/virtio-gpu",
    "fs/fat/",
    "fs/efivarfs/",
    "fs/nls/nls_cp437",
    "fs/nls/nls_iso8859-1",
    "fs/nls/nls_utf8",
    "fs/nls/nls_ascii",
)

UDHCPC_SCRIPT_TEXT = """#!/bin/sh
set -e
[ -n "$1" ] || exit 1
case "$1" in
  deconfig)
    ip addr flush dev "$interface" || true
    ;;
  bound|renew)
    ip addr flush dev "$interface" || true
    ip addr add "$ip/${mask:-24}" dev "$interface"
    if [ -n "${router:-}" ]; then
      for r in $router; do
        ip route replace default via "$r" dev "$interface" && break
      done
    fi
    : > /run/resolv.conf
    for d in ${dns:-1.1.1.1 8.8.8.8}; do
      echo "nameserver $d" >> /run/resolv.conf
    done
    ;;
esac
"""

INIT_SCRIPT_TEXT = """#!/bin/sh
export PATH=/bin:/sbin:/usr/bin:/usr/sbin
export LC_ALL=C.UTF-8
export TERM=linux
export HOME=/run
export X1E_RAM_UPDATER=1

mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
mkdir -p /dev/pts /dev/shm /run /tmp /run/esp /run/x1e-updater
mount -t devpts devpts /dev/pts 2>/dev/null || true
mount -t tmpfs tmpfs /run
mount -t tmpfs tmpfs /tmp
mkdir -p /run/esp /run/x1e-updater
if [ -d /sys/firmware/efi/efivars ]; then
  mount -t efivarfs efivarfs /sys/firmware/efi/efivars 2>/dev/null || true
fi

# Silence kernel printk chatter over the interactive TUI and register modprobe helper
echo "1 4 1 7" > /proc/sys/kernel/printk 2>/dev/null || true
echo "/sbin/modprobe" > /proc/sys/kernel/modprobe 2>/dev/null || true
depmod -a 2>/dev/null || true

# Load X1E platform, storage, keyboard, USB, and Wi-Fi modules in topological order
if [ -f /etc/modules.load ]; then
  while IFS= read -r ko; do
    [ -n "$ko" ] && [ -f "$ko" ] && insmod "$ko" 2>/dev/null || true
  done < /etc/modules.load
fi

# Wait briefly for asynchronous PCIe / NVMe / I2C HID probing
i=0
while [ "$i" -lt 40 ]; do
  ls /dev/nvme*n1p* >/dev/null 2>&1 && break
  sleep 0.25
  i=$((i + 1))
done
# Retry module pass once deferred clocks/regulators settle
if [ -f /etc/modules.load ]; then
  while IFS= read -r ko; do
    [ -n "$ko" ] && [ -f "$ko" ] && insmod "$ko" 2>/dev/null || true
  done < /etc/modules.load
fi
sleep 1

# 15-minute unattended safety watchdog: auto-reboot back to default OS if left idle
(
  sleep 900
  sync
  reboot -f
) &

if [ -e /sys/class/graphics/fb0 ] && [ -c /dev/tty1 ]; then
  TTY=/dev/tty1
elif [ -c /dev/ttyAMA0 ]; then
  TTY=/dev/ttyAMA0
else
  TTY=/dev/console
fi
for arg in $(cat /proc/cmdline 2>/dev/null); do
  case "$arg" in
    x1e.tty=*) TTY="/dev/${arg#x1e.tty=}" ;;
  esac
done

while :; do
  clear >"$TTY" 2>&1 || true
  python3 /opt/x1e-updater/tools/wifi-updater/x1e_updater_ui.py <"$TTY" >"$TTY" 2>&1 && break
  echo "Updater UI exited; restarting in 3s (press Ctrl+C for emergency shell)..." >"$TTY"
  sleep 3 || /bin/sh <"$TTY" >"$TTY" 2>&1
done
sync
if [ "$(cat /run/x1e-action 2>/dev/null)" = "poweroff" ]; then
  poweroff -f
fi
reboot -f
"""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def fetch_verified(pin: Dict[str, str], cache_dir: Path) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    dst = cache_dir / pin["filename"]
    if dst.is_file() and sha256_file(dst) == pin["sha256"]:
        return dst
    tmp = cache_dir / f"{pin['filename']}.part"
    print(f"  downloading {pin['filename']}...", flush=True)
    urllib.request.urlretrieve(pin["url"], tmp)
    got = sha256_file(tmp)
    if got != pin["sha256"]:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(
            f"SHA-256 mismatch for {pin['filename']}: expected {pin['sha256']}, got {got}"
        )
    os.replace(tmp, dst)
    return dst


def decompress_zstd_bytes(data: bytes) -> bytes:
    try:
        from compression import zstd as py_zstd  # type: ignore[attr-defined]

        return py_zstd.decompress(data)
    except Exception:
        pass
    zstd_bin = shutil.which("zstd") or "/opt/homebrew/bin/zstd"
    if not os.path.exists(zstd_bin):
        zstd_bin = "/usr/local/bin/zstd"
    res = subprocess.run([zstd_bin, "-dc"], input=data, capture_output=True, check=True)
    return res.stdout


def iter_deb_data_tar(deb_path: Path) -> tarfile.TarFile:
    """Parse an `ar` `.deb` archive in pure Python and return an open TarFile for `data.tar.*`."""
    raw = deb_path.read_bytes()
    if raw[:8] != b"!<arch>\n":
        raise RuntimeError(f"{deb_path}: not a Debian ar archive")
    pos = 8
    while pos + 60 <= len(raw):
        hdr = raw[pos : pos + 60]
        name = hdr[:16].decode("ascii", errors="replace").strip().rstrip("/")
        size = int(hdr[48:58].decode("ascii").strip())
        body = raw[pos + 60 : pos + 60 + size]
        pos += 60 + size + (size & 1)
        if name.startswith("data.tar"):
            if name.endswith(".xz"):
                tar_bytes = lzma.decompress(body)
            elif name.endswith(".gz"):
                tar_bytes = gzip.decompress(body)
            elif name.endswith(".zst"):
                tar_bytes = decompress_zstd_bytes(body)
            elif name == "data.tar":
                tar_bytes = body
            else:
                raise RuntimeError(f"{deb_path}: unsupported member {name}")
            return tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:")
    raise RuntimeError(f"{deb_path}: missing data.tar member")


def extract_deb_into(deb_path: Path, dest: Path) -> None:
    """Extract a `.deb` archive into `dest`, safely handling directory symlinks (`/lib -> usr/lib`)."""
    dest.mkdir(parents=True, exist_ok=True)
    with iter_deb_data_tar(deb_path) as tf:
        for member in tf.getmembers():
            rel = member.name.lstrip("./")
            if not rel:
                continue
            target = dest / rel
            if member.isdir():
                if not target.exists():
                    target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() or target.is_symlink():
                if target.is_dir() and not target.is_symlink():
                    continue
                target.unlink()
            if member.issym():
                os.symlink(member.linkname, target)
            elif member.islnk():
                link_src = dest / member.linkname.lstrip("./")
                if link_src.is_file():
                    shutil.copy2(link_src, target)
            elif member.isfile():
                fobj = tf.extractfile(member)
                assert fobj is not None
                target.write_bytes(fobj.read())
                os.chmod(target, member.mode & 0o777)


def parse_ko_modinfo_deps(raw: bytes) -> List[str]:
    """Parse ELF64 `.modinfo` section from an uncompressed `.ko` to extract `depends=` names."""
    if len(raw) < 64 or raw[:4] != b"\x7fELF" or raw[4] != 2 or raw[5] != 1:
        raise RuntimeError("kernel module is not a 64-bit little-endian ELF")
    e_shoff, = struct.unpack_from("<Q", raw, 40)
    e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<HHH", raw, 58)
    if e_shoff == 0 or e_shnum == 0 or e_shstrndx >= e_shnum:
        return []
    str_hdr = e_shoff + e_shstrndx * e_shentsize
    _, _, _, _, str_off, str_sz = struct.unpack_from("<IIQQQQ", raw, str_hdr)
    shstrtab = raw[str_off : str_off + str_sz]

    deps: List[str] = []
    for idx in range(e_shnum):
        sh_hdr = e_shoff + idx * e_shentsize
        sh_name, _, _, _, sec_off, sec_sz = struct.unpack_from("<IIQQQQ", raw, sh_hdr)
        end_n = shstrtab.find(b"\x00", sh_name)
        sec_name = shstrtab[sh_name:end_n] if end_n != -1 else shstrtab[sh_name:]
        if sec_name != b".modinfo":
            continue
        for item in raw[sec_off : sec_off + sec_sz].split(b"\x00"):
            if item.startswith(b"depends="):
                val = item[8:].decode("ascii", errors="ignore").strip()
                if val:
                    for part in val.split(","):
                        p = part.strip()
                        if p and p not in deps:
                            deps.append(p)
    return deps


def _norm_mod_stem(path_or_name: str) -> str:
    base = path_or_name.rsplit("/", 1)[-1]
    stem = base.split(".", 1)[0]
    return stem.replace("-", "_")


def resolve_module_closure(
    modules_deb: Path,
    patterns: Sequence[str],
    dtb_out: Optional[Path],
) -> Tuple[List[Tuple[str, bytes]], Dict[str, List[str]], Optional[bytes]]:
    """Stream `linux-modules-*.deb`, extract Yoga DTB, and compute topological `.ko` closure
    directly from each module's ELF64 `.modinfo` (`depends=`) section without needing host `depmod`.
    """
    mod_prefix = f"lib/modules/{KERNEL_RELEASE}/"
    alt_mod_prefix = f"usr/lib/modules/{KERNEL_RELEASE}/"
    dtb_bytes: Optional[bytes] = None
    builtin_stems: Set[str] = set()
    all_ko_members: Dict[str, tarfile.TarInfo] = {}
    by_stem: Dict[str, str] = {}

    with iter_deb_data_tar(modules_deb) as tf:
        for m in tf.getmembers():
            rel = m.name.lstrip("./")
            if rel.endswith("/x1e80100-lenovo-yoga-slim7x.dtb") and m.isfile():
                fobj = tf.extractfile(m)
                if fobj:
                    dtb_bytes = fobj.read()
            mrel = None
            if rel.startswith(mod_prefix):
                mrel = rel[len(mod_prefix) :]
            elif rel.startswith(alt_mod_prefix):
                mrel = rel[len(alt_mod_prefix) :]
            if not mrel:
                continue
            if mrel == "modules.builtin" and m.isfile():
                fobj = tf.extractfile(m)
                if fobj:
                    for ln in fobj.read().decode("utf-8", errors="ignore").splitlines():
                        if ln.strip():
                            builtin_stems.add(_norm_mod_stem(ln.strip()))
            elif mrel.startswith("kernel/") and (mrel.endswith(".ko") or mrel.endswith(".ko.zst")) and m.isfile():
                all_ko_members[mrel] = m
                by_stem[_norm_mod_stem(mrel)] = mrel

        selected_roots = [
            mod for mod in all_ko_members if any(pat in mod for pat in patterns)
        ]
        if not selected_roots:
            raise RuntimeError("no X1E modules matched X1E_MODULE_PATTERNS")

        ko_cache: Dict[str, Tuple[str, bytes, List[str]]] = {}

        def load_ko(mrel: str) -> Tuple[str, bytes, List[str]]:
            cached = ko_cache.get(mrel)
            if cached is not None:
                return cached
            member = all_ko_members.get(mrel)
            if member is None:
                raise RuntimeError(f"module missing from archive: {mrel}")
            fobj = tf.extractfile(member)
            assert fobj is not None
            raw = fobj.read()
            if mrel.endswith(".ko.zst"):
                raw = decompress_zstd_bytes(raw)
                clean_name = mrel[:-4]
            else:
                clean_name = mrel
            dep_names = parse_ko_modinfo_deps(raw)
            dep_mrels: List[str] = []
            for dname in dep_names:
                dstem = _norm_mod_stem(dname)
                if dstem in by_stem:
                    dep_mrels.append(by_stem[dstem])
                elif dstem not in builtin_stems:
                    raise RuntimeError(f"unresolved module dependency {dname!r} required by {mrel}")
            res = (clean_name, raw, dep_mrels)
            ko_cache[mrel] = res
            return res

        ordered_mrels: List[str] = []
        visited: Set[str] = set()

        def visit(mrel: str) -> None:
            if mrel in visited:
                return
            visited.add(mrel)
            _, _, dep_mrels = load_ko(mrel)
            for dep_m in dep_mrels:
                visit(dep_m)
            ordered_mrels.append(mrel)

        for root_mod in sorted(selected_roots):
            visit(root_mod)

        extracted: List[Tuple[str, bytes]] = []
        clean_deps_map: Dict[str, List[str]] = {}
        for mrel in ordered_mrels:
            clean_name, raw, dep_mrels = load_ko(mrel)
            extracted.append((clean_name, raw))
            clean_deps_map[clean_name] = [load_ko(d)[0] for d in dep_mrels]

    if dtb_out and dtb_bytes:
        dtb_out.parent.mkdir(parents=True, exist_ok=True)
        dtb_out.write_bytes(dtb_bytes)
    return extracted, clean_deps_map, dtb_bytes


# ---------------------------------------------------------------------------
# Pure-Python ELF64 ARM64 Dynamic Linker Closure Verifier
# ---------------------------------------------------------------------------

def parse_elf64_deps(data: bytes) -> Optional[Tuple[Optional[str], List[str]]]:
    """Return `(interp, [dt_needed_sonames])` for a 64-bit little-endian ELF, or None if not dynamic ELF."""
    if len(data) < 64 or data[:4] != b"\x7fELF" or data[4] != 2 or data[5] != 1:
        return None
    e_type, e_machine = struct.unpack_from("<HH", data, 16)
    if e_type not in (2, 3):  # ET_EXEC or ET_DYN
        return None
    if e_machine != 183:  # EM_AARCH64
        raise RuntimeError(f"unexpected ELF machine {e_machine} (expected EM_AARCH64=183)")
    e_phoff, = struct.unpack_from("<Q", data, 32)
    e_phentsize, e_phnum = struct.unpack_from("<HH", data, 54)

    loads: List[Tuple[int, int, int, int]] = []
    interp: Optional[str] = None
    dyn_range: Optional[Tuple[int, int]] = None

    for i in range(e_phnum):
        off = e_phoff + i * e_phentsize
        p_type, p_flags, p_offset, p_vaddr, _, p_filesz, p_memsz, _ = struct.unpack_from("<IIQQQQQQ", data, off)
        if p_type == 1:  # PT_LOAD
            loads.append((p_vaddr, p_memsz, p_offset, p_filesz))
        elif p_type == 3:  # PT_INTERP
            interp = data[p_offset : p_offset + p_filesz].split(b"\0", 1)[0].decode("ascii", errors="replace")
        elif p_type == 2:  # PT_DYNAMIC
            dyn_range = (p_offset, p_filesz)

    if dyn_range is None:
        return interp, []

    def vaddr_to_foff(va: int) -> Optional[int]:
        for v0, msz, f0, fsz in loads:
            if v0 <= va < v0 + fsz:
                return f0 + (va - v0)
        return None

    dyn_off, dyn_sz = dyn_range
    needed_offsets: List[int] = []
    strtab_va: Optional[int] = None
    for pos in range(dyn_off, dyn_off + dyn_sz, 16):
        if pos + 16 > len(data):
            break
        d_tag, d_val = struct.unpack_from("<qQ", data, pos)
        if d_tag == 0:  # DT_NULL
            break
        if d_tag == 1:  # DT_NEEDED
            needed_offsets.append(d_val)
        elif d_tag == 5:  # DT_STRTAB
            strtab_va = d_val

    needed: List[str] = []
    if strtab_va is not None and needed_offsets:
        str_foff = vaddr_to_foff(strtab_va)
        if str_foff is not None:
            for s_off in needed_offsets:
                raw_s = data[str_foff + s_off : str_foff + s_off + 256].split(b"\0", 1)[0]
                needed.append(raw_s.decode("ascii", errors="replace"))
    return interp, needed


def verify_elf_closure(root: Path) -> Tuple[int, int]:
    """Verify every ELF binary and `.so` under `root` has its `PT_INTERP` and `DT_NEEDED` libraries."""
    lib_dirs = [
        root / "lib" / "aarch64-linux-gnu",
        root / "usr" / "lib" / "aarch64-linux-gnu",
        root / "lib",
        root / "usr" / "lib",
    ]
    available_libs: Set[str] = set()
    for d in lib_dirs:
        if d.is_dir():
            for p in d.iterdir():
                if p.exists() or p.is_symlink():
                    available_libs.add(p.name)

    checked_bins = 0
    checked_libs = 0
    missing: List[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink() or path.suffix == ".ko":
            continue
        head = path.read_bytes()[:4]
        if head != b"\x7fELF":
            continue
        parsed = parse_elf64_deps(path.read_bytes())
        if parsed is None:
            continue
        interp, needed = parsed
        rel = path.relative_to(root).as_posix()
        if ".so" in path.name:
            checked_libs += 1
        else:
            checked_bins += 1
        if interp:
            interp_p = root / interp.lstrip("/")
            if not interp_p.exists():
                missing.append(f"{rel}: missing interpreter {interp}")
        for soname in needed:
            if soname not in available_libs:
                missing.append(f"{rel}: missing shared library {soname}")
    if missing:
        raise RuntimeError("ELF dynamic linker check failed:\n  " + "\n  ".join(missing))
    return checked_bins, checked_libs


def write_newc_cpio_gz(root: Path, out_gz: Path) -> int:
    """Pack `root` into a deterministic `070701` newc cpio archive compressed with gzip."""
    cpio_buf = io.BytesIO()

    def write_record(name: str, mode: int, data: bytes, ino: int) -> None:
        nb = name.encode("utf-8") + b"\0"
        fields = [ino, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(nb), 0]
        hdr = b"070701" + b"".join(f"{n:08x}".encode("ascii") for n in fields)
        cpio_buf.write(hdr + nb + (b"\0" * (-(len(hdr) + len(nb)) % 4)))
        if data:
            cpio_buf.write(data + (b"\0" * (-len(data) % 4)))

    all_paths = sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix())
    for ino, path in enumerate(all_paths, 1):
        rel = path.relative_to(root).as_posix()
        st = path.lstat()
        mode = st.st_mode
        if path.is_symlink():
            data = os.readlink(path).encode("utf-8")
        elif path.is_file():
            data = path.read_bytes()
        else:
            data = b""
        write_record(rel, mode, data, ino)
    write_record("TRAILER!!!", 0, b"", 0)

    out_gz.parent.mkdir(parents=True, exist_ok=True)
    with open(out_gz, "wb") as raw_f:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_f, compresslevel=9, mtime=0) as gz:
            gz.write(cpio_buf.getvalue())
    return len(all_paths)


def copy_local_firmware(firmware_sources: Sequence[Path], dst_fw_root: Path) -> List[str]:
    """Copy local WCN7850 Wi-Fi and Lenovo 83ED SoC firmware into `usr/lib/firmware`."""
    copied: List[str] = []
    dst_fw_root.mkdir(parents=True, exist_ok=True)
    for src in firmware_sources:
        if not src.exists():
            continue
        if src.is_file() and src.name.endswith((".tar.gz", ".tgz")):
            with tarfile.open(src, "r:gz") as tf:
                tf.extractall(dst_fw_root)
            copied.append(src.name)
            continue
        if src.is_dir():
            # Accept either a `/lib/firmware`-shaped dir (`ath12k/...`, `qcom/...`) or backup parent
            roots = [src]
            if (src / "lib-firmware").is_dir():
                roots.append(src / "lib-firmware")
            for rdir in roots:
                for sub in ("ath12k", "qcom", "qca"):
                    cand = rdir / sub
                    if cand.is_dir():
                        shutil.copytree(cand, dst_fw_root / sub, dirs_exist_ok=True)
                        copied.append(f"{rdir.name}/{sub}")
                for reg in ("regulatory.db", "regulatory.db.p7s"):
                    if (rdir / reg).is_file():
                        shutil.copy2(rdir / reg, dst_fw_root / reg)
    return copied


def write_installer_scripts(bundle_root: Path) -> None:
    """Write one-command installer helpers for Linux/WSL2 and Windows 11 PowerShell."""
    sh_script = bundle_root / "install-wifi-updater.sh"
    sh_script.write_text(
        """#!/usr/bin/env bash
# Install the On-ESP X1E Wi-Fi Updater & Closed-Loop iSC Mailbox bootloader onto the UniXNU ESP/XBOOTLDR partition.
# Works automatically on Yoga Linux (`sudo ./install-wifi-updater.sh`) or with an explicit mount (`./install-wifi-updater.sh /mnt/s`).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ESP="${1:-}"
TEMP_MNT=""
cleanup() {
  if [ -n "$TEMP_MNT" ]; then
    umount "$TEMP_MNT" >/dev/null 2>&1 || true
    rmdir "$TEMP_MNT" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

if [ -z "$ESP" ]; then
  for c in /boot /efi /boot/efi; do
    if [ -d "$c/EFI/UniXNU" ]; then ESP="$c"; break; fi
  done
fi
if [ -z "$ESP" ] && [ "$(uname -s)" = "Linux" ] && [ "$(id -u)" = "0" ]; then
  for dev in /dev/nvme*n1p* /dev/sd*[0-9]; do
    [ -b "$dev" ] || continue
    tm=$(mktemp -d /tmp/x1e-esp-install.XXXXXX)
    if mount -t vfat "$dev" "$tm" >/dev/null 2>&1; then
      if [ -f "$tm/EFI/UniXNU/unixnu.toml" ]; then
        ESP="$tm"
        TEMP_MNT="$tm"
        break
      fi
      umount "$tm" >/dev/null 2>&1 || true
    fi
    rmdir "$tm" >/dev/null 2>&1 || true
  done
fi
[ -n "$ESP" ] && [ -d "$ESP/EFI/UniXNU" ] || { echo "Usage: sudo $0 [mounted-ESP-with-EFI/UniXNU]" >&2; exit 1; }

if [ -f "$HERE/EFI/UniXNU/UniXNU.efi" ]; then
  [ -f "$ESP/EFI/UniXNU/UniXNU.efi" ] && cp -f "$ESP/EFI/UniXNU/UniXNU.efi" "$ESP/EFI/UniXNU/UniXNU.prev.efi"
  cp -f "$HERE/EFI/UniXNU/UniXNU.efi" "$ESP/EFI/UniXNU/UniXNU.efi"
fi
if [ -f "$HERE/EFI/UniXNU/Drivers/DarwinBoot.efi" ]; then
  mkdir -p "$ESP/EFI/UniXNU/Drivers"
  [ -f "$ESP/EFI/UniXNU/Drivers/DarwinBoot.efi" ] && cp -f "$ESP/EFI/UniXNU/Drivers/DarwinBoot.efi" "$ESP/EFI/UniXNU/Drivers/DarwinBoot.prev.efi"
  cp -f "$HERE/EFI/UniXNU/Drivers/DarwinBoot.efi" "$ESP/EFI/UniXNU/Drivers/DarwinBoot.efi"
fi

mkdir -p "$ESP/EFI/UniXNU/Updater"
cp -f "$HERE/EFI/UniXNU/Updater/vmlinuz" "$ESP/EFI/UniXNU/Updater/vmlinuz"
cp -f "$HERE/EFI/UniXNU/Updater/initramfs.img" "$ESP/EFI/UniXNU/Updater/initramfs.img"
cp -f "$HERE/EFI/UniXNU/Updater/x1e80100-lenovo-yoga-slim7x.dtb" "$ESP/EFI/UniXNU/Updater/x1e80100-lenovo-yoga-slim7x.dtb"
if [ ! -f "$ESP/EFI/UniXNU/Updater/sources.json" ]; then
  cp -f "$HERE/EFI/UniXNU/Updater/sources.json" "$ESP/EFI/UniXNU/Updater/sources.json"
fi
python3 "$HERE/inject_menu_entry.py" "$ESP/EFI/UniXNU/unixnu.toml"
sync
echo "Installed X1E Wi-Fi & Closed-Loop Updater into $ESP/EFI/UniXNU/Updater/ and enabled boot menu entry!"
""",
        encoding="utf-8",
    )
    os.chmod(sh_script, 0o755)

    ps_script = bundle_root / "install-wifi-updater.ps1"
    ps_script.write_text(
        """# Run in Administrator PowerShell on Windows 11 to install X1E Wi-Fi & Closed-Loop Updater onto the UniXNU partition.
param([string]$EspDrive = "")
$ErrorActionPreference = "Stop"
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
$TempPart = $null
$TempLetter = $null

try {
  if (-not $EspDrive) {
    foreach ($v in Get-Volume | Where-Object { $_.FileSystem -eq "FAT32" -and $_.DriveLetter }) {
      $cand = "$($v.DriveLetter):"
      if (Test-Path "$cand\\EFI\\UniXNU\\unixnu.toml") { $EspDrive = $cand; break }
    }
  }
  if (-not $EspDrive) {
    $candidates = Get-Partition | Where-Object { (-not $_.DriveLetter) -and $_.Size -lt 8GB -and $_.Size -gt 64MB }
    foreach ($p in $candidates) {
      try {
        $p | Add-PartitionAccessPath -AssignDriveLetter -ErrorAction Stop
        $pRef = Get-Partition -DiskNumber $p.DiskNumber -PartitionNumber $p.PartitionNumber
        if ($pRef.DriveLetter) {
          $cand = "$($pRef.DriveLetter):"
          if (Test-Path "$cand\\EFI\\UniXNU\\unixnu.toml") {
            $EspDrive = $cand
            $TempPart = $pRef
            $TempLetter = "$($pRef.DriveLetter):\\"
            break
          }
          Remove-PartitionAccessPath -DiskNumber $pRef.DiskNumber -PartitionNumber $pRef.PartitionNumber -AccessPath "$($pRef.DriveLetter):\\" -ErrorAction SilentlyContinue
        }
      } catch {}
    }
  }
  if (-not $EspDrive -or -not (Test-Path "$EspDrive\\EFI\\UniXNU\\unixnu.toml")) {
    throw "Could not auto-locate EFI\\UniXNU\\unixnu.toml. Run as Administrator or pass -EspDrive S:"
  }

  if (Test-Path "$Here\\EFI\\UniXNU\\UniXNU.efi") {
    if (Test-Path "$EspDrive\\EFI\\UniXNU\\UniXNU.efi") {
      Copy-Item -Force "$EspDrive\\EFI\\UniXNU\\UniXNU.efi" "$EspDrive\\EFI\\UniXNU\\UniXNU.prev.efi"
    }
    Copy-Item -Force "$Here\\EFI\\UniXNU\\UniXNU.efi" "$EspDrive\\EFI\\UniXNU\\UniXNU.efi"
  }
  if (Test-Path "$Here\\EFI\\UniXNU\\Drivers\\DarwinBoot.efi") {
    New-Item -ItemType Directory -Force -Path "$EspDrive\\EFI\\UniXNU\\Drivers" | Out-Null
    if (Test-Path "$EspDrive\\EFI\\UniXNU\\Drivers\\DarwinBoot.efi") {
      Copy-Item -Force "$EspDrive\\EFI\\UniXNU\\Drivers\\DarwinBoot.efi" "$EspDrive\\EFI\\UniXNU\\Drivers\\DarwinBoot.prev.efi"
    }
    Copy-Item -Force "$Here\\EFI\\UniXNU\\Drivers\\DarwinBoot.efi" "$EspDrive\\EFI\\UniXNU\\Drivers\\DarwinBoot.efi"
  }

  $Dst = "$EspDrive\\EFI\\UniXNU\\Updater"
  New-Item -ItemType Directory -Force -Path $Dst | Out-Null
  Copy-Item -Force "$Here\\EFI\\UniXNU\\Updater\\vmlinuz" "$Dst\\vmlinuz"
  Copy-Item -Force "$Here\\EFI\\UniXNU\\Updater\\initramfs.img" "$Dst\\initramfs.img"
  Copy-Item -Force "$Here\\EFI\\UniXNU\\Updater\\x1e80100-lenovo-yoga-slim7x.dtb" "$Dst\\x1e80100-lenovo-yoga-slim7x.dtb"
  if (-not (Test-Path "$Dst\\sources.json")) {
    Copy-Item -Force "$Here\\EFI\\UniXNU\\Updater\\sources.json" "$Dst\\sources.json"
  }

  $TomlPath = "$EspDrive\\EFI\\UniXNU\\unixnu.toml"
  $Toml = [System.IO.File]::ReadAllText($TomlPath)
  if ($Toml -notmatch 'id\\s*=\\s*"x1e-updater"') {
    $Entry = @"

# On-ESP RAM Linux Wi-Fi Updater & Recovery environment.
[[entry]]
id = "x1e-updater"
title = "macOS 27 (Wi-Fi Updater & Recovery)"
type = "linux"
path = "Updater/vmlinuz"
initrd = "Updater/initramfs.img"
dtb = "Updater/x1e80100-lenovo-yoga-slim7x.dtb"
args = "rdinit=/init console=tty0 fbcon=font:TER16x32 clk_ignore_unused pd_ignore_unused arm64.nopauth iommu.passthrough=0 deferred_probe_timeout=30"
enabled = true
"@
    $Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($TomlPath, ($Toml.TrimEnd() + "`n" + $Entry), $Utf8NoBom)
  }
  Write-Host "Installed X1E Wi-Fi Updater to $Dst and updated $TomlPath!"
} finally {
  if ($TempPart -and $TempLetter) {
    Remove-PartitionAccessPath -DiskNumber $TempPart.DiskNumber -PartitionNumber $TempPart.PartitionNumber -AccessPath $TempLetter -ErrorAction SilentlyContinue
  }
}
""",
        encoding="utf-8",
    )

    injector = bundle_root / "inject_menu_entry.py"
    injector.write_text(
        """#!/usr/bin/env python3
import sys
from pathlib import Path

toml_path = Path(sys.argv[1])
text = toml_path.read_text(encoding="utf-8")
if 'id = "x1e-updater"' not in text:
    block = (
        '\\n# On-ESP RAM Linux Wi-Fi Updater & Recovery environment.\\n'
        '[[entry]]\\n'
        'id = "x1e-updater"\\n'
        'title = "macOS 27 (Wi-Fi Updater & Recovery)"\\n'
        'type = "linux"\\n'
        'path = "Updater/vmlinuz"\\n'
        'initrd = "Updater/initramfs.img"\\n'
        'dtb = "Updater/x1e80100-lenovo-yoga-slim7x.dtb"\\n'
        'args = "rdinit=/init console=tty0 fbcon=font:TER16x32 clk_ignore_unused pd_ignore_unused arm64.nopauth iommu.passthrough=0 deferred_probe_timeout=30"\\n'
        'enabled = true\\n'
    )
    anchor = '[[entry]]\\nid = "exit"'
    if anchor in text:
        text = text.replace(anchor, block.lstrip("\\n") + "\\n" + anchor, 1)
    else:
        text = text.rstrip() + "\\n" + block
    toml_path.write_text(text, encoding="utf-8")
""",
        encoding="utf-8",
    )
    os.chmod(injector, 0o755)


def build_updater_bundle(
    out_dir: Path,
    *,
    cache_dir: Path,
    firmware_dirs: Sequence[Path],
    dtb_override: Optional[Path],
    github_repo: str,
    lan_url: str,
    wifi_ssid: Optional[str] = None,
    wifi_psk: Optional[str] = None,
    unixnu_efi: Optional[Path] = None,
    darwinboot_efi: Optional[Path] = None,
) -> Dict[str, object]:
    print("[1/5] Fetching and verifying pinned Ubuntu arm64 packages...", flush=True)
    k_img_deb = fetch_verified(KERNEL_DEBS[0], cache_dir)
    k_mod_deb = fetch_verified(KERNEL_DEBS[1], cache_dir)
    u_debs = [fetch_verified(p, cache_dir) for p in USERLAND_DEBS]

    updater_esp = out_dir / "EFI" / "UniXNU" / "Updater"
    updater_esp.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="x1e-ram-build-") as td:
        work = Path(td)
        sysroot = work / "sysroot"
        root = work / "root"

        print("[2/5] Extracting kernel image, DTB, and transitive X1E module closure...", flush=True)
        k_tmp = work / "kernel"
        extract_deb_into(k_img_deb, k_tmp)
        vmlinuz_src = k_tmp / "boot" / f"vmlinuz-{KERNEL_RELEASE}"
        vmlinuz_bytes = vmlinuz_src.read_bytes()
        if vmlinuz_bytes[:2] != b"MZ":
            raise RuntimeError(f"{vmlinuz_src.name} is not an EFI PE/COFF MZ stub image")
        (updater_esp / "vmlinuz").write_bytes(vmlinuz_bytes)

        dtb_target = updater_esp / "x1e80100-lenovo-yoga-slim7x.dtb"
        modules_list, clean_deps_map, dtb_from_deb = resolve_module_closure(
            k_mod_deb,
            X1E_MODULE_PATTERNS,
            None if dtb_override else dtb_target,
        )
        if dtb_override:
            dtb_target.write_bytes(dtb_override.read_bytes())
        elif not dtb_from_deb:
            raise RuntimeError("x1e80100-lenovo-yoga-slim7x.dtb not found in kernel modules package; pass --dtb")

        print(f"      resolved {len(modules_list)} transitive X1E kernel modules.", flush=True)

        print("[3/5] Assembling arm64 userland (BusyBox, wpa_supplicant, Python 3.12, curses, TLS)...", flush=True)
        for deb in u_debs:
            extract_deb_into(deb, sysroot)

        for d in (
            "bin",
            "sbin",
            "usr/bin",
            "usr/sbin",
            "lib/aarch64-linux-gnu",
            "usr/lib",
            "usr/share/doc",
            "etc/ssl/certs",
            "proc",
            "sys",
            "dev",
            "run",
            "tmp",
            "opt/x1e-updater/tools/wifi-updater",
            "opt/x1e-updater/config",
        ):
            (root / d).mkdir(parents=True, exist_ok=True)
        (root / "usr/lib/aarch64-linux-gnu").symlink_to("../../lib/aarch64-linux-gnu")

        # BusyBox + applets (Ubuntu 24.04 usrmerge installs /usr/bin/busybox)
        bb_src = next((sysroot / p for p in ("usr/bin/busybox", "bin/busybox") if (sysroot / p).is_file()), None)
        if bb_src is None:
            raise RuntimeError("busybox binary not found in busybox-static package")
        shutil.copy2(bb_src, root / "bin/busybox")
        os.chmod(root / "bin/busybox", 0o755)
        for app in BUSYBOX_APPLETS:
            link_p = root / "bin" / app
            if not link_p.exists() and not link_p.is_symlink():
                link_p.symlink_to("busybox")
        for sbin_app in ("modprobe", "depmod", "insmod", "rmmod", "lsmod", "udhcpc", "reboot", "poweroff", "ip"):
            s_link = root / "sbin" / sbin_app
            if not s_link.exists() and not s_link.is_symlink():
                s_link.symlink_to("../bin/busybox")
        (root / "usr/bin/env").symlink_to("../../bin/busybox")

        # wpa_supplicant + wpa_cli
        for wbin in ("sbin/wpa_supplicant", "sbin/wpa_cli", "usr/sbin/wpa_supplicant", "usr/sbin/wpa_cli"):
            src_w = sysroot / wbin
            if src_w.is_file() and not src_w.is_symlink():
                dst_w = root / "sbin" / src_w.name
                shutil.copy2(src_w, dst_w)
                os.chmod(dst_w, 0o755)

        # Python 3.12 + stdlib + CA bundle + terminfo
        shutil.copy2(sysroot / "usr/bin/python3.12", root / "usr/bin/python3.12")
        os.chmod(root / "usr/bin/python3.12", 0o755)
        (root / "usr/bin/python3").symlink_to("python3.12")
        (root / "bin/python3").symlink_to("../usr/bin/python3.12")
        shutil.copytree(
            sysroot / "usr/lib/python3.12",
            root / "usr/lib/python3.12",
            symlinks=True,
            ignore=shutil.ignore_patterns(*STDLIB_DROP),
        )
        certs = sorted((sysroot / "usr/share/ca-certificates/mozilla").glob("*.crt"))
        (root / "etc/ssl/certs/ca-certificates.crt").write_bytes(
            b"".join(c.read_bytes().rstrip(b"\n") + b"\n" for c in certs)
        )
        (root / "etc/ssl/cert.pem").symlink_to("certs/ca-certificates.crt")
        for ti_src in ("lib/terminfo", "usr/share/terminfo"):
            if (sysroot / ti_src).is_dir():
                shutil.copytree(sysroot / ti_src, root / ti_src, symlinks=True, dirs_exist_ok=True)

        # Shared libraries (`ld-linux-aarch64.so.1` + every `.so*` from pinned debs)
        for lib_sub in ("lib/aarch64-linux-gnu", "usr/lib/aarch64-linux-gnu"):
            sdir = sysroot / lib_sub
            if not sdir.is_dir():
                continue
            for item in sorted(sdir.iterdir()):
                dst_item = root / "lib/aarch64-linux-gnu" / item.name
                if dst_item.exists() or dst_item.is_symlink():
                    continue
                if item.is_symlink():
                    dst_item.symlink_to(os.readlink(item))
                elif item.is_file():
                    shutil.copy2(item, dst_item)
                    os.chmod(dst_item, 0o755 if item.name.startswith("ld-linux") else 0o644)
        if (sysroot / "usr/lib/aarch64-linux-gnu/ossl-modules").is_dir():
            shutil.copytree(
                sysroot / "usr/lib/aarch64-linux-gnu/ossl-modules",
                root / "lib/aarch64-linux-gnu/ossl-modules",
                dirs_exist_ok=True,
            )
        (root / "lib/ld-linux-aarch64.so.1").symlink_to("aarch64-linux-gnu/ld-linux-aarch64.so.1")

        # Kernel modules + modules.dep + topological load list
        mod_base = root / "lib/modules" / KERNEL_RELEASE
        load_lines: List[str] = []
        moddep_lines: List[str] = []
        for rel_ko, ko_bytes in modules_list:
            ko_dst = mod_base / rel_ko
            ko_dst.parent.mkdir(parents=True, exist_ok=True)
            ko_dst.write_bytes(ko_bytes)
            load_lines.append(f"/lib/modules/{KERNEL_RELEASE}/{rel_ko}")
            rhs = " ".join(clean_deps_map.get(rel_ko, []))
            moddep_lines.append(f"{rel_ko}: {rhs}".rstrip())
        (mod_base / "modules.dep").write_text("\n".join(moddep_lines) + "\n", encoding="utf-8")
        (root / "etc/modules.load").write_text("\n".join(load_lines) + "\n", encoding="utf-8")

        # Local machine firmware (`WCN7850` Wi-Fi + `LENOVO/83ED` SoC firmware)
        fw_dst = root / "usr/lib/firmware"
        fw_copied = copy_local_firmware(firmware_dirs, fw_dst)
        (root / "lib/firmware").symlink_to("../usr/lib/firmware")
        has_wcn7850 = (fw_dst / "ath12k/WCN7850/hw2.0/amss.bin").is_file()
        print(
            f"      firmware sources imported: {fw_copied or ['(none)']} "
            f"(WCN7850 Wi-Fi firmware present: {has_wcn7850})",
            flush=True,
        )

        # Retain package copyright notices
        for notice in sysroot.glob("usr/share/doc/*/copyright"):
            ndir = root / "usr/share/doc" / notice.parent.name
            ndir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(notice, ndir / "copyright")

        # Embed our X1E Recovery + incremental update + iSC mailbox online update engine
        shutil.copy2(ROOT / "tools/update.py", root / "opt/x1e-updater/tools/update.py")
        shutil.copy2(ROOT / "tools/check-bootargs-len.py", root / "opt/x1e-updater/tools/check-bootargs-len.py")
        shutil.copy2(HERE / "x1e_net.py", root / "opt/x1e-updater/tools/wifi-updater/x1e_net.py")
        shutil.copy2(HERE / "x1e_isc_ota.py", root / "opt/x1e-updater/tools/wifi-updater/x1e_isc_ota.py")
        shutil.copy2(HERE / "x1e_updater_ui.py", root / "opt/x1e-updater/tools/wifi-updater/x1e_updater_ui.py")
        shutil.copy2(ROOT / "config/unixnu.toml", root / "opt/x1e-updater/config/unixnu.toml")

        # /init and /etc files
        (root / "init").write_text(INIT_SCRIPT_TEXT, encoding="utf-8")
        os.chmod(root / "init", 0o755)
        (root / "etc/udhcpc.script").write_text(UDHCPC_SCRIPT_TEXT, encoding="utf-8")
        os.chmod(root / "etc/udhcpc.script", 0o755)
        (root / "etc/hosts").write_text("127.0.0.1 localhost\n", encoding="utf-8")
        (root / "etc/nsswitch.conf").write_text("hosts: files dns\n", encoding="utf-8")
        (root / "etc/passwd").write_text("root:x:0:0:root:/run:/bin/sh\n", encoding="utf-8")
        (root / "etc/group").write_text("root:x:0:\n", encoding="utf-8")
        (root / "etc/resolv.conf").symlink_to("/run/resolv.conf")

        print("[4/5] Verifying ARM64 ELF64 dynamic linker & library closure...", flush=True)
        nbins, nlibs = verify_elf_closure(root)
        print(f"      verified {nbins} ARM64 executables and {nlibs} shared libraries (0 missing deps).", flush=True)

        print("[5/5] Packing reproducible newc cpio.gz initramfs...", flush=True)
        initrd_out = updater_esp / "initramfs.img"
        nfiles = write_newc_cpio_gz(root, initrd_out)

    sources_cfg = {
        "active": "github",
        "github_repo": github_repo,
        "lan_url": lan_url,
    }
    (updater_esp / "sources.json").write_text(
        json.dumps(sources_cfg, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    if wifi_ssid:
        wifi_blob = json.dumps({"profiles": {wifi_ssid: wifi_psk or ""}}, indent=2, ensure_ascii=False) + "\n"
        (updater_esp / "wifi.json").write_text(wifi_blob, encoding="utf-8")
        os.chmod(updater_esp / "wifi.json", 0o600)

    bundled_unixnu_efi = False
    if unixnu_efi is not None:
        raw_ux = unixnu_efi.read_bytes()
        if raw_ux[:2] != b"MZ":
            raise RuntimeError(f"{unixnu_efi}: not a PE32+ EFI executable")
        shutil.copy2(unixnu_efi, out_dir / "EFI" / "UniXNU" / "UniXNU.efi")
        bundled_unixnu_efi = True

    bundled_darwinboot_efi = False
    if darwinboot_efi is not None:
        raw_db = darwinboot_efi.read_bytes()
        if raw_db[:2] != b"MZ":
            raise RuntimeError(f"{darwinboot_efi}: not a PE32+ EFI driver")
        drv_dir = out_dir / "EFI" / "UniXNU" / "Drivers"
        drv_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(darwinboot_efi, drv_dir / "DarwinBoot.efi")
        bundled_darwinboot_efi = True

    write_installer_scripts(out_dir)

    summary = {
        "kernel_bytes": (updater_esp / "vmlinuz").stat().st_size,
        "initramfs_bytes": (updater_esp / "initramfs.img").stat().st_size,
        "dtb_bytes": (updater_esp / "x1e80100-lenovo-yoga-slim7x.dtb").stat().st_size,
        "total_esp_mib": round(
            sum(
                (updater_esp / f).stat().st_size
                for f in ("vmlinuz", "initramfs.img", "x1e80100-lenovo-yoga-slim7x.dtb")
            )
            / (1024 * 1024),
            2,
        ),
        "initramfs_entries": nfiles,
        "kernel_modules": len(modules_list),
        "wcn7850_firmware": has_wcn7850,
        "bundled_mailbox_unixnu_efi": bundled_unixnu_efi,
        "bundled_darwinboot_efi": bundled_darwinboot_efi,
    }
    (out_dir / "BUILD-SUMMARY.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print("\nBuild complete:")
    print(json.dumps(summary, indent=2))
    return summary


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out-dir", type=Path, default=ROOT / "build" / "wifi-updater-bundle")
    ap.add_argument("--cache-dir", type=Path, default=ROOT / "build" / "wifi-updater-cache")
    ap.add_argument(
        "--firmware-dir",
        action="append",
        type=Path,
        default=[],
        help="Local firmware dir or tar.gz (repeatable, e.g. /lib/firmware or ~/yoga-x1e-backup/firmware)",
    )
    ap.add_argument("--dtb", type=Path, default=None, help="Optional override x1e80100-lenovo-yoga-slim7x.dtb")
    ap.add_argument("--github-repo", default="sqlsec/Snapdragon-Hackintosh")
    ap.add_argument("--lan-url", default="http://192.168.1.100:8765")
    ap.add_argument("--wifi-ssid", default=None, help="Optional pre-seeded Wi-Fi SSID for auto-connect")
    ap.add_argument("--wifi-psk", default=None, help="Optional pre-seeded Wi-Fi password")
    ap.add_argument("--unixnu-efi", type=Path, default=None, help="Optional mailbox-enabled UniXNU.efi to bundle")
    ap.add_argument("--darwinboot-efi", type=Path, default=None, help="Optional DarwinBoot.efi to bundle")
    args = ap.parse_args(argv)

    fw_dirs = list(args.firmware_dir)
    if not fw_dirs and Path("/lib/firmware").is_dir():
        fw_dirs.append(Path("/lib/firmware"))

    build_updater_bundle(
        args.out_dir,
        cache_dir=args.cache_dir,
        firmware_dirs=fw_dirs,
        dtb_override=args.dtb,
        github_repo=args.github_repo,
        lan_url=args.lan_url,
        wifi_ssid=args.wifi_ssid,
        wifi_psk=args.wifi_psk,
        unixnu_efi=args.unixnu_efi,
        darwinboot_efi=args.darwinboot_efi,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
