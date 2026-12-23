// SPDX-License-Identifier: BSD-2-Clause-Patent
//
// X1EAdrenoGmu: Stage 4.3a clean-room GMU bring-up for Qualcomm X1E80100 Adreno X1-85
// (chip_id 0x43050c01, gmu_chipid 0x7050001) on bare-metal macOS 27 (EL1 under Gunyah).
//
// Register specifications from upstream Linux a6xx_gmu.c / a6xx_hfi.c / a7xx_catalog.c / a6xx_gmu.xml;
// ARM SMMUv2 native-4K context encoding inspired by MIT ArmSmmu4K and BSD-2-Clause-Patent UniXNU.

#include "X1EAdrenoGmu.h"
#include "X1EAdrenoCp.h"
#include "X1EAdrenoService.h"
#include "X1EGpuDcvsPolicy.h"
#include "X1EGpuSlumberPolicy.h"
#include "X1EGpuTlbBatch.h"
#include "X1EPlatformShared.h"

#include <IOKit/IOBufferMemoryDescriptor.h>
#include <IOKit/IODeviceMemory.h>
#include <IOKit/IOLib.h>
#include <IOKit/IOLocks.h>
#include <kern/clock.h>
#include <kern/thread.h>
#include <libkern/libkern.h>

extern "C" {
extern const uint8_t x1e_gmu_fw[];
extern const uint32_t x1e_gmu_fw_size;
extern boolean_t PE_parse_boot_argn(const char *arg_string, void *arg_ptr, int max_arg);
}

namespace {

// Physical windows (verified from X1E80100 DT and Stage 4.2)
static constexpr IOPhysicalAddress kCmdDbPhys    = 0x81C60000ULL;
static constexpr uint32_t          kCmdDbBytes   = 0x20000u;
static constexpr IOPhysicalAddress kQfpPhys      = 0x221C8000ULL;
static constexpr uint32_t          kQfpBytes     = 0x1000u;
static constexpr uint32_t          kQfpSpeedOff  = 0x118u;
static constexpr IOPhysicalAddress kGpuPhys      = 0x03D00000ULL;
static constexpr uint32_t          kGpuBytes     = 0x40000u;
static constexpr IOPhysicalAddress kRsccPhys     = 0x03D50000ULL;
static constexpr uint32_t          kRsccBytes    = 0x10000u;
static constexpr IOPhysicalAddress kGmuCorePhys  = 0x03D6A000ULL;
static constexpr uint32_t          kGmuCoreBytes = 0x35000u;
static constexpr IOPhysicalAddress kCxMiscPhys   = 0x03D9E000ULL;
static constexpr uint32_t          kCxMiscBytes  = 0x1000u;
static constexpr IOPhysicalAddress kGpuccPhys    = 0x03D90000ULL;
static constexpr uint32_t          kGpuccBytes   = 0xA000u;
static constexpr IOPhysicalAddress kSmmuPhys     = 0x03DA0000ULL;
static constexpr uint32_t          kSmmuBytes    = 0x40000u;
static constexpr IOPhysicalAddress kPdcPhys      = 0x0B280000ULL;
static constexpr uint32_t          kPdcBytes     = 0x10000u;

static constexpr uint32_t kGmuGpuDelta = 0x6A000u; // 0x03d6a000 - 0x03d00000
static constexpr uint32_t kGmuChipId   = 0x07050001u; // X1-85 (C512v2)

// GPUCC GX GDSCR offset
static constexpr uint32_t kCcGxGdscr   = 0x905Cu;

// GPU register dword offsets (relative to 0x03d00000)
static constexpr uint32_t kRegRbbmStatus   = 0x0210u;
static constexpr uint32_t kRegGbifQsbSide0 = 0x3C03u;

// GMU core register dword offsets (relative to GPU base; subtract kGmuGpuDelta after << 2)
static constexpr uint32_t kGmuCm3ItcmStart        = 0x1B400u;
static constexpr uint32_t kGmuCm3DtcmStart        = 0x1C400u;
static constexpr uint32_t kGmuCoreFwVersion       = 0x1D3F8u;
static constexpr uint32_t kGmuIcacheConfig        = 0x1F400u;
static constexpr uint32_t kGmuDcacheConfig        = 0x1F401u;
static constexpr uint32_t kGmuSysBusConfig        = 0x1F40Fu;
static constexpr uint32_t kGmuCm3SysReset         = 0x1F800u;
static constexpr uint32_t kGmuCm3BootConfig       = 0x1F801u;
static constexpr uint32_t kGmuCm3FwInitResult     = 0x1F81Cu;
static constexpr uint32_t kGmuCm3Cfg              = 0x1F82Du;
static constexpr uint32_t kGmuPowerCounterEnable  = 0x1F840u;
static constexpr uint32_t kGmuPowerCounterSelect0 = 0x1F841u;
static constexpr uint32_t kGmuPowerCounterXoclk0L = 0x1F844u;
static constexpr uint32_t kGmuPowerCounterXoclk0H = 0x1F845u;
static constexpr uint32_t kGmuCxFalIntf           = 0x1F8F0u;
static constexpr uint32_t kGmuCxFalNextIntf       = 0x1F8F1u;
static constexpr uint32_t kGmuHfiCtrlStatus       = 0x1F980u;
static constexpr uint32_t kGmuHfiQtblInfo         = 0x1F984u;
static constexpr uint32_t kGmuHfiQtblAddr         = 0x1F985u;
static constexpr uint32_t kGmuHfiCtrlInit         = 0x1F986u;
static constexpr uint32_t kGmu2HostIntrClr        = 0x1F991u;
static constexpr uint32_t kGmu2HostIntrInfo       = 0x1F992u;
static constexpr uint32_t kGmu2HostIntrMask       = 0x1F993u;
static constexpr uint32_t kHost2GmuIntrSet        = 0x1F994u;
static constexpr uint32_t kGmuGeneral8            = 0x1F9CDu;
static constexpr uint32_t kGmuGeneral9            = 0x1F9CEu;
static constexpr uint32_t kGmuGeneral10           = 0x1F9CFu;
static constexpr uint32_t kGmuAoHostIntrClr       = 0x23B04u;
static constexpr uint32_t kGmuAoHostIntrStatus    = 0x23B05u;
static constexpr uint32_t kGmuAoHostIntrMask      = 0x23B06u;
static constexpr uint32_t kGmuRbbmIntUnmaskedStat = 0x23B0Cu; // byte 0x8EC30
static constexpr uint32_t kGmuAoGpuCxBusyMask     = 0x23B0Eu;
static constexpr uint32_t kGmuAhbFenceCtrl        = 0x23B10u; // byte 0x8EC40
static constexpr uint32_t kGmuAhbFenceRange0      = 0x23B11u;

// RSCC register dword offsets (relative to 0x03d50000)
static constexpr uint32_t kRsccStatus0Drv0        = 0x0004u;
static constexpr uint32_t kRsccPdcSeqStartAddr    = 0x0008u;
static constexpr uint32_t kRsccPdcMatchLo         = 0x0009u;
static constexpr uint32_t kRsccPdcMatchHi         = 0x000Au;
static constexpr uint32_t kRsccPdcSlaveIdDrv0     = 0x000Bu;
static constexpr uint32_t kRsccHiddenTcsAddr0     = 0x000Du;
static constexpr uint32_t kRsccHiddenTcsData0     = 0x000Eu;
static constexpr uint32_t kRsccOverrideStartAddr  = 0x0100u;
static constexpr uint32_t kRsccSeqBusyDrv0        = 0x0101u; // byte 0x0404
static constexpr uint32_t kRsccSeqMem0A740        = 0x0154u;

// PDC register dword offsets (relative to 0x0b280000)
static constexpr uint32_t kPdcGpuEnable           = 0x1140u;
static constexpr uint32_t kPdcGpuSeqStartAddr     = 0x1148u;

// CX_MISC register dword offsets (relative to 0x03d9e000)
static constexpr uint32_t kCxMiscTcmRetCntl       = 0x0039u;

// GMU SMMU fixed IOVAs (matching Linux a6xx_gmu.c for A7xx)
static constexpr uint32_t kIovaIcache = 0x00004000u;
static constexpr uint32_t kSizeIcache = 0x003FC000u; // 4 MiB - 16 KiB (covers 0x4000..0x3fffff; fw max 0x324bf8)
static constexpr uint32_t kIovaDummy  = 0x60000000u;
static constexpr uint32_t kSizeDummy  = 0x00004000u; // 16 KiB
static constexpr uint32_t kIovaDebug  = 0x60400000u;
static constexpr uint32_t kSizeDebug  = 0x00007000u; // 28 KiB
static constexpr uint32_t kIovaLog    = 0x60800000u;
static constexpr uint32_t kSizeLog    = 0x00004000u; // 16 KiB
static constexpr uint32_t kIovaHfi    = 0x60804000u;
static constexpr uint32_t kSizeHfi    = 0x00004000u; // 16 KiB

static inline uint32_t rd32(volatile uint32_t *base, uint32_t byteOff)
{
    uint32_t v = base[byteOff / 4u];
    __asm__ volatile("dsb sy" ::: "memory");
    return v;
}

static inline void wr32(volatile uint32_t *base, uint32_t byteOff, uint32_t val)
{
    base[byteOff / 4u] = val;
    __asm__ volatile("dsb sy" ::: "memory");
}

static inline void wr64(volatile uint8_t *base, uint32_t byteOff, uint64_t val)
{
    *reinterpret_cast<volatile uint64_t *>(base + byteOff) = val;
    __asm__ volatile("dsb sy" ::: "memory");
}

static inline uint32_t gmuRd(volatile uint32_t *gmuBase, uint32_t dwordOff)
{
    return rd32(gmuBase, (dwordOff << 2) - kGmuGpuDelta);
}

static inline void gmuWr(volatile uint32_t *gmuBase, uint32_t dwordOff, uint32_t val)
{
    wr32(gmuBase, (dwordOff << 2) - kGmuGpuDelta, val);
}

static inline uint16_t u16le(const uint8_t *p)
{
    return static_cast<uint16_t>(p[0] | (static_cast<uint16_t>(p[1]) << 8));
}

static inline uint32_t u32le(const uint8_t *p)
{
    return static_cast<uint32_t>(u16le(p)) | (static_cast<uint32_t>(u16le(p + 2)) << 16);
}

struct MmioWin {
    IOMemoryMap *map = nullptr;
    volatile uint32_t *va = nullptr;

    bool open(IOPhysicalAddress phys, uint32_t bytes)
    {
        IOMemoryDescriptor *md = IOMemoryDescriptor::withPhysicalAddress(phys, bytes, kIODirectionInOut);
        if (!md) return false;
        map = md->createMappingInTask(kernel_task, 0, kIOMapAnywhere | kIOMapInhibitCache);
        md->release();
        if (!map) return false;
        va = reinterpret_cast<volatile uint32_t *>(map->getVirtualAddress());
        return va != nullptr;
    }

    ~MmioWin()
    {
        // Note: on active GMU, caller intentionally leaks/retains maps if needed;
        // here MmioWin is held in static state after bring-up.
    }
};

struct GmuBuf {
    IOBufferMemoryDescriptor *md = nullptr;
    IOMemoryMap *wcMap = nullptr;
    volatile uint32_t *cpu = nullptr;
    uint32_t iova = 0;
    uint32_t bytes = 0;

    bool alloc(uint32_t targetIova, uint32_t sizeBytes)
    {
        iova = targetIova;
        bytes = sizeBytes;
        md = IOBufferMemoryDescriptor::withOptions(
            static_cast<IOOptionBits>(kIODirectionInOut) | static_cast<IOOptionBits>(kIOMemoryKernelUserShared),
            sizeBytes, 4096u);
        if (!md) return false;
        if (md->prepare(kIODirectionInOut) != kIOReturnSuccess) return false;
        wcMap = md->createMappingInTask(kernel_task, 0, kIOMapAnywhere | kIOMapWriteCombineCache);
        if (!wcMap) {
            wcMap = md->createMappingInTask(kernel_task, 0, kIOMapAnywhere | kIOMapInhibitCache);
        }
        if (!wcMap) return false;
        cpu = reinterpret_cast<volatile uint32_t *>(wcMap->getVirtualAddress());
        for (uint32_t i = 0; i < sizeBytes / 4u; i++)
            cpu[i] = 0;
        __asm__ volatile("dsb sy" ::: "memory");
        return true;
    }
};

// Minimal native-4K ARMv8 page table arena (T0SZ=32 -> 3 levels: L1 -> L2 -> L3)
// All table pages are allocated NC/WC so SMMU table walks always observe writes immediately.
struct PageTableArena {
    static constexpr uint32_t kMaxPages = 32;
    IOBufferMemoryDescriptor *md = nullptr;
    IOMemoryMap *ncMap = nullptr;
    uint64_t *base = nullptr;
    uint64_t pagePhys[kMaxPages];
    uint32_t used = 0;

    bool init()
    {
        md = IOBufferMemoryDescriptor::withOptions(
            static_cast<IOOptionBits>(kIODirectionInOut) | static_cast<IOOptionBits>(kIOMemoryKernelUserShared),
            kMaxPages * 4096u, 4096u);
        if (!md) return false;
        if (md->prepare(kIODirectionInOut) != kIOReturnSuccess) return false;
        ncMap = md->createMappingInTask(kernel_task, 0, kIOMapAnywhere | kIOMapInhibitCache);
        if (!ncMap) return false;
        base = reinterpret_cast<uint64_t *>(ncMap->getVirtualAddress());
        memset(base, 0, kMaxPages * 4096u);
        for (uint32_t i = 0; i < kMaxPages; i++) {
            IOByteCount segLen = 0;
            IOPhysicalAddress pa = md->getPhysicalSegment(i * 4096u, &segLen);
            if (!pa || (pa & 4095ULL)) return false;
            pagePhys[i] = static_cast<uint64_t>(pa);
        }
        used = 1; // page 0 = L1 root
        __asm__ volatile("dsb sy" ::: "memory");
        return true;
    }

    int allocPage()
    {
        if (used >= kMaxPages) return -1;
        return static_cast<int>(used++);
    }

    uint64_t *pageVa(int idx) { return base + static_cast<size_t>(idx) * 512u; }

    bool mapBuffer(const GmuBuf &buf)
    {
        uint64_t *l1 = pageVa(0);
        // Track L2/L3 indices via a small lookup
        for (uint32_t off = 0; off < buf.bytes; off += 4096u) {
            IOByteCount segLen = 0;
            IOPhysicalAddress pa = buf.md->getPhysicalSegment(off, &segLen);
            if (!pa || (pa & 4095ULL)) return false;

            uint32_t va = buf.iova + off;
            uint32_t i1 = (va >> 30) & 0x3u;
            uint32_t i2 = (va >> 21) & 0x1FFu;
            uint32_t i3 = (va >> 12) & 0x1FFu;

            int l2Idx = -1;
            if ((l1[i1] & 3ULL) == 3ULL) {
                uint64_t p = l1[i1] & ~0xFFFULL;
                for (uint32_t k = 0; k < used; k++) {
                    if (pagePhys[k] == p) { l2Idx = static_cast<int>(k); break; }
                }
            } else {
                l2Idx = allocPage();
                if (l2Idx < 0) return false;
                l1[i1] = pagePhys[l2Idx] | 3ULL;
            }
            if (l2Idx < 0) return false;

            uint64_t *l2 = pageVa(l2Idx);
            int l3Idx = -1;
            if ((l2[i2] & 3ULL) == 3ULL) {
                uint64_t p = l2[i2] & ~0xFFFULL;
                for (uint32_t k = 0; k < used; k++) {
                    if (pagePhys[k] == p) { l3Idx = static_cast<int>(k); break; }
                }
            } else {
                l3Idx = allocPage();
                if (l3Idx < 0) return false;
                l2[i2] = pagePhys[l3Idx] | 3ULL;
            }
            if (l3Idx < 0) return false;

            uint64_t *l3 = pageVa(l3Idx);
            // L3 page descriptor: AF=1 (bit 10), SH=Outer (2<<8), AttrIdx=0 (NC 0x44), AP=RW, valid page (3)
            l3[i3] = static_cast<uint64_t>(pa) | (1ULL << 10) | (2ULL << 8) | 3ULL;
        }
        __asm__ volatile("dsb sy" ::: "memory");
        return true;
    }
};

// X1E80100 GPU OPP table (index 0 = off, 1..11 = safe 300..1250 MHz, 12..13 require speed-bin fuse check)
struct GpuOppEntry {
    uint32_t khz;
    uint32_t level;
    uint32_t peakKBps;
};
static constexpr GpuOppEntry kGpuOpps[] = {
    {       0u,   0u,        0u },
    {  300000u,  56u,  2136719u },
    {  390000u,  64u,  3000000u },
    {  550000u, 128u,  6074219u },
    {  687000u, 192u,  8171875u },
    {  744000u, 224u, 10687500u },
    {  800000u, 256u, 12449219u },
    {  925000u, 320u, 14398438u },
    { 1000000u, 384u, 14398438u },
    { 1100000u, 416u, 14398438u },
    { 1175000u, 432u, 14398438u },
    { 1250000u, 448u, 16500000u },
    { 1375000u, 452u, 16500000u },
    { 1500000u, 456u, 16500000u },
};
static constexpr uint32_t kNumGpuOpps = sizeof(kGpuOpps) / sizeof(kGpuOpps[0]);
static constexpr uint32_t kMinSafeOpp  = 1u;   // 300 MHz
static constexpr uint32_t kMaxSafeOpp  = 11u;  // 1250 MHz default fallback
static constexpr uint32_t kMaxTableOpp = 13u;  // 1500 MHz table top

static constexpr uint32_t kBwLevels[] = {
    0u, 2136719u, 3000000u, 6074219u, 8171875u,
    10687500u, 12449219u, 14398438u, 16500000u
};
static constexpr uint32_t kNumBwLevels = sizeof(kBwLevels) / sizeof(kBwLevels[0]);

static uint32_t bwIndexForOpp(uint32_t oppIdx)
{
    if (oppIdx < kMinSafeOpp) oppIdx = kMinSafeOpp;
    if (oppIdx >= kNumGpuOpps) oppIdx = kNumGpuOpps - 1u;
    for (uint32_t i = 1u; i < kNumBwLevels; i++) {
        if (kBwLevels[i] >= kGpuOpps[oppIdx].peakKBps)
            return i;
    }
    return kNumBwLevels - 1u;
}

struct __attribute__((packed)) HfiPerfTableMsg {
    uint32_t header;
    uint32_t num_gpu_levels;
    uint32_t num_gmu_levels;
    struct { uint32_t vote, acd, freq; } gx[16];
    struct { uint32_t vote, freq; } cx[4];
};

struct __attribute__((packed)) HfiBwTableMsg {
    uint32_t header;
    uint32_t bw_level_num;
    uint32_t cnoc_cmds_num;
    uint32_t ddr_cmds_num;
    uint32_t cnoc_wait_bitmask;
    uint32_t ddr_wait_bitmask;
    uint32_t cnoc_cmds_addrs[6];
    uint32_t cnoc_cmds_data[2][6];
    uint32_t ddr_cmds_addrs[8];
    uint32_t ddr_cmds_data[16][8];
};

// Retained global state so GMU SMMU tables and buffers stay pinned for boot lifetime
struct GmuBringupState {
    MmioWin gpu, rscc, gmuCore, cxMisc, smmu, pdc, gpucc;
    volatile uint32_t *gpuccVa = nullptr;
    PageTableArena pt;
    GmuBuf icache, dummy, debug, log, hfi;
    uint32_t hfiSeq = 0;
    IOLock *hfiLock = nullptr;
    bool hfiReady = false;
    bool oobGpuSetHeld = false;
    bool tablesCached = false;
    uint32_t fwVer = 0;
    HfiPerfTableMsg cachedPerfMsg{};
    HfiBwTableMsg   cachedBwMsg{};

    // G2: Current OPP / BW vote & DCVS governor state
    volatile bool     dcvsEnabled = false;
    volatile bool     systemSleeping = false;
    volatile uint32_t dcvsWaitToken = 0u;
    volatile uint32_t curOpp = 11u;
    volatile uint32_t curBwIdx = 8u;
    volatile uint32_t minOpp = 1u;
    volatile uint32_t maxOpp = 11u;
    volatile uint32_t busyPct = 0u;
    uint64_t measuredBusyNs = 0;
    volatile uint64_t dcvsChanges = 0;
    volatile uint64_t dcvsFailedVotes = 0;
    volatile uint64_t dcvsWakeBoosts = 0;
    volatile uint64_t activityCount = 0;
    volatile uint64_t swapCount = 0;
    volatile uint64_t computeCount = 0;

    // Route 2: QFPROM speed-bin & cmd-db OPP voltage bounds
    X1EGpuFuseInfo    fuseInfo{};
    volatile uint32_t cmdDbMaxOpp = 11u;
    volatile uint32_t fuseSafeMaxOpp = 11u;
};
static GmuBringupState gGmu;

// ---------------------------------------------------------------------------
// Step 1: Program GPU SMMU Bank 1 / ASID 1 / SMR[2] -> GMU SID 5
// ---------------------------------------------------------------------------
static bool setupGmuSmmu()
{
    if (!gGmu.smmu.open(kSmmuPhys, kSmmuBytes)) {
        IOLog("[x1e-gpu] SMMU full map failed\n");
        return false;
    }
    if (!gGmu.pt.init()) {
        IOLog("[x1e-gpu] GMU PT arena init failed\n");
        return false;
    }
    if (!gGmu.icache.alloc(kIovaIcache, kSizeIcache) ||
        !gGmu.dummy.alloc(kIovaDummy, kSizeDummy) ||
        !gGmu.debug.alloc(kIovaDebug, kSizeDebug) ||
        !gGmu.log.alloc(kIovaLog, kSizeLog) ||
        !gGmu.hfi.alloc(kIovaHfi, kSizeHfi)) {
        IOLog("[x1e-gpu] GMU buffer allocation failed\n");
        return false;
    }
    if (!gGmu.pt.mapBuffer(gGmu.icache) ||
        !gGmu.pt.mapBuffer(gGmu.dummy) ||
        !gGmu.pt.mapBuffer(gGmu.debug) ||
        !gGmu.pt.mapBuffer(gGmu.log) ||
        !gGmu.pt.mapBuffer(gGmu.hfi)) {
        IOLog("[x1e-gpu] GMU PT mapping failed (used=%u)\n", gGmu.pt.used);
        return false;
    }

    volatile uint32_t *smmu = gGmu.smmu.va;
    volatile uint8_t *smmu8 = reinterpret_cast<volatile uint8_t *>(smmu);
    uint32_t idr1 = rd32(smmu, 0x24u);
    uint32_t idr2 = rd32(smmu, 0x28u);
    uint32_t stride = (idr1 >> 31) ? 0x10000u : 0x1000u;
    uint32_t pages  = 1u << (((idr1 >> 28) & 7u) + 1u);
    uint32_t gr1    = stride;
    constexpr uint32_t kBank = 1u;
    constexpr uint32_t kAsid = 1u;
    constexpr uint32_t kSlot = 2u;
    constexpr uint32_t kSid  = 5u;
    uint32_t cb = (pages + kBank) * stride;
    uint32_t paCode = (idr2 >> 4) & 0xFu; // 2 = 40-bit PA on X1E80100

    // Ensure bank is disabled before programming
    wr32(smmu, cb + 0x00u, 0u);
    wr32(smmu, cb + 0x58u, 0xFFFFFFFFu); // clear FSR

    wr32(smmu, gr1 + kBank * 4u, 0x0001F300u);         // CBAR: S1 translation, S2 bypass
    wr32(smmu, gr1 + 0x800u + kBank * 4u, 0x00000001u); // CBA2R: VA64
    wr32(smmu, cb + 0x30u, 0x80802020u);                // TCR: TG1=4K, TG0=4K, EPD1=1, SH0=Outer, NC walk, T0SZ=32
    wr32(smmu, cb + 0x10u, (7u << 15) | (1u << 4) | paCode); // TCR2: SEP=7, AS=1, PASize
    wr64(smmu8, cb + 0x20u, (static_cast<uint64_t>(kAsid) << 48) | gGmu.pt.pagePhys[0]); // TTBR0
    wr64(smmu8, cb + 0x28u, static_cast<uint64_t>(kAsid) << 48); // TTBR1 (disabled via EPD1)
    wr32(smmu, cb + 0x38u, 0x0000FF44u); // MAIR0: idx0=NC(0x44), idx1=WBWA(0xff)
    wr32(smmu, cb + 0x3Cu, 0u);          // MAIR1

    // Invalidate CB TLB and sync
    wr32(smmu, cb + 0x618u, 0u);          // TLBIALL
    wr32(smmu, cb + 0x7F0u, 0xFFFFFFFFu); // TLBSYNC
    bool synced = false;
    for (unsigned i = 0; i < 10000u; i++) {
        if (!(rd32(smmu, cb + 0x7F4u) & 1u)) { synced = true; break; }
        IODelay(1);
    }

    // Enable CB1
    wr32(smmu, cb + 0x00u, 0x00001167u); // SCTLR: M|TRE|AFE|CFRE|CFIE|CFCFG|HUPCF|ASIDPNE

    // Route SID 5 -> CB1 via S2CR[2] then SMR[2]
    wr32(smmu, 0xC00u + kSlot * 4u, kBank);            // S2CR: TYPE=0 (Translation), CBNDX=1
    wr32(smmu, 0x800u + kSlot * 4u, 0x80000000u | kSid); // SMR: VALID | ID=5

    IOLog("[x1e-gpu] GMU_SMMU CB%u ready (ptPages=%u sync=%u): SCTLR=%#x TCR=%#x TCR2=%#x TTBR0=%#llx SMR[%u]=%#x S2CR[%u]=%#x\n",
          kBank, gGmu.pt.used, synced ? 1u : 0u,
          rd32(smmu, cb + 0x00u), rd32(smmu, cb + 0x30u), rd32(smmu, cb + 0x10u),
          (unsigned long long)((static_cast<uint64_t>(kAsid) << 48) | gGmu.pt.pagePhys[0]),
          kSlot, rd32(smmu, 0x800u + kSlot * 4u), kSlot, rd32(smmu, 0xC00u + kSlot * 4u));
    return synced;
}

// ---------------------------------------------------------------------------
// HFI queue structures & helpers
// ---------------------------------------------------------------------------
struct __attribute__((packed)) HfiQtblHdr {
    uint32_t version, size, qhdr0_offset, qhdr_size, num_queues, active_queues;
};

struct __attribute__((packed)) HfiQHdr {
    uint32_t status, iova, type, size, msg_size, dropped;
    uint32_t rx_watermark, tx_watermark, rx_request, tx_request;
    uint32_t read_index, write_index;
};

static void initHfiQueues()
{
    volatile uint8_t *base = reinterpret_cast<volatile uint8_t *>(gGmu.hfi.cpu);
    auto *tbl = reinterpret_cast<volatile HfiQtblHdr *>(base);
    auto *hdrs = reinterpret_cast<volatile HfiQHdr *>(base + sizeof(HfiQtblHdr));

    tbl->version       = 0;
    tbl->size          = sizeof(HfiQtblHdr) + 3u * sizeof(HfiQHdr);
    tbl->qhdr0_offset  = sizeof(HfiQtblHdr) >> 2;
    tbl->qhdr_size     = sizeof(HfiQHdr) >> 2;
    tbl->num_queues    = 3;
    tbl->active_queues = 3;

    for (uint32_t i = 0; i < 3u; i++) {
        hdrs[i].status       = 1;
        hdrs[i].iova         = gGmu.hfi.iova + (i + 1u) * 4096u;
        hdrs[i].type         = (10u << 8) | i; // CMD=0, RSP=1, DBG=2
        hdrs[i].size         = 4096u >> 2;     // 1024 dwords
        hdrs[i].msg_size     = 0;
        hdrs[i].dropped      = 0;
        hdrs[i].rx_watermark = 1;
        hdrs[i].tx_watermark = 1;
        hdrs[i].rx_request   = 1;
        hdrs[i].tx_request   = 0;
        hdrs[i].read_index   = 0;
        hdrs[i].write_index  = 0;
    }
    __asm__ volatile("dsb sy" ::: "memory");
}

static bool hfiSendAndWaitAck(uint32_t msgId, const void *payload, uint32_t byteSize,
                              const char *label, bool verbose = true)
{
    if (gGmu.hfiLock) IOLockLock(gGmu.hfiLock);

    uint32_t dwords = byteSize >> 2;
    uint32_t seq = (++gGmu.hfiSeq) & 0xFFFu;
    uint32_t hdrWord = (seq << 20) | (0u << 16) | (dwords << 8) | (msgId & 0xFFu);

    volatile uint8_t *base = reinterpret_cast<volatile uint8_t *>(gGmu.hfi.cpu);
    auto *qCmd = reinterpret_cast<volatile HfiQHdr *>(base + sizeof(HfiQtblHdr));
    auto *qRsp = qCmd + 1;
    auto *qDbg = qCmd + 2;
    volatile uint32_t *cmdRing = reinterpret_cast<volatile uint32_t *>(base + 4096u);
    volatile uint32_t *rspRing = reinterpret_cast<volatile uint32_t *>(base + 8192u);
    volatile uint32_t *dbgRing = reinterpret_cast<volatile uint32_t *>(base + 12288u);
    const uint32_t *src = reinterpret_cast<const uint32_t *>(payload);

    // Drain any pending GMU DBG queue entries and clear DBGQ bit (bit 2) so GMU never stalls on a full DBG ring
    auto drainDbg = [&]() {
        uint32_t dr = qDbg->read_index;
        uint32_t dw = qDbg->write_index;
        uint32_t dsz = qDbg->size ? qDbg->size : 1024u;
        if (dr != dw) {
            uint32_t w0 = 0, w1 = 0, w2 = 0;
            if (verbose) {
                w0 = dbgRing[dr % dsz];
                w1 = dbgRing[(dr + 1u) % dsz];
                w2 = dbgRing[(dr + 2u) % dsz];
            }
            qDbg->read_index = dw;
            __asm__ volatile("dsb sy" ::: "memory");
            gmuWr(gGmu.gmuCore.va, kGmu2HostIntrClr, (1u << 2));
            if (verbose) {
                IOLog("[x1e-gpu] HFI DBG drained (r=%u->%u): w0=%#x w1=%#x w2=%#x\n", dr, dw, w0, w1, w2);
            }
        }
    };
    drainDbg();

    uint32_t widx = qCmd->write_index;
    uint32_t qsz = qCmd->size;
    for (uint32_t i = 0; i < dwords; i++) {
        uint32_t word = (i == 0) ? hdrWord : src[i];
        cmdRing[(widx + i) % qsz] = word;
    }
    __asm__ volatile("dsb sy" ::: "memory");
    qCmd->write_index = (widx + dwords) % qsz;
    __asm__ volatile("dsb sy" ::: "memory");

    // Ring HOST2GMU doorbell bit 0
    gmuWr(gGmu.gmuCore.va, kHost2GmuIntrSet, 1u);

    // Poll response queue for matching ACK (up to 100 ms, matching UniXNU GpuPowerProbe)
    for (unsigned t = 0; t < 1000u; t++) {
        drainDbg();
        uint32_t ridx = qRsp->read_index;
        uint32_t rwidx = qRsp->write_index;
        while (ridx != rwidx) {
            uint32_t rh = rspRing[ridx];
            uint32_t rId = rh & 0xFFu;
            uint32_t rDwords = (rh >> 8) & 0xFFu;
            if (rDwords == 0) rDwords = 1;
            uint32_t retHdr = rspRing[(ridx + 1u) % qsz];
            uint32_t errCode = rspRing[(ridx + 2u) % qsz];
            ridx = (ridx + rDwords) % qsz;
            qRsp->read_index = ridx;
            __asm__ volatile("dsb sy" ::: "memory");

            if (rId != 100u /* HFI_F2H_MSG_ERROR */ && retHdr == hdrWord) {
                gmuWr(gGmu.gmuCore.va, kGmu2HostIntrClr, 1u);
                if (verbose || errCode != 0) {
                    IOLog("[x1e-gpu] HFI[%s] ACK ok (id=%u seq=%u err=%#x time=%u00us)\n",
                          label, rId, seq, errCode, t);
                }
                if (gGmu.hfiLock) IOLockUnlock(gGmu.hfiLock);
                return errCode == 0;
            }
            if (rId == 100u) {
                IOLog("[x1e-gpu] HFI[%s] ERROR msg code=%#x\n", label, retHdr);
            }
        }
        IODelay(100);
    }

    uint32_t ao = gmuRd(gGmu.gmuCore.va, kGmuAoHostIntrStatus);
    uint32_t g2h = gmuRd(gGmu.gmuCore.va, kGmu2HostIntrInfo);
    IOLog("[x1e-gpu] HFI[%s] TIMEOUT (seq=%u ao=%#x g2h=%#x cmd=%u/%u rsp=%u/%u dbg=%u/%u)\n",
          label, seq, ao, g2h,
          qCmd->read_index, qCmd->write_index,
          qRsp->read_index, qRsp->write_index,
          qDbg->read_index, qDbg->write_index);
    if (gGmu.hfiLock) IOLockUnlock(gGmu.hfiLock);
    return false;
}

static bool loadGmuFirmwareImages()
{
    uint32_t off = 0, loadedBlks = 0;
    while (off + 16u <= x1e_gmu_fw_size) {
        uint32_t addr = u32le(x1e_gmu_fw + off + 0);
        uint32_t size = u32le(x1e_gmu_fw + off + 4);
        const uint8_t *payload = x1e_gmu_fw + off + 16u;
        if (off + 16u + size > x1e_gmu_fw_size) {
            IOLog("[x1e-gpu] GMU fw truncated at off=%#x\n", off);
            return false;
        }
        if (size > 0) {
            if (addr < 0x4000u && addr + size <= 0x4000u) {
                uint32_t regBase = kGmuCm3ItcmStart + (addr >> 2);
                for (uint32_t w = 0; w < size / 4u; w++)
                    gmuWr(gGmu.gmuCore.va, regBase + w, u32le(payload + w * 4u));
            } else if (addr >= 0x10004000u && addr + size <= 0x10008000u) {
                uint32_t regBase = kGmuCm3DtcmStart + ((addr - 0x10004000u) >> 2);
                for (uint32_t w = 0; w < size / 4u; w++)
                    gmuWr(gGmu.gmuCore.va, regBase + w, u32le(payload + w * 4u));
            } else if (addr >= kIovaIcache && addr + size <= kIovaIcache + kSizeIcache) {
                uint32_t dstOff = (addr - kIovaIcache) >> 2;
                for (uint32_t w = 0; w < size / 4u; w++)
                    gGmu.icache.cpu[dstOff + w] = u32le(payload + w * 4u);
            } else {
                IOLog("[x1e-gpu] GMU fw unmatched block addr=%#x size=%#x\n", addr, size);
                return false;
            }
            loadedBlks++;
        }
        off += 16u + size;
    }
    __asm__ volatile("dsb sy" ::: "memory");

    gGmu.fwVer = gmuRd(gGmu.gmuCore.va, kGmuCoreFwVersion);
    IOLog("[x1e-gpu] GMU fw loaded (%u blocks, %u bytes): version=%#x (v%u.%u.%u)\n",
          loadedBlks, x1e_gmu_fw_size, gGmu.fwVer,
          (gGmu.fwVer >> 28) & 0xFu, (gGmu.fwVer >> 16) & 0xFFFu, gGmu.fwVer & 0xFFFFu);
    return true;
}

static bool bootGmuCm3AndHfi(bool reloadFirmware, bool verbose)
{
    gmuWr(gGmu.gmuCore.va, kGmuCm3SysReset, 1u);
    gmuWr(gGmu.gmuCore.va, kGmu2HostIntrClr, 0xFFFFFFFFu);
    gmuWr(gGmu.gmuCore.va, kGmu2HostIntrMask, 0xFFFFFFFFu);
    gmuWr(gGmu.gmuCore.va, kGmuAoHostIntrClr, 0xFFFFFFFFu);
    gmuWr(gGmu.gmuCore.va, kGmuAoHostIntrMask, 0xFFFFFFFFu);

    // FAL10 veto + TCM retention
    gmuWr(gGmu.gmuCore.va, kGmuCxFalNextIntf, 1u);
    gmuWr(gGmu.gmuCore.va, kGmuCxFalIntf, 1u);
    wr32(gGmu.cxMisc.va, kCxMiscTcmRetCntl * 4u, 1u);

    initHfiQueues();

    if (reloadFirmware && !loadGmuFirmwareImages())
        return false;

    const uint32_t fwVer = gGmu.fwVer ? gGmu.fwVer : gmuRd(gGmu.gmuCore.va, kGmuCoreFwVersion);

    // Program GMU boot configuration registers
    gmuWr(gGmu.gmuCore.va, kGmuCm3FwInitResult, 0u);
    gmuWr(gGmu.gmuCore.va, kGmuCm3BootConfig, 2u);
    gmuWr(gGmu.gmuCore.va, kGmuHfiQtblAddr, gGmu.hfi.iova);
    gmuWr(gGmu.gmuCore.va, kGmuHfiQtblInfo, 1u);
    gmuWr(gGmu.gmuCore.va, kGmuAhbFenceRange0, 0x80000000u | (0x32u << 18) | 0x8A0u);
    gmuWr(gGmu.gmuCore.va, kGmuCm3Cfg, 0x4052u);
    gmuWr(gGmu.gmuCore.va, kGmuGeneral10, kGmuChipId);
    gmuWr(gGmu.gmuCore.va, kGmuGeneral8, gGmu.log.iova | ((gGmu.log.bytes / 4096u) - 1u));

    // A640/A7xx CX GBIF QSB sideband config
    for (uint32_t i = 0; i < 4u; i++)
        wr32(gGmu.gpu.va, (kRegGbifQsbSide0 + i) * 4u, 0x00071620u);

    gmuWr(gGmu.gmuCore.va, kGmuSysBusConfig, 1u);
    gmuWr(gGmu.gmuCore.va, kGmuIcacheConfig, 1u);
    gmuWr(gGmu.gmuCore.va, kGmuDcacheConfig, 1u);
    gmuWr(gGmu.gmuCore.va, kGmuGeneral9, 0u);

    // Release Cortex-M3 from reset!
    gmuWr(gGmu.gmuCore.va, kGmuCm3SysReset, 0u);

    // Poll CM3_FW_INIT_RESULT (up to 50 ms)
    uint32_t mask = (fwVer <= 0x20010004u) ? 0xFFFFFFFFu : 0x1FFu;
    uint32_t expect = (fwVer <= 0x20010004u) ? 0xBABEFACEu : 0x100u;
    uint32_t initRes = 0;
    bool fwReady = false;
    unsigned elapsedUs = 0;
    for (unsigned i = 0; i < 500u; i++) {
        initRes = gmuRd(gGmu.gmuCore.va, kGmuCm3FwInitResult);
        if ((initRes & mask) == expect) {
            fwReady = true;
            elapsedUs = i * 100u;
            break;
        }
        IODelay(100);
    }
    if (verbose || !fwReady) {
        uint32_t smmuFsr = rd32(gGmu.smmu.va, 0x21000u + 0x58u); // CB1 FSR
        uint32_t aoStat  = gmuRd(gGmu.gmuCore.va, kGmuAoHostIntrStatus);
        uint32_t g2hStat = gmuRd(gGmu.gmuCore.va, kGmu2HostIntrInfo);
        IOLog("[x1e-gpu] GMU CM3 boot(%s): %s (%u us) INIT_RES=%#x AO=%#x G2H=%#x CB1_FSR=%#x\n",
              reloadFirmware ? "cold" : "warm",
              fwReady ? "READY" : "TIMEOUT", elapsedUs, initRes, aoStat, g2hStat, smmuFsr);
    }
    if (!fwReady) {
        gmuWr(gGmu.gmuCore.va, kGmuCm3SysReset, 1u);
        return false;
    }

    // Start HFI controller
    gmuWr(gGmu.gmuCore.va, kGmuHfiCtrlInit, 1u);
    uint32_t hfiStat = 0;
    bool hfiReady = false;
    for (unsigned i = 0; i < 500u; i++) {
        hfiStat = gmuRd(gGmu.gmuCore.va, kGmuHfiCtrlStatus);
        if (hfiStat & 1u) {
            hfiReady = true;
            elapsedUs = i * 100u;
            break;
        }
        IODelay(100);
    }
    if (verbose || !hfiReady) {
        IOLog("[x1e-gpu] GMU HFI ctrl: %s (%u us) STATUS=%#x\n",
              hfiReady ? "READY" : "TIMEOUT", elapsedUs, hfiStat);
    }
    return hfiReady;
}

// ---------------------------------------------------------------------------
// Step 2: RSCC/PDC setup + gen70500_gmu.bin load + CM3 boot + HFI init
// ---------------------------------------------------------------------------
static bool coldStartGmu()
{
    if (!gGmu.gpu.open(kGpuPhys, kGpuBytes) ||
        !gGmu.rscc.open(kRsccPhys, kRsccBytes) ||
        !gGmu.gmuCore.open(kGmuCorePhys, kGmuCoreBytes) ||
        !gGmu.cxMisc.open(kCxMiscPhys, kCxMiscBytes) ||
        !gGmu.pdc.open(kPdcPhys, kPdcBytes) ||
        !gGmu.gpucc.open(kGpuccPhys, kGpuccBytes)) {
        IOLog("[x1e-gpu] GMU MMIO open failed\n");
        return false;
    }
    gGmu.gpuccVa = gGmu.gpucc.va;

    // RSCC + PDC setup (A740/X1-85 family, pdc_in_aop=true)
    volatile uint32_t *rscc = gGmu.rscc.va;
    wr32(rscc, kRsccStatus0Drv0 * 4u, 1u << 24);
    wr32(rscc, kRsccPdcSlaveIdDrv0 * 4u, 1u);
    wr32(rscc, (kRsccHiddenTcsData0 + 0u) * 4u, 0u);
    wr32(rscc, (kRsccHiddenTcsAddr0 + 0u) * 4u, 0u);
    wr32(rscc, (kRsccHiddenTcsData0 + 2u) * 4u, 0u);
    wr32(rscc, (kRsccHiddenTcsAddr0 + 2u) * 4u, 0u);
    wr32(rscc, (kRsccHiddenTcsData0 + 4u) * 4u, 0x80000021u); // A740 family
    wr32(rscc, (kRsccHiddenTcsAddr0 + 4u) * 4u, 0u);
    wr32(rscc, kRsccOverrideStartAddr * 4u, 0u);
    wr32(rscc, kRsccPdcSeqStartAddr * 4u, 0x4520u);
    wr32(rscc, kRsccPdcMatchLo * 4u, 0x4510u);
    wr32(rscc, kRsccPdcMatchHi * 4u, 0x4514u);

    static const uint32_t kRsccUcode[5] = {
        0xEAAAE5A0u, 0xE1A1EBABu, 0xA2E0A581u, 0xECAC82E2u, 0x0020EDADu
    };
    for (uint32_t i = 0; i < 5u; i++)
        wr32(rscc, (kRsccSeqMem0A740 + i) * 4u, kRsccUcode[i]);

    wr32(gGmu.pdc.va, kPdcGpuSeqStartAddr * 4u, 0u);
    wr32(gGmu.pdc.va, kPdcGpuEnable * 4u, 0x80000001u);

    return bootGmuCm3AndHfi(/*reloadFirmware=*/true, /*verbose=*/true);
}

// ---------------------------------------------------------------------------
// Step 3: Build cmd-db vote tables, send HFI startup, OOB GPU_SET -> GX ON!
// ---------------------------------------------------------------------------
struct CmdDbEntry {
    uint32_t addr = 0;
    const uint8_t *aux = nullptr;
    uint16_t auxLen = 0;
};

static bool findCmdDbEntry(const uint8_t *db, const char *name, CmdDbEntry &out)
{
    char key[8] = {0};
    for (unsigned i = 0; i < 8 && name[i]; i++) key[i] = name[i];
    for (unsigned i = 0; i < 8; i++) {
        const uint8_t *r = db + 8 + 16 * i;
        uint16_t slv = u16le(r);
        if (!slv) break;
        size_t head = 144u + u16le(r + 2);
        size_t auxBase = 144u + u16le(r + 4);
        uint16_t cnt = u16le(r + 6);
        for (uint16_t j = 0; j < cnt; j++) {
            const uint8_t *e = db + head + (size_t)j * 24u;
            bool match = true;
            for (unsigned k = 0; k < 8; k++) {
                if (e[k] != static_cast<uint8_t>(key[k])) { match = false; break; }
            }
            if (match) {
                out.addr = u32le(e + 16);
                out.auxLen = u16le(e + 20);
                out.aux = db + auxBase + u16le(e + 22);
                return true;
            }
        }
    }
    return false;
}

static uint32_t arcIndex(const uint8_t *aux, uint16_t auxLen, uint32_t level, bool clamp)
{
    uint32_t cnt = auxLen / 2u;
    uint32_t lastValid = 0;
    for (uint32_t i = 0; i < cnt; i++) {
        uint16_t v = u16le(aux + i * 2u);
        if (i > 0 && v == 0) break;
        lastValid = i;
        if (v >= level) return i;
    }
    return clamp ? lastValid : 0;
}

static uint32_t makeArcVote(const CmdDbEntry &pri, const CmdDbEntry &sec, uint32_t level, bool clamp = false)
{
    uint32_t pi = arcIndex(pri.aux, pri.auxLen, level, clamp);
    uint16_t pval = u16le(pri.aux + pi * 2u);
    uint32_t si = arcIndex(sec.aux, sec.auxLen, pval, true);
    return (static_cast<uint32_t>(pval) << 16) | (si << 8) | pi;
}

static uint32_t maxValidAuxLevel(const CmdDbEntry &e)
{
    const uint32_t cnt = e.auxLen / 2u;
    uint32_t maxLvl = 0u;
    for (uint32_t i = 0u; i < cnt; i++) {
        const uint16_t v = u16le(e.aux + i * 2u);
        if (i > 0u && v == 0u) break;
        if (v > maxLvl) maxLvl = v;
    }
    return maxLvl;
}

static void probeGpuSpeedBinLocked()
{
    X1EGpuFuseInfo fi{};
    fi.fuseMaxOpp  = kMaxSafeOpp;
    fi.cmdDbMaxOpp = kMaxSafeOpp;
    fi.effMaxOpp   = kMaxSafeOpp;

    IOMemoryDescriptor *qfpMd = IOMemoryDescriptor::withPhysicalAddress(kQfpPhys, kQfpBytes, kIODirectionIn);
    if (qfpMd) {
        IOMemoryMap *qfpMap = qfpMd->createMappingInTask(kernel_task, 0, kIOMapAnywhere | kIOMapInhibitCache);
        qfpMd->release();
        if (qfpMap) {
            const uintptr_t base = static_cast<uintptr_t>(qfpMap->getVirtualAddress());
            if (base) {
                const uint32_t w = *reinterpret_cast<const volatile uint32_t *>(base + kQfpSpeedOff);
                __asm__ volatile("dsb sy" ::: "memory");
                fi.rawWord = w;
                fi.fuseReadOk = x1e_gpu::decodeX1eGpuSpeedBin(w, &fi.speedBin, &fi.fuseMaxOpp);
            }
            qfpMap->release();
        }
    }
    gGmu.fuseInfo = fi;
}

static uint32_t computeMaxAllowedOpp()
{
    const uint32_t cmdMax = __atomic_load_n(&gGmu.cmdDbMaxOpp, __ATOMIC_ACQUIRE);
    const uint32_t fuseSafe = __atomic_load_n(&gGmu.fuseSafeMaxOpp, __ATOMIC_ACQUIRE);
    const int32_t oc = __atomic_load_n(&gX1EGpuOcMaxOpp, __ATOMIC_ACQUIRE);
    uint32_t eff = fuseSafe;
    if (oc >= static_cast<int32_t>(kMaxSafeOpp) &&
        static_cast<uint32_t>(oc) <= cmdMax &&
        static_cast<uint32_t>(oc) > eff) {
        eff = static_cast<uint32_t>(oc);
    }
    if (eff < kMinSafeOpp) eff = kMinSafeOpp;
    if (eff > kMaxTableOpp) eff = kMaxTableOpp;
    if (eff >= kNumGpuOpps) eff = kNumGpuOpps - 1u;
    return eff;
}

static uint32_t bcmTcsCmd(bool commit, bool valid, uint32_t voteX, uint32_t voteY)
{
    return (commit ? (1u << 30) : 0u) |
           (valid  ? (1u << 29) : 0u) |
           ((voteX & 0x3FFFu) << 14) |
           (voteY & 0x3FFFu);
}

static bool buildAndCacheHfiTables()
{
    if (gGmu.tablesCached)
        return true;

    probeGpuSpeedBinLocked();

    IOMemoryDescriptor *md = IOMemoryDescriptor::withPhysicalAddress(kCmdDbPhys, kCmdDbBytes, kIODirectionIn);
    if (!md) return false;
    IOMemoryMap *map = md->createMappingInTask(kernel_task, 0, kIOMapAnywhere | kIOMapReadOnly);
    md->release();
    if (!map) return false;
    const uint8_t *db = reinterpret_cast<const uint8_t *>(map->getVirtualAddress());

    CmdDbEntry gfx, gmxc, cx, mx, sh0, mc0, acv, cn0;
    bool ok = findCmdDbEntry(db, "gfx.lvl", gfx) &&
              findCmdDbEntry(db, "gmxc.lvl", gmxc) &&
              findCmdDbEntry(db, "cx.lvl", cx) &&
              findCmdDbEntry(db, "mx.lvl", mx) &&
              findCmdDbEntry(db, "SH0", sh0) &&
              findCmdDbEntry(db, "MC0", mc0) &&
              findCmdDbEntry(db, "ACV", acv) &&
              findCmdDbEntry(db, "CN0", cn0);
    if (!ok) {
        IOLog("[x1e-gpu] cmd-db lookup missing required entry\n");
        map->release();
        return false;
    }

    static const struct { uint32_t khz; uint32_t level; } kGmuOpps[] = {
        {      0u,   0u },
        { 220000u,  64u },
        { 550000u, 128u },
    };

    const uint32_t maxGfxLevel = maxValidAuxLevel(gfx);
    uint32_t cmdDbMaxOpp = kMinSafeOpp;
    for (uint32_t i = kMinSafeOpp; i < kNumGpuOpps; i++) {
        if (kGpuOpps[i].level <= maxGfxLevel)
            cmdDbMaxOpp = i;
    }
    if (cmdDbMaxOpp < kMaxSafeOpp)
        cmdDbMaxOpp = kMaxSafeOpp;

    // 1. HFI_H2F_MSG_PERF_TABLE (id=4)
    HfiPerfTableMsg &perfMsg = gGmu.cachedPerfMsg;
    memset(&perfMsg, 0, sizeof(perfMsg));
    perfMsg.num_gpu_levels = kNumGpuOpps;
    perfMsg.num_gmu_levels = sizeof(kGmuOpps) / sizeof(kGmuOpps[0]);
    for (uint32_t i = 0; i < perfMsg.num_gpu_levels; i++) {
        // Guard against 0-volt entries if cmd-db gfx.lvl lacks higher turbo levels.
        const bool clampLevel = (kGpuOpps[i].level > maxGfxLevel);
        perfMsg.gx[i].vote = makeArcVote(gfx, gmxc, kGpuOpps[i].level, clampLevel);
        perfMsg.gx[i].acd  = 0xFFFFFFFFu;
        perfMsg.gx[i].freq = kGpuOpps[i].khz;
    }
    for (uint32_t i = 0; i < perfMsg.num_gmu_levels; i++) {
        perfMsg.cx[i].vote = makeArcVote(cx, mx, kGmuOpps[i].level);
        perfMsg.cx[i].freq = kGmuOpps[i].khz;
    }

    uint32_t fuseSafe = (gGmu.fuseInfo.fuseMaxOpp < cmdDbMaxOpp) ? gGmu.fuseInfo.fuseMaxOpp : cmdDbMaxOpp;
    if (fuseSafe < kMinSafeOpp) fuseSafe = kMinSafeOpp;
    __atomic_store_n(&gGmu.cmdDbMaxOpp, cmdDbMaxOpp, __ATOMIC_RELEASE);
    __atomic_store_n(&gGmu.fuseSafeMaxOpp, fuseSafe, __ATOMIC_RELEASE);

    uint32_t ocArg = 0u;
    if (PE_parse_boot_argn("x1e-gpu-oc-max", &ocArg, sizeof(ocArg))) {
        if (ocArg >= 12u && ocArg <= cmdDbMaxOpp) {
            __atomic_store_n(&gX1EGpuOcMaxOpp, static_cast<int32_t>(ocArg), __ATOMIC_RELEASE);
        } else {
            __atomic_store_n(&gX1EGpuOcMaxOpp, 0, __ATOMIC_RELEASE);
        }
    }

    gGmu.fuseInfo.cmdDbMaxOpp = cmdDbMaxOpp;
    gGmu.fuseInfo.maxGfxLevel = maxGfxLevel;
    gGmu.fuseInfo.oppVotes[0] = perfMsg.gx[11].vote;
    gGmu.fuseInfo.oppVotes[1] = perfMsg.gx[12].vote;
    gGmu.fuseInfo.oppVotes[2] = perfMsg.gx[13].vote;
    gGmu.fuseInfo.ocMaxOpp    = static_cast<uint32_t>(__atomic_load_n(&gX1EGpuOcMaxOpp, __ATOMIC_ACQUIRE));
    gGmu.fuseInfo.effMaxOpp   = computeMaxAllowedOpp();

    IOLog("[x1e-gpu] QFPROM speed-bin: raw(0x221c8118)=%#x ok=%u bin=%u fuseMax=%u(%uMHz) cmdDbMax=%u(maxGfxLvl=%u) ocMax=%u effMax=%u votes=[11:%#x 12:%#x 13:%#x]\n",
          gGmu.fuseInfo.rawWord, gGmu.fuseInfo.fuseReadOk ? 1u : 0u, gGmu.fuseInfo.speedBin,
          gGmu.fuseInfo.fuseMaxOpp, kGpuOpps[gGmu.fuseInfo.fuseMaxOpp].khz / 1000u,
          cmdDbMaxOpp, maxGfxLevel, gGmu.fuseInfo.ocMaxOpp, gGmu.fuseInfo.effMaxOpp,
          gGmu.fuseInfo.oppVotes[0], gGmu.fuseInfo.oppVotes[1], gGmu.fuseInfo.oppVotes[2]);

    // 2. HFI_H2F_MSG_BW_TABLE (id=3)
    HfiBwTableMsg &bwMsg = gGmu.cachedBwMsg;
    memset(&bwMsg, 0, sizeof(bwMsg));

    bwMsg.bw_level_num = kNumBwLevels;
    bwMsg.ddr_cmds_num = 3u;
    bwMsg.ddr_cmds_addrs[0] = sh0.addr;
    bwMsg.ddr_cmds_addrs[1] = mc0.addr;
    bwMsg.ddr_cmds_addrs[2] = acv.addr;

    uint32_t sh0Unit = u32le(sh0.aux + 0); uint16_t sh0W = u16le(sh0.aux + 4); uint8_t sh0Vcd = sh0.aux[6];
    uint32_t mc0Unit = u32le(mc0.aux + 0); uint16_t mc0W = u16le(mc0.aux + 4); uint8_t mc0Vcd = mc0.aux[6];
    uint8_t  acvVcd  = acv.aux[6];
    bool c0 = (sh0Vcd != mc0Vcd);
    bool c1 = (mc0Vcd != acvVcd);
    bool c2 = true;

    uint32_t bwFix = 1u;
    PE_parse_boot_argn("x1e-gpu-bw-fix", &bwFix, sizeof(bwFix));

    for (uint32_t i = 0; i < bwMsg.bw_level_num; i++) {
        uint32_t bw = kBwLevels[i];
        if (bw == 0) {
            bwMsg.ddr_cmds_data[i][0] = bcmTcsCmd(c0, false, 0, 0);
            bwMsg.ddr_cmds_data[i][1] = bcmTcsCmd(c1, false, 0, 0);
            bwMsg.ddr_cmds_data[i][2] = bcmTcsCmd(c2, false, 0, 0);
        } else if (bwFix != 0u) {
            // Standard Qualcomm RPMh BCM peak aggregation (a6xx_gmu_rpmh_bw_votes_init):
            //   vote = (bw_kBps * aux_width / node_buswidth) * 1000 / aux_unit
            // SH0 node buswidth=16 B (qns_llcc), MC0 node buswidth=4 B (ebi); vote both X (avg) and Y (peak).
            uint64_t sh0Peak = ((static_cast<uint64_t>(bw) * (sh0W ? sh0W : 1u)) / 16ULL) * 1000ULL;
            uint32_t sh0Vote = static_cast<uint32_t>(sh0Peak / (sh0Unit ? sh0Unit : 1u));
            if (sh0Vote < 1u) sh0Vote = 1u;
            if (sh0Vote > 0x3FFFu) sh0Vote = 0x3FFFu;

            uint64_t mc0Peak = ((static_cast<uint64_t>(bw) * (mc0W ? mc0W : 1u)) / 4ULL) * 1000ULL;
            uint32_t mc0Vote = static_cast<uint32_t>(mc0Peak / (mc0Unit ? mc0Unit : 1u));
            if (mc0Vote < 1u) mc0Vote = 1u;
            if (mc0Vote > 0x3FFFu) mc0Vote = 0x3FFFu;

            uint32_t acvVote = (bw >= 16500000u) ? (1u << 3) : 0u;
            bwMsg.ddr_cmds_data[i][0] = bcmTcsCmd(c0, true, sh0Vote, sh0Vote);
            bwMsg.ddr_cmds_data[i][1] = bcmTcsCmd(c1, true, mc0Vote, mc0Vote);
            bwMsg.ddr_cmds_data[i][2] = bcmTcsCmd(c2, true, 0u, acvVote);
            if (i == 1u || i == bwMsg.bw_level_num - 1u) {
                IOLog("[x1e-gpu] BW_TABLE[%u] bw=%u kBps -> SH0(u=%u w=%u vcd=%u)=%u MC0(u=%u w=%u vcd=%u)=%u ACV=%#x\n",
                      i, bw, sh0Unit, sh0W, sh0Vcd, sh0Vote, mc0Unit, mc0W, mc0Vcd, mc0Vote, acvVote);
            }
        } else {
            uint64_t sh0Peak = (static_cast<uint64_t>(bw) * 1000ULL) / (16ULL * (sh0W ? sh0W : 1u));
            uint32_t sh0Vote = static_cast<uint32_t>((sh0Peak + sh0Unit - 1ULL) / (sh0Unit ? sh0Unit : 1u));
            if (sh0Vote > 0x3FFFu) sh0Vote = 0x3FFFu;

            uint64_t mc0Peak = (static_cast<uint64_t>(bw) * 1000ULL) / (4ULL * (mc0W ? mc0W : 1u));
            uint32_t mc0Vote = static_cast<uint32_t>((mc0Peak + mc0Unit - 1ULL) / (mc0Unit ? mc0Unit : 1u));
            if (mc0Vote > 0x3FFFu) mc0Vote = 0x3FFFu;

            uint32_t acvVote = (bw >= 16500000u) ? (1u << 3) : 0u;
            bwMsg.ddr_cmds_data[i][0] = bcmTcsCmd(c0, true, 0, sh0Vote);
            bwMsg.ddr_cmds_data[i][1] = bcmTcsCmd(c1, true, 0, mc0Vote);
            bwMsg.ddr_cmds_data[i][2] = bcmTcsCmd(c2, true, 0, acvVote);
        }
    }
    bwMsg.ddr_wait_bitmask = (c0 ? 1u : 0u) | (c1 ? 2u : 0u) | (c2 ? 4u : 0u);
    bwMsg.cnoc_cmds_num = 1u;
    bwMsg.cnoc_cmds_addrs[0] = cn0.addr;
    bwMsg.cnoc_cmds_data[0][0] = bcmTcsCmd(true, false, 0, 0);
    bwMsg.cnoc_cmds_data[1][0] = bcmTcsCmd(true, true, 0, 1u);
    bwMsg.cnoc_wait_bitmask = 1u;

    map->release();
    gGmu.tablesCached = true;
    return true;
}

static bool sendStartupHfiAndOobGx(volatile uint32_t *gpuccVa, uint32_t gpuOpp, bool verbose)
{
    if (!gpuccVa || !buildAndCacheHfiTables())
        return false;

    if (!gGmu.hfiLock) gGmu.hfiLock = IOLockAlloc();

    if (!hfiSendAndWaitAck(4u, &gGmu.cachedPerfMsg, sizeof(gGmu.cachedPerfMsg), "PERF_TABLE", verbose)) return false;
    if (!hfiSendAndWaitAck(3u, &gGmu.cachedBwMsg, sizeof(gGmu.cachedBwMsg), "BW_TABLE", verbose)) return false;

    struct __attribute__((packed)) { uint32_t header, handle; } coreStart = { 0, 0 };
    if (!hfiSendAndWaitAck(14u, &coreStart, sizeof(coreStart), "CORE_FW_START", verbose)) return false;

    struct __attribute__((packed)) { uint32_t header; } hfiStart = { 0 };
    if (!hfiSendAndWaitAck(10u, &hfiStart, sizeof(hfiStart), "START", verbose)) return false;

    const uint32_t maxAllowed = computeMaxAllowedOpp();
    if (gpuOpp < kMinSafeOpp) gpuOpp = kMinSafeOpp;
    if (gpuOpp > maxAllowed) gpuOpp = maxAllowed;
    uint32_t bwIdx = bwIndexForOpp(gpuOpp);
    if (verbose) {
        IOLog("[x1e-gpu] Voting GX OPP idx=%u (%u MHz, lvl=%u) BW idx=%u (%u KB/s)\n",
              gpuOpp, kGpuOpps[gpuOpp].khz / 1000u, kGpuOpps[gpuOpp].level, bwIdx, kBwLevels[bwIdx]);
    }
    struct __attribute__((packed)) { uint32_t header, ack_type, freq, bw; } voteMsg = { 0, 1u, gpuOpp, bwIdx };
    if (!hfiSendAndWaitAck(30u, &voteMsg, sizeof(voteMsg), "GX_BW_PERF_VOTE", verbose)) return false;
    __atomic_store_n(&gGmu.curOpp, gpuOpp, __ATOMIC_RELEASE);
    __atomic_store_n(&gGmu.curBwIdx, bwIdx, __ATOMIC_RELEASE);
    gGmu.hfiReady = true;

    // Trigger OOB GPU_SET (set bit 30, ack bit 31) to power on GX!
    uint32_t gxBefore = rd32(gpuccVa, kCcGxGdscr);
    gmuWr(gGmu.gmuCore.va, kGmu2HostIntrClr, 1u << 31);
    gmuWr(gGmu.gmuCore.va, kHost2GmuIntrSet, 1u << 30);
    bool oobAck = false;
    unsigned elapsedUs = 0;
    for (unsigned i = 0; i < 500u; i++) {
        uint32_t g2h = gmuRd(gGmu.gmuCore.va, kGmu2HostIntrInfo);
        if (g2h & (1u << 31)) {
            gmuWr(gGmu.gmuCore.va, kGmu2HostIntrClr, 1u << 31);
            oobAck = true;
            elapsedUs = i * 100u;
            break;
        }
        IODelay(100);
    }

    uint32_t gxAfter = rd32(gpuccVa, kCcGxGdscr);
    bool gxOn = (gxAfter != 0xFFFFFFFFu) && ((gxAfter & 0x80000000u) != 0u);
    gGmu.oobGpuSetHeld = (oobAck && gxOn);
    if (verbose || !oobAck || !gxOn) {
        IOLog("[x1e-gpu] OOB GPU_SET: %s (%u us) GX_GDSCR=%#x -> %#x (on=%u)\n",
              oobAck ? "ACK" : "TIMEOUT", elapsedUs, gxBefore, gxAfter, gxOn ? 1u : 0u);
    }
    return oobAck && gxOn;
}

static void enableGmuBusyCounter()
{
    gmuWr(gGmu.gmuCore.va, kGmuAoGpuCxBusyMask, 0xFF000000u);
    uint32_t sel = gmuRd(gGmu.gmuCore.va, kGmuPowerCounterSelect0);
    gmuWr(gGmu.gmuCore.va, kGmuPowerCounterSelect0, (sel & ~0xFFu) | (1u << 5));
    gmuWr(gGmu.gmuCore.va, kGmuPowerCounterEnable, 1u);
}

static bool sendHfiStartupAndPowerGx(volatile uint32_t *gpuccVa)
{
    if (!gGmu.gpuccVa)
        gGmu.gpuccVa = gGmu.gpucc.va ? gGmu.gpucc.va : gpuccVa;
    if (!buildAndCacheHfiTables())
        return false;
    const uint32_t maxAllowed = computeMaxAllowedOpp();
    uint32_t gpuOpp = (maxAllowed < kMaxSafeOpp) ? maxAllowed : kMaxSafeOpp;
    PE_parse_boot_argn("x1e-gpu-opp", &gpuOpp, sizeof(gpuOpp));
    if (gpuOpp < kMinSafeOpp) {
        IOLog("[x1e-gpu] x1e-gpu-opp=%u clamped to min %u (%u MHz)\n",
              gpuOpp, kMinSafeOpp, kGpuOpps[kMinSafeOpp].khz / 1000u);
        gpuOpp = kMinSafeOpp;
    }
    if (gpuOpp > maxAllowed) {
        IOLog("[x1e-gpu] x1e-gpu-opp=%u clamped to allowed max %u (%u MHz)\n",
              gpuOpp, maxAllowed, kGpuOpps[maxAllowed].khz / 1000u);
        gpuOpp = maxAllowed;
    }
    if (!sendStartupHfiAndOobGx(gGmu.gpuccVa, gpuOpp, true))
        return false;

    uint32_t rbbm = rd32(gGmu.gpu.va, kRegRbbmStatus * 4u);
    IOLog("[x1e-gpu] *** GPU GX POWERED ON! RBBM_STATUS(0x3d00840)=%#x ***\n", rbbm);
    x1eAdrenoCpBringup(gGmu.smmu.va, gGmu.gpu.va, gGmu.gmuCore.va);
    return true;
}

// ---------------------------------------------------------------------------
// Step 4 (G2): GMU XO busy counter + DCVS frequency/bandwidth governor
// Inspired by BSD-2-Clause-Patent UniXNU GpuPowerProbe.cpp & Linux msm_gpu_devfreq.c
// ---------------------------------------------------------------------------
static uint64_t readGmuBusyTicks()
{
    uint32_t hi1 = gmuRd(gGmu.gmuCore.va, kGmuPowerCounterXoclk0H);
    uint32_t lo  = gmuRd(gGmu.gmuCore.va, kGmuPowerCounterXoclk0L);
    uint32_t hi2 = gmuRd(gGmu.gmuCore.va, kGmuPowerCounterXoclk0H);
    if (hi2 != hi1)
        lo = gmuRd(gGmu.gmuCore.va, kGmuPowerCounterXoclk0L);
    return (static_cast<uint64_t>(hi2) << 32) | lo;
}

static bool voteGpuOpp(uint32_t oppIdx, uint32_t minBwIdx = 0u)
{
    if (!gGmu.hfiReady) return false;
    const uint32_t maxAllowed = computeMaxAllowedOpp();
    if (oppIdx < kMinSafeOpp) oppIdx = kMinSafeOpp;
    if (oppIdx > maxAllowed) oppIdx = maxAllowed;
    uint32_t bwIdx = bwIndexForOpp(oppIdx);
    if (bwIdx < minBwIdx)
        bwIdx = minBwIdx;
    if (bwIdx >= kNumBwLevels)
        bwIdx = kNumBwLevels - 1u;
    struct __attribute__((packed)) { uint32_t header, ack_type, freq, bw; } voteMsg = { 0, 1u, oppIdx, bwIdx };
    if (!hfiSendAndWaitAck(30u, &voteMsg, sizeof(voteMsg), "DCVS_VOTE", false))
        return false;
    __atomic_store_n(&gGmu.curOpp, oppIdx, __ATOMIC_RELEASE);
    __atomic_store_n(&gGmu.curBwIdx, bwIdx, __ATOMIC_RELEASE);
    return true;
}

static void sleepDcvsSliceMs(uint32_t ms)
{
    uint64_t deadline = 0;
    clock_interval_to_deadline(ms, NSEC_PER_MSEC, &deadline);
    assert_wait_deadline(reinterpret_cast<event_t>(const_cast<uint32_t *>(&gGmu.dcvsWaitToken)),
                         THREAD_UNINT, deadline);
    thread_block(THREAD_CONTINUE_NULL);
}

static void wakeupDcvsThread()
{
    thread_wakeup(reinterpret_cast<event_t>(const_cast<uint32_t *>(&gGmu.dcvsWaitToken)));
}

static void gpuDcvsThread(void *, wait_result_t)
{
    const uint32_t initAllowedMax = computeMaxAllowedOpp();
    uint32_t minOpp = (__atomic_load_n(&gX1EGpuSlumberMode, __ATOMIC_ACQUIRE) > 0) ? 1u : 2u; // G-2a: default 390 MHz (2) when Slumber disabled
    uint32_t maxOpp = initAllowedMax;
    uint32_t wakeOpp = 6u; // 800 MHz wake boost target
    uint32_t targetPct = 50u; // Balanced target: ramp quickly under load, let idle/light desktop downclock
    uint32_t swapFloorOpp = 6u; // 800 MHz floor during passive desktop swaps; HID input boosts to maxOpp
    PE_parse_boot_argn("x1e-gpu-dcvs-min", &minOpp, sizeof(minOpp));
    PE_parse_boot_argn("x1e-gpu-dcvs-max", &maxOpp, sizeof(maxOpp));
    PE_parse_boot_argn("x1e-gpu-dcvs-target", &targetPct, sizeof(targetPct));
    PE_parse_boot_argn("x1e-gpu-dcvs-swap-opp", &swapFloorOpp, sizeof(swapFloorOpp));
    if (minOpp < kMinSafeOpp) minOpp = kMinSafeOpp;
    if (minOpp > initAllowedMax) minOpp = initAllowedMax;
    if (maxOpp < minOpp) maxOpp = minOpp;
    if (maxOpp > initAllowedMax) maxOpp = initAllowedMax;
    if (wakeOpp < minOpp) wakeOpp = minOpp;
    if (wakeOpp > maxOpp) wakeOpp = maxOpp;
    if (targetPct < 10u) targetPct = 10u;
    if (targetPct > 90u) targetPct = 90u;
    if (swapFloorOpp > initAllowedMax) swapFloorOpp = initAllowedMax;

    __atomic_store_n(&gX1EGpuDcvsTarget, static_cast<int32_t>(targetPct), __ATOMIC_RELEASE);
    __atomic_store_n(&gX1EGpuDcvsSwapOpp, static_cast<int32_t>(swapFloorOpp), __ATOMIC_RELEASE);

    gGmu.minOpp = minOpp;
    gGmu.maxOpp = maxOpp;

    // Enable GMU XO power counter 0 counting GPU busy cycles at 19.2 MHz
    enableGmuBusyCounter();

    uint32_t cur = __atomic_load_n(&gGmu.curOpp, __ATOMIC_ACQUIRE);
    if (cur < minOpp) cur = minOpp;
    if (cur > maxOpp) cur = maxOpp;
    __atomic_store_n(&gGmu.dcvsEnabled, true, __ATOMIC_RELEASE);

    IOLog("[x1e-gpu] *** GPU DCVS ACTIVE (10ms): min=%u(%u MHz) max=%u(%u MHz) cur=%u(%u MHz) target=%u%% swapFloor=%u(%u MHz) slumber=%d(%d ms) ***\n",
          minOpp, kGpuOpps[minOpp].khz / 1000u,
          maxOpp, kGpuOpps[maxOpp].khz / 1000u,
          cur, kGpuOpps[cur].khz / 1000u,
          targetPct,
          swapFloorOpp, swapFloorOpp ? (kGpuOpps[swapFloorOpp].khz / 1000u) : 0u,
          __atomic_load_n(&gX1EGpuSlumberMode, __ATOMIC_ACQUIRE),
          __atomic_load_n(&gX1EGpuSlumberMs, __ATOMIC_ACQUIRE));

    uint32_t oppMHz[kNumGpuOpps];
    for (uint32_t i = 0; i < kNumGpuOpps; i++)
        oppMHz[i] = kGpuOpps[i].khz / 1000u;

    uint64_t lastBusy = readGmuBusyTicks();
    uint64_t lastAct = __atomic_load_n(&gGmu.activityCount, __ATOMIC_RELAXED);
    uint64_t lastSwap = __atomic_load_n(&gGmu.swapCount, __ATOMIC_RELAXED);
    uint64_t lastCompute = __atomic_load_n(&gGmu.computeCount, __ATOMIC_RELAXED);
    uint64_t lastT = mach_absolute_time();
    uint64_t startNs = 0;
    absolutetime_to_nanoseconds(lastT, &startNs);
    uint64_t lastComputeNs = startNs;
    uint64_t lastSubmitNs = startNs;
    uint64_t lastSwapNs = startNs;
    uint32_t swapAnimStreak = 0u;
    bool hasLastCompute = false;
    uint64_t winBusyNs = 0;
    uint64_t winTotalNs = 0;
    uint32_t consecutiveFails = 0;
    uint32_t slumberFails = 0;

    x1e_dcvs::X1EDcvsState dcvsState = {};
    dcvsState.curOpp = cur;
    dcvsState.idleSinceNs = startNs;

    for (;;) {
        sleepDcvsSliceMs(10u); // P-2: 10 ms period aligned with 90 Hz (11.11 ms) frame budget

        const bool isSleeping = __atomic_load_n(&gGmu.systemSleeping, __ATOMIC_ACQUIRE);
        const bool isSlumbering = x1eGpuIsSlumbering();
        if (isSleeping) {
            if (isSlumbering)
                continue;
            // Ensure slumber during system sleep transitions if not already collapsed
            if (x1eGpuTryEnterSlumber(true)) {
                cur = 0u;
                __atomic_store_n(&gGmu.busyPct, 0u, __ATOMIC_RELAXED);
            }
            continue;
        }

        const uint64_t act = __atomic_load_n(&gGmu.activityCount, __ATOMIC_RELAXED);
        const uint64_t swap = __atomic_load_n(&gGmu.swapCount, __ATOMIC_RELAXED);
        const uint64_t compute = __atomic_load_n(&gGmu.computeCount, __ATOMIC_RELAXED);
        const uint64_t now = mach_absolute_time();
        uint64_t dtNs = 0, nowNs = 0;
        absolutetime_to_nanoseconds(now - lastT, &dtNs);
        absolutetime_to_nanoseconds(now, &nowNs);
        const uint64_t actDelta = (act >= lastAct) ? (act - lastAct) : 0ULL;
        const uint64_t swapDelta = (swap >= lastSwap) ? (swap - lastSwap) : 0ULL;
        const uint64_t computeDelta = (compute >= lastCompute) ? (compute - lastCompute) : 0ULL;
        if (actDelta > 0ULL)
            lastSubmitNs = nowNs;
        if (computeDelta > 0ULL)
            lastSubmitNs = nowNs;
        lastAct = act;
        lastSwap = swap;
        lastCompute = compute;
        lastT = now;
        if (!dtNs) continue;

        int32_t rtLock = __atomic_load_n(&gX1EGpuOppLock, __ATOMIC_RELAXED);
        int32_t rtTarget = __atomic_load_n(&gX1EGpuDcvsTarget, __ATOMIC_RELAXED);
        int32_t rtSwapOpp = __atomic_load_n(&gX1EGpuDcvsSwapOpp, __ATOMIC_RELAXED);
        int32_t rtAnimOpp = __atomic_load_n(&gX1EGpuAnimOpp, __ATOMIC_RELAXED);
        int32_t cBoost = __atomic_load_n(&gX1EGpuComputeBoost, __ATOMIC_RELAXED);
        const uint32_t dynMaxOpp = computeMaxAllowedOpp();
        gGmu.maxOpp = dynMaxOpp;
        int32_t tmCap = __atomic_load_n(&x1e_gpu_thermal_max_opp, __ATOMIC_RELAXED);
        if (tmCap < static_cast<int32_t>(minOpp)) tmCap = static_cast<int32_t>(minOpp);
        if (tmCap > static_cast<int32_t>(dynMaxOpp)) tmCap = static_cast<int32_t>(dynMaxOpp);
        const uint32_t effMaxOpp = static_cast<uint32_t>(tmCap);
        if (rtLock < 0) rtLock = 0;
        if (rtLock > static_cast<int32_t>(effMaxOpp)) rtLock = static_cast<int32_t>(effMaxOpp);
        if (rtTarget < 10) rtTarget = 10;
        if (rtTarget > 90) rtTarget = 90;
        if (rtSwapOpp < 0) rtSwapOpp = 0;
        if (rtSwapOpp > static_cast<int32_t>(effMaxOpp)) rtSwapOpp = static_cast<int32_t>(effMaxOpp);
        if (rtAnimOpp < 0) rtAnimOpp = 0;
        if (rtAnimOpp > static_cast<int32_t>(effMaxOpp)) rtAnimOpp = static_cast<int32_t>(effMaxOpp);
        if (cBoost < 0) cBoost = 0;
        if (cBoost > static_cast<int32_t>(effMaxOpp)) cBoost = static_cast<int32_t>(effMaxOpp);

        // S1 + M3 + 5.36: 550ms HID/cursor pre-lift + sustained UI animation streak + CPU/DPU DDR bandwidth floor.
        X1EPlatformShared *shared = x1ePlatformShared();
        const int32_t ddrFloor = __atomic_load_n(&gX1EDdrBwFloor, __ATOMIC_RELAXED);
        uint32_t minBwIdx = 0u;
        bool inputActive = false;
        if (shared && __atomic_load_n(&shared->inputBoostDisabled, __ATOMIC_RELAXED) == 0u) {
            const uint64_t lastIn = __atomic_load_n(&shared->lastUserInputAbs, __ATOMIC_ACQUIRE);
            if (lastIn != 0ULL) {
                if (now <= lastIn) {
                    inputActive = true;
                } else {
                    uint64_t inputAgeNs = 0ULL;
                    absolutetime_to_nanoseconds(now - lastIn, &inputAgeNs);
                    inputActive = (inputAgeNs <= 550000000ULL);
                }
            }
        }
        if (swapDelta > 0ULL) {
            if (nowNs >= lastSwapNs && (nowNs - lastSwapNs) <= 40000000ULL) {
                if (swapAnimStreak < 20u)
                    swapAnimStreak++;
            } else {
                swapAnimStreak = 1u;
            }
            lastSwapNs = nowNs;
        } else if (nowNs >= lastSwapNs && (nowNs - lastSwapNs) > 80000000ULL) {
            swapAnimStreak = 0u;
        }
        const bool animActive = (rtAnimOpp > 0 && swapAnimStreak >= 3u &&
                                 (!shared || __atomic_load_n(&shared->inputBoostDisabled, __ATOMIC_RELAXED) == 0u));
        if ((inputActive || animActive) && ddrFloor != 0)
            minBwIdx = 8u;
        if (ddrFloor != 0 &&
            ((shared && (__atomic_load_n(&shared->cpuMaxClusterUtil, __ATOMIC_RELAXED) >= 45u ||
                         __atomic_load_n(&shared->vpuActiveCount, __ATOMIC_RELAXED) > 0u ||
                         __atomic_load_n(&shared->cdspActiveCount, __ATOMIC_RELAXED) > 0u)) ||
             cur >= 9u)) {
            if (minBwIdx < 8u)
                minBwIdx = 8u;
        }

        const bool ringBusy = x1eGpuRingBusy();
        const uint64_t lastIdleBaseNs = (lastSubmitNs > dcvsState.idleSinceNs) ? lastSubmitNs : dcvsState.idleSinceNs;
        const uint64_t idleDurationMs = (nowNs >= lastIdleBaseNs) ? ((nowNs - lastIdleBaseNs) / 1000000ULL) : 0ULL;
        const int32_t slumberMode = __atomic_load_n(&gX1EGpuSlumberMode, __ATOMIC_ACQUIRE);
        const int32_t slumberMs = __atomic_load_n(&gX1EGpuSlumberMs, __ATOMIC_RELAXED);

        x1e_slumber::X1EGpuSlumberConfig sCfg = {
            (slumberMode > 0) ? 1u : 0u,
            (slumberMs > 0) ? static_cast<uint32_t>(slumberMs) : x1e_slumber::kDefaultIdleThresholdMs
        };
        x1e_slumber::X1EGpuSlumberInput sIn = {
            slumberMode > 0,
            isSlumbering,
            false,
            (shared && __atomic_load_n(&shared->displayOff, __ATOMIC_ACQUIRE) != 0u),
            ringBusy,
            actDelta > 0ULL,
            inputActive,
            swapDelta > 0ULL,
            (cBoost > 0 && computeDelta > 0ULL),
            (rtLock > 0) ? rtLock : -1,
            minBwIdx,
            idleDurationMs,
            slumberFails
        };
        const x1e_slumber::X1EGpuSlumberAction sAct = x1e_slumber::evaluateSlumberAction(sCfg, sIn);

        if (isSlumbering) {
            if (sAct == x1e_slumber::X1EGpuSlumberAction::kWake) {
                if (x1eGpuWakeFromSlumber()) {
                    slumberFails = 0;
                    lastBusy = readGmuBusyTicks();
                    cur = __atomic_load_n(&gGmu.curOpp, __ATOMIC_ACQUIRE);
                    if (cur < minOpp) cur = minOpp;
                    dcvsState.curOpp = cur;
                    dcvsState.idleSinceNs = nowNs;
                    winBusyNs = 0;
                    winTotalNs = 0;
                    x1eAdrenoServiceRefreshTelemetry();
                } else {
                    slumberFails++;
                }
            } else if (winTotalNs >= 2000000000ULL) {
                __atomic_store_n(&gGmu.busyPct, 0u, __ATOMIC_RELAXED);
                winBusyNs = 0;
                winTotalNs = 0;
                x1eAdrenoServiceRefreshTelemetry();
                x1eAdrenoServicePeriodicTelemetry();
            } else {
                winTotalNs += dtNs;
            }
            continue;
        }

        if (sAct == x1e_slumber::X1EGpuSlumberAction::kEnter) {
            if (x1eGpuTryEnterSlumber(false)) {
                cur = 0u;
                __atomic_store_n(&gGmu.busyPct, 0u, __ATOMIC_RELAXED);
                winBusyNs = 0;
                winTotalNs = 0;
                x1eAdrenoServiceRefreshTelemetry();
                continue;
            } else {
                slumberFails++;
            }
        }

        const uint64_t busy = readGmuBusyTicks();
        uint64_t busyNs = (busy >= lastBusy) ? ((busy - lastBusy) * 625ULL / 12ULL) : 0ULL; // 19.2 MHz -> 52.083 ns/tick
        if (busyNs > dtNs) busyNs = dtNs;
        lastBusy = busy;

        winBusyNs += busyNs;
        winTotalNs += dtNs;
        __atomic_fetch_add(&gGmu.measuredBusyNs, busyNs, __ATOMIC_RELAXED);

        x1e_dcvs::X1EDcvsParams params = {
            minOpp,
            effMaxOpp,
            wakeOpp,
            static_cast<uint32_t>(rtTarget),
            static_cast<uint32_t>(rtSwapOpp),
            static_cast<uint32_t>(rtLock),
            120000000ULL, // 120 ms swap hold
            80000000ULL,  // 80 ms idle floor
            50000000ULL   // 50 ms wake boost
        };
        x1e_dcvs::X1EDcvsSample sample = {
            nowNs,
            dtNs,
            busyNs,
            swapDelta,
            ringBusy
        };

        dcvsState.curOpp = cur;
        x1e_dcvs::X1EDcvsDecision dec = x1e_dcvs::x1eDcvsStep(oppMHz, kNumGpuOpps, params, dcvsState, sample);
        if (dec.wakeBoosted)
            __atomic_add_fetch(&gGmu.dcvsWakeBoosts, 1ULL, __ATOMIC_RELAXED);

        uint32_t want = dec.wantOpp;
        const uint32_t sampleBusyPct = dtNs ? static_cast<uint32_t>((busyNs * 100ULL) / dtNs) : 0u;
        // Under preempt=3, all non-WindowServer UI apps share Ring 1 with compute workloads.
        // Only trigger full compute boost on real compute bursts (>=4 submits/10ms) or heavy GPU busy (>=55%),
        // preventing light animated desktop apps from pinning 1250 MHz and starving CPU multi-core power budget.
        const bool realComputeBurst = (computeDelta >= 4ULL) || (computeDelta > 0ULL && sampleBusyPct >= 55u);
        if (realComputeBurst) {
            lastComputeNs = nowNs;
            hasLastCompute = true;
        }
        if (cBoost > 0 && rtLock == 0 &&
            (realComputeBurst || (hasLastCompute && nowNs >= lastComputeNs && (nowNs - lastComputeNs) <= 80000000ULL && sampleBusyPct >= 45u))) {
            const uint32_t floorOpp = x1e_dcvs::clampOpp(static_cast<uint32_t>(cBoost), minOpp, effMaxOpp);
            x1e_dcvs::applyOppFloor(want, floorOpp, dcvsState);
        }
        if (inputActive && rtLock == 0) {
            // Active mouse/trackpad/keyboard interaction: instantly lift to effMaxOpp (1250 MHz) for 90Hz fluidity.
            const uint32_t inputFloor = effMaxOpp;
            x1e_dcvs::applyOppFloor(want, inputFloor, dcvsState);
        } else if (animActive && rtLock == 0) {
            // 5.36: Sustained UI animation (>=25fps for >=30ms, e.g. inertial scroll / Mission Control / Space switch):
            // keep >= 1100 MHz (or 1250 MHz under heavy blur/compositing >= 30% GPU busy) to prevent 90Hz->45Hz drops.
            const uint32_t animFloor = (sampleBusyPct >= 30u)
                ? effMaxOpp
                : x1e_dcvs::clampOpp(static_cast<uint32_t>(rtAnimOpp), minOpp, effMaxOpp);
            x1e_dcvs::applyOppFloor(want, animFloor, dcvsState);
        }
        if (ddrFloor != 0 && sampleBusyPct >= 55u && minBwIdx < 8u)
            minBwIdx = 8u;

        want = x1e_dcvs::clampOpp(want, minOpp, effMaxOpp);
        uint32_t wantBw = bwIndexForOpp(want);
        if (wantBw < minBwIdx)
            wantBw = minBwIdx;
        if (wantBw >= kNumBwLevels)
            wantBw = kNumBwLevels - 1u;

        if (want != cur || wantBw != __atomic_load_n(&gGmu.curBwIdx, __ATOMIC_RELAXED)) {
            if (voteGpuOpp(want, minBwIdx)) {
                dcvsState.holdAfterUp = (want > cur) ? 1u : 0u;
                cur = want;
                dcvsState.curOpp = cur;
                dcvsState.downCount = 0u;
                consecutiveFails = 0;
                __atomic_add_fetch(&gGmu.dcvsChanges, 1ULL, __ATOMIC_RELAXED);
            } else {
                __atomic_add_fetch(&gGmu.dcvsFailedVotes, 1ULL, __ATOMIC_RELAXED);
                if (want >= 12u) {
                    const uint32_t fallbackOpp = want - 1u;
                    const uint32_t fuseSafe = __atomic_load_n(&gGmu.fuseSafeMaxOpp, __ATOMIC_ACQUIRE);
                    const int32_t nextOc = (fallbackOpp > fuseSafe) ? static_cast<int32_t>(fallbackOpp) : 0;
                    __atomic_store_n(&gX1EGpuOcMaxOpp, nextOc, __ATOMIC_RELEASE);
                    IOLog("[x1e-gpu] OPP %u (%u MHz) rejected by GMU, clamping ocMaxOpp to %d\n",
                          want, kGpuOpps[want].khz / 1000u, nextOc);
                    consecutiveFails = 0;
                } else if (++consecutiveFails >= 3u) {
                    IOLog("[x1e-gpu] DCVS paused after 3 consecutive HFI vote failures (holding OPP=%u %u MHz)\n",
                          cur, kGpuOpps[cur].khz / 1000u);
                    __atomic_store_n(&gGmu.dcvsEnabled, false, __ATOMIC_RELEASE);
                    return;
                }
            }
        }

        // Update 2-second rolling busy percentage and IORegistry telemetry
        if (winTotalNs >= 2000000000ULL) {
            uint32_t pct = static_cast<uint32_t>((winBusyNs * 100ULL) / winTotalNs);
            __atomic_store_n(&gGmu.busyPct, pct, __ATOMIC_RELAXED);
            winBusyNs = 0;
            winTotalNs = 0;
            x1eAdrenoServiceRefreshTelemetry();
            x1eAdrenoServicePeriodicTelemetry();
        }
    }
}

} // namespace

volatile int32_t gX1EGpuOppLock = 0;
volatile int32_t gX1EGpuDcvsTarget = 20;
volatile int32_t gX1EGpuDcvsSwapOpp = 9;
volatile int32_t gX1EGpuAnimOpp = 10;
volatile int32_t gX1EGpuComputeBoost = 0;
volatile int32_t gX1EDdrBwFloor = 1;
volatile int32_t gX1EGpuSlumberMode = 0;
volatile int32_t gX1EGpuSlumberMs = 500;
volatile int32_t gX1EGpuOcMaxOpp = 0;

uint32_t x1eGmuGetMaxAllowedOpp()
{
    return computeMaxAllowedOpp();
}

uint32_t x1eGmuGetCmdDbMaxOpp()
{
    return __atomic_load_n(&gGmu.cmdDbMaxOpp, __ATOMIC_ACQUIRE);
}

void x1eGmuGetFuseInfo(X1EGpuFuseInfo *out)
{
    if (!out) return;
    *out = gGmu.fuseInfo;
    out->ocMaxOpp  = static_cast<uint32_t>(__atomic_load_n(&gX1EGpuOcMaxOpp, __ATOMIC_ACQUIRE));
    out->effMaxOpp = computeMaxAllowedOpp();
}

bool x1eAdrenoGmuBringup(volatile uint32_t *gpuccVa)
{
    IOLog("[x1e-gpu] === Stage 4.3a GMU Bring-up starting (fw=%u bytes) ===\n", x1e_gmu_fw_size);
    if (x1e_gmu_fw_size < 1024u) {
        IOLog("[x1e-gpu] GMU fw not embedded, aborting Stage 4.3a\n");
        return false;
    }
    if (!setupGmuSmmu())
        return false;
    if (!coldStartGmu())
        return false;
    return sendHfiStartupAndPowerGx(gpuccVa);
}

bool x1eGmuPowerDownToSlumber()
{
    if (!gGmu.gmuCore.va || !gGmu.rscc.va || !gGmu.gpuccVa)
        return false;

    if (!gGmu.hfiReady && !x1eGmuIsGxPowered())
        return true;

    // 1. Release OOB_GPU_SET if held (set bit 31 = OOB_GPU_CLEAR)
    if (gGmu.oobGpuSetHeld) {
        gmuWr(gGmu.gmuCore.va, kHost2GmuIntrSet, 1u << 31);
        gGmu.oobGpuSetHeld = false;
    }

    // 2. Disable XO busy power counter
    gmuWr(gGmu.gmuCore.va, kGmuPowerCounterEnable, 0u);

    // 3. Notify GMU firmware to prepare slumber (RPMh zero votes + GX_GDSC off)
    if (gGmu.hfiReady) {
        struct __attribute__((packed)) { uint32_t header, freq, bw; } slumberMsg = { 0u, 0u, 0u };
        if (!hfiSendAndWaitAck(33u, &slumberMsg, sizeof(slumberMsg), "PREPARE_SLUMBER", false)) {
            IOLog("[x1e-gpu] GMU PREPARE_SLUMBER NACK/TIMEOUT\n");
            return false;
        }
    }

    // 4. Drop AHB fence and wait for GMU CM3 WFI (RBBM_INT_UNMASKED bit 23 cleared)
    gmuWr(gGmu.gmuCore.va, kGmuAhbFenceCtrl, 0u);
    bool wfiOk = false;
    for (unsigned i = 0; i < 1500u; i++) {
        if ((gmuRd(gGmu.gmuCore.va, kGmuRbbmIntUnmaskedStat) & (1u << 23)) == 0u) {
            wfiOk = true;
            break;
        }
        IODelay(10);
    }

    // 5. Disarm HFI & put CM3 into reset
    gGmu.hfiReady = false;
    gmuWr(gGmu.gmuCore.va, kGmu2HostIntrMask, 0xFFFFFFFFu);
    gmuWr(gGmu.gmuCore.va, kGmu2HostIntrClr, 0xFFFFFFFFu);
    gmuWr(gGmu.gmuCore.va, kGmuAoHostIntrMask, 0xFFFFFFFFu);
    gmuWr(gGmu.gmuCore.va, kGmuAoHostIntrClr, 0xFFFFFFFFu);
    gmuWr(gGmu.gmuCore.va, kGmuCm3SysReset, 1u);
    __asm__ volatile("dsb sy" ::: "memory");

    // 6. Verify RSCC idle and GX_GDSCR powered off (CX domain & SMMU CB0 stay alive)
    for (unsigned i = 0; i < 1000u; i++) {
        if (rd32(gGmu.rscc.va, kRsccSeqBusyDrv0 * 4u) == 0u)
            break;
        IODelay(10);
    }
    bool gxOff = false;
    for (unsigned i = 0; i < 1000u; i++) {
        uint32_t gdscr = rd32(gGmu.gpuccVa, kCcGxGdscr);
        if (gdscr != 0xFFFFFFFFu && (gdscr & 0x80000000u) == 0u) {
            gxOff = true;
            break;
        }
        IODelay(10);
    }
    if (!gxOff) {
        IOLog("[x1e-gpu] GMU Slumber power-down failed: GX_GDSCR=%#x wfi=%d\n",
              rd32(gGmu.gpuccVa, kCcGxGdscr), wfiOk ? 1 : 0);
        return false;
    }

    __atomic_store_n(&gGmu.curOpp, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&gGmu.curBwIdx, 0u, __ATOMIC_RELEASE);
    return true;
}

bool x1eGmuPowerUpFromSlumber(uint32_t wakeOpp, bool *outColdFallback)
{
    if (outColdFallback)
        *outColdFallback = false;
    if (!gGmu.gpuccVa || !gGmu.gmuCore.va || !gGmu.cxMisc.va)
        return false;

    const bool tcmRetained = (rd32(gGmu.cxMisc.va, kCxMiscTcmRetCntl * 4u) & 1u) != 0u;
    bool cm3Up = false;
    if (tcmRetained)
        cm3Up = bootGmuCm3AndHfi(/*reloadFirmware=*/false, /*verbose=*/false);
    if (!cm3Up) {
        if (outColdFallback)
            *outColdFallback = true;
        cm3Up = bootGmuCm3AndHfi(/*reloadFirmware=*/true, /*verbose=*/true);
    }
    if (!cm3Up) {
        IOLog("[x1e-gpu] GMU Slumber wake CM3 boot FAILED (tcmRet=%d)\n", tcmRetained ? 1 : 0);
        return false;
    }

    if (!sendStartupHfiAndOobGx(gGmu.gpuccVa, wakeOpp, false)) {
        IOLog("[x1e-gpu] GMU Slumber wake HFI/OOB FAILED (GX_GDSCR=%#x)\n",
              rd32(gGmu.gpuccVa, kCcGxGdscr));
        return false;
    }
    enableGmuBusyCounter();
    return true;
}

bool x1eGmuIsGxPowered()
{
    if (!gGmu.gpuccVa)
        return false;
    uint32_t gdscr = rd32(gGmu.gpuccVa, kCcGxGdscr);
    return (gdscr != 0xFFFFFFFFu) && ((gdscr & 0x80000000u) != 0u);
}

void x1eGmuPreSystemSleep()
{
    __atomic_store_n(&gGmu.systemSleeping, true, __ATOMIC_RELEASE);
    wakeupDcvsThread();
}

void x1eGmuPostSystemWake()
{
    __atomic_store_n(&gGmu.systemSleeping, false, __ATOMIC_RELEASE);
    wakeupDcvsThread();
}

void x1eGmuStartDcvs()
{
    uint32_t wantDcvs = 0u;
    PE_parse_boot_argn("x1e-gpu-dcvs", &wantDcvs, sizeof(wantDcvs));
    uint32_t slumberArg = 0u;
    PE_parse_boot_argn("x1e-gpu-slumber", &slumberArg, sizeof(slumberArg));
    __atomic_store_n(&gX1EGpuSlumberMode, slumberArg ? 1 : 0, __ATOMIC_RELEASE);
    uint32_t slumberMsArg = x1e_slumber::kDefaultIdleThresholdMs;
    if (PE_parse_boot_argn("x1e-gpu-slumber-ms", &slumberMsArg, sizeof(slumberMsArg))) {
        __atomic_store_n(&gX1EGpuSlumberMs,
                         static_cast<int32_t>(x1e_slumber::sanitizeIdleThresholdMs(slumberMsArg)),
                         __ATOMIC_RELEASE);
    }
    const uint32_t maxAllowed = computeMaxAllowedOpp();
    uint32_t cBoost = 0u;
    if (PE_parse_boot_argn("x1e-gpu-cboost", &cBoost, sizeof(cBoost))) {
        if (cBoost > maxAllowed) cBoost = maxAllowed;
        __atomic_store_n(&gX1EGpuComputeBoost, static_cast<int32_t>(cBoost), __ATOMIC_RELEASE);
    }
    uint32_t ddrFloorArg = 1u;
    PE_parse_boot_argn("x1e-ddr-bw-floor", &ddrFloorArg, sizeof(ddrFloorArg));
    __atomic_store_n(&gX1EDdrBwFloor, ddrFloorArg ? 1 : 0, __ATOMIC_RELEASE);
    uint32_t animOppArg = 10u;
    if (PE_parse_boot_argn("x1e-gpu-anim-opp", &animOppArg, sizeof(animOppArg))) {
        if (animOppArg > maxAllowed) animOppArg = maxAllowed;
        __atomic_store_n(&gX1EGpuAnimOpp, static_cast<int32_t>(animOppArg), __ATOMIC_RELEASE);
    }
    if (!wantDcvs) {
        IOLog("[x1e-gpu] GPU DCVS disabled (x1e-gpu-dcvs=0, fixed OPP=%u %u MHz)\n",
              gGmu.curOpp, kGpuOpps[gGmu.curOpp].khz / 1000u);
        return;
    }
    if (!gGmu.hfiReady) {
        IOLog("[x1e-gpu] GPU DCVS skipped (HFI not ready)\n");
        return;
    }
    thread_t thr = nullptr;
    if (kernel_thread_start(gpuDcvsThread, nullptr, &thr) == KERN_SUCCESS) {
        thread_deallocate(thr);
    } else {
        IOLog("[x1e-gpu] GPU DCVS thread start failed\n");
    }
}

void x1eGmuNotifyActivity()
{
    __atomic_add_fetch(&gGmu.activityCount, 1ULL, __ATOMIC_RELAXED);
    if (x1eGpuIsSlumbering())
        wakeupDcvsThread();
}

void x1eGmuNotifySwap()
{
    __atomic_add_fetch(&gGmu.swapCount, 1ULL, __ATOMIC_RELAXED);
    if (x1eGpuIsSlumbering())
        wakeupDcvsThread();
}

void x1eGmuNotifyCompute()
{
    __atomic_add_fetch(&gGmu.computeCount, 1ULL, __ATOMIC_RELAXED);
    if (x1eGpuIsSlumbering())
        wakeupDcvsThread();
}

bool x1eGmuReadBusyNs(uint64_t *total)
{
    *total = __atomic_load_n(&gGmu.measuredBusyNs, __ATOMIC_RELAXED);
    return __atomic_load_n(&gGmu.dcvsEnabled, __ATOMIC_ACQUIRE);
}

void x1eGmuGetDcvsStats(X1EGpuDcvsStats *out)
{
    if (!out) return;
    uint32_t opp = __atomic_load_n(&gGmu.curOpp, __ATOMIC_ACQUIRE);
    if (opp >= kNumGpuOpps) opp = kMaxSafeOpp;
    out->enabled     = __atomic_load_n(&gGmu.dcvsEnabled, __ATOMIC_ACQUIRE);
    out->curOpp      = opp;
    out->curMHz      = kGpuOpps[opp].khz / 1000u;
    out->curBwIdx    = __atomic_load_n(&gGmu.curBwIdx, __ATOMIC_ACQUIRE);
    out->minOpp      = gGmu.minOpp;
    out->maxOpp      = computeMaxAllowedOpp();
    out->busyPct     = __atomic_load_n(&gGmu.busyPct, __ATOMIC_RELAXED);
    out->changes     = __atomic_load_n(&gGmu.dcvsChanges, __ATOMIC_RELAXED);
    out->failedVotes = __atomic_load_n(&gGmu.dcvsFailedVotes, __ATOMIC_RELAXED);
    out->wakeBoosts  = __atomic_load_n(&gGmu.dcvsWakeBoosts, __ATOMIC_RELAXED);
}

uint32_t x1eGmuGetCurMHz()
{
    uint32_t opp = __atomic_load_n(&gGmu.curOpp, __ATOMIC_ACQUIRE);
    if (opp == 0 || opp >= kNumGpuOpps)
        return 0;
    const uint32_t maxAllowed = computeMaxAllowedOpp();
    if (opp > maxAllowed)
        opp = maxAllowed;
    return kGpuOpps[opp].khz / 1000u;
}
