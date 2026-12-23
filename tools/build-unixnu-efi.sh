#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD_ROOT="$ROOT_DIR/build/edk2-env"
EDK2_DIR="$BUILD_ROOT/mu_basecore"
SRC_STAGE="$BUILD_ROOT/src"
WORK_DIR="$BUILD_ROOT/work"
OUT_EFI="$ROOT_DIR/build/efi"
JOBS="$(nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo 8)"

mkdir -p "$BUILD_ROOT" "$SRC_STAGE" "$WORK_DIR" "$OUT_EFI"

# Resolve LLVM clang + lld-link + llvm-lib directory on Linux or macOS (Homebrew llvm + lld).
CLANG_TOOLCHAIN_DIR="/usr/bin/"
if [ ! -x /usr/bin/lld-link ] || [ ! -x /usr/bin/llvm-lib ]; then
  TOOL_SHIM_DIR="$BUILD_ROOT/llvm-bin"
  mkdir -p "$TOOL_SHIM_DIR"
  FOUND_CLANG=""
  FOUND_LLD=""
  for prefix in /opt/homebrew/opt /usr/local/opt; do
    [ -z "$FOUND_CLANG" ] && [ -x "$prefix/llvm/bin/clang" ] && FOUND_CLANG="$prefix/llvm/bin/clang"
    [ -z "$FOUND_LLD" ] && [ -x "$prefix/lld/bin/lld-link" ] && FOUND_LLD="$prefix/lld/bin/lld-link"
    [ -z "$FOUND_LLD" ] && [ -x "$prefix/llvm/bin/lld-link" ] && FOUND_LLD="$prefix/llvm/bin/lld-link"
  done
  [ -z "$FOUND_CLANG" ] && FOUND_CLANG="$(command -v clang || true)"
  [ -z "$FOUND_LLD" ] && FOUND_LLD="$(command -v lld-link || true)"
  if [ -n "$FOUND_CLANG" ] && [ -n "$FOUND_LLD" ]; then
    ln -sf "$FOUND_CLANG" "$TOOL_SHIM_DIR/clang"
    ln -sf "${FOUND_CLANG}++" "$TOOL_SHIM_DIR/clang++" 2>/dev/null || ln -sf "$FOUND_CLANG" "$TOOL_SHIM_DIR/clang++"
    ln -sf "$FOUND_LLD" "$TOOL_SHIM_DIR/lld-link"
    CLANG_DIR="$(dirname "$FOUND_CLANG")"
    for tool in llvm-ar llvm-lib llvm-rc llvm-objcopy llvm-nm llvm-ranlib; do
      if [ -x "$CLANG_DIR/$tool" ]; then
        ln -sf "$CLANG_DIR/$tool" "$TOOL_SHIM_DIR/$tool"
      elif command -v "$tool" >/dev/null 2>&1; then
        ln -sf "$(command -v "$tool")" "$TOOL_SHIM_DIR/$tool"
      fi
    done
    CLANG_TOOLCHAIN_DIR="$TOOL_SHIM_DIR/"
  fi
fi

# mu_basecore release/202608 at the commit the published DarwinBoot.efi was built with
MU_BASECORE_COMMIT=20fa8d2f08786804a45a048d82aa705b1717fa3b
if [ ! -f "$EDK2_DIR/MdePkg/MdePkg.dec" ]; then
  echo "==> Cloning microsoft/mu_basecore (${MU_BASECORE_COMMIT:0:7}, shallow)..."
  git init -q "$EDK2_DIR"
  git -C "$EDK2_DIR" remote add origin https://github.com/microsoft/mu_basecore.git
  git -C "$EDK2_DIR" fetch -q --depth 1 origin "$MU_BASECORE_COMMIT"
  git -C "$EDK2_DIR" checkout -q --detach FETCH_HEAD
elif [ "$(git -C "$EDK2_DIR" rev-parse HEAD 2>/dev/null)" != "$MU_BASECORE_COMMIT" ]; then
  echo "WARNING: $EDK2_DIR is not at mu_basecore ${MU_BASECORE_COMMIT:0:7}; delete it to re-fetch the pinned commit" >&2
fi

# The DarwinBoot patches apply only on the pinned refs (tools/fetch-refs.sh)
for pin in UniXNU_UniXNU:60f73051caf28c05c8833412d10a07d5dab2943e UniXNU_DarwinBoot:5243c68ec332a227fe3680cd5da6d5a0e127035c; do
  have="$(git -C "$ROOT_DIR/refs/${pin%%:*}" rev-parse HEAD 2>/dev/null || true)"
  [ "$have" = "${pin#*:}" ] || { echo "ERROR: refs/${pin%%:*} is at ${have:-nothing}, expected ${pin#*:}; run tools/fetch-refs.sh" >&2; exit 1; }
done

if [ ! -f "$EDK2_DIR/MdePkg/Library/BaseFdtLib/libfdt/libfdt/fdt.c" ] || \
   [ ! -d "$EDK2_DIR/MdePkg/Library/MipiSysTLib/mipisyst/library/include" ] || \
   [ ! -d "$EDK2_DIR/BaseTools/Source/C/BrotliCompress/brotli/c" ]; then
  echo "==> Initializing required mu_basecore submodules..."
  git -C "$EDK2_DIR" submodule update --init --depth 1 \
    MdePkg/Library/BaseFdtLib/libfdt \
    MdePkg/Library/MipiSysTLib/mipisyst \
    BaseTools/Source/C/BrotliCompress/brotli
fi

if [ ! -x "$EDK2_DIR/BaseTools/Source/C/bin/GenFw" ]; then
  echo "==> Building EDK2 BaseTools C utilities..."
  make -C "$EDK2_DIR/BaseTools/Source/C" -j"$JOBS"
fi

# Copy read-only refs into build staging so refs/ stays 100% untouched
rm -rf "$SRC_STAGE/package" "$SRC_STAGE/DarwinBoot"
cp -a "$ROOT_DIR/refs/UniXNU_UniXNU/package" "$SRC_STAGE/package"
cp -a "$ROOT_DIR/refs/UniXNU_DarwinBoot" "$SRC_STAGE/DarwinBoot"
for p in "$ROOT_DIR"/patches/efi/unixnu-*.patch; do
  [ -f "$p" ] && patch -p1 -d "$SRC_STAGE/package" -i "$p"
done
for p in "$ROOT_DIR"/patches/efi/darwinboot-*.patch; do
  [ -f "$p" ] && patch -p1 -d "$SRC_STAGE/DarwinBoot" -i "$p"
done

export WORKSPACE="$WORK_DIR"
export PACKAGES_PATH="$SRC_STAGE/package:$SRC_STAGE/DarwinBoot:$EDK2_DIR"
export EDK_TOOLS_PATH="$EDK2_DIR/BaseTools"
export CONF_PATH="$WORK_DIR/Conf"
export PYTHON_COMMAND="python3"
export CLANG_BIN="$CLANG_TOOLCHAIN_DIR"
export PATH="$CLANG_TOOLCHAIN_DIR:$EDK_TOOLS_PATH/BinWrappers/PosixLike:$EDK_TOOLS_PATH/Source/C/bin:$PATH"

mkdir -p "$CONF_PATH"
for f in target tools_def build_rule; do
  cp -f "$EDK_TOOLS_PATH/Conf/$f.template" "$CONF_PATH/$f.txt"
done

echo "==> Building UniXNUPkg (RELEASE, AARCH64, CLANGPDB)..."
build -p UniXNUPkg/UniXNUPkg.dsc -a AARCH64 -b RELEASE -t CLANGPDB -n "$JOBS"

echo "==> Building DarwinBootPkg (RELEASE, AARCH64, CLANGPDB)..."
build -p DarwinBootPkg/DarwinBoot.dsc -a AARCH64 -b RELEASE -t CLANGPDB -n "$JOBS"

cp -f "$WORK_DIR/Build/UniXNU/RELEASE_CLANGPDB/AARCH64/UniXNU.efi" "$OUT_EFI/UniXNU.efi"
cp -f "$WORK_DIR/Build/UniXNU/RELEASE_CLANGPDB/AARCH64/HelloPayload.efi" "$OUT_EFI/HelloPayload.efi"
cp -f "$WORK_DIR/build/DarwinBoot/RELEASE_CLANGPDB/AARCH64/DarwinBoot.efi" "$OUT_EFI/DarwinBoot.efi"

echo "==> Built EFI binaries in $OUT_EFI:"
ls -lh "$OUT_EFI"
