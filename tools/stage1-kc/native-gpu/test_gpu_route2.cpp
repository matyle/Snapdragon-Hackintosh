// SPDX-License-Identifier: BSD-2-Clause-Patent
#include "X1EGpuDcvsPolicy.h"
#include "X1EGpuTlbBatch.h"

#include <cassert>
#include <cstdint>
#include <cstdio>

struct DummyMd {
    int id = 0;
};

static void testSpeedBinDecode()
{
    uint32_t bin = 0, opp = 0;

    // bin = 0 -> OPP 13 (1500 MHz)
    assert(x1e_gpu::decodeX1eGpuSpeedBin(0u << 15, &bin, &opp));
    assert(bin == 0u && opp == 13u);

    // bin = 1 -> OPP 13 (1500 MHz)
    assert(x1e_gpu::decodeX1eGpuSpeedBin((0xA5u) | (1u << 15) | (0x12u << 24), &bin, &opp));
    assert(bin == 1u && opp == 13u);

    // bin = 2 (X1E-78-100) -> OPP 11 (1250 MHz)
    assert(x1e_gpu::decodeX1eGpuSpeedBin((2u << 15) | 0x43u, &bin, &opp));
    assert(bin == 2u && opp == 11u);

    // bin = 3 -> OPP 9 (1100 MHz)
    assert(x1e_gpu::decodeX1eGpuSpeedBin(3u << 15, &bin, &opp));
    assert(bin == 3u && opp == 9u);

    // Unreadable / invalid -> conservative fallback OPP 11
    assert(!x1e_gpu::decodeX1eGpuSpeedBin(0xFFFFFFFFu, &bin, &opp));
    assert(opp == 11u);
    assert(!x1e_gpu::decodeX1eGpuSpeedBin(0x7u << 15, &bin, &opp));
    assert(opp == 11u);
}

static void testTlbBatchQueue()
{
    x1e_gpu::TlbBatchQueue<DummyMd> q{};
    DummyMd d1{1}, d2{2}, d3{3};

    // Push 2 small entries (<= 512 pages total)
    assert(!q.shouldFlushAfterPush(4096ULL));
    assert(q.push(0x10000000ULL, 16384ULL, &d1, false));
    assert(q.push(0x10010000ULL, 32768ULL, &d2, true));
    assert(q.count == 2u);
    assert(q.totalBytes == 49152ULL);
    assert(q.totalPages == 12ULL);

    // Overlap checks
    assert(q.overlaps(0x10000000ULL, 4096ULL));
    assert(q.overlaps(0x10002000ULL, 8192ULL));
    assert(q.overlaps(0x1000F000ULL, 8192ULL));
    assert(!q.overlaps(0x10004000ULL, 49152ULL));
    assert(!q.overlaps(0x20000000ULL, 4096ULL));
    assert(q.overlaps(UINT64_MAX - 4096ULL, 8192ULL) == false);

    // Drain all
    x1e_gpu::TlbBatchQueue<DummyMd>::Entry out[32];
    uint64_t pages = 0ULL;
    uint32_t n = q.drain(out, 32u, &pages);
    assert(n == 2u && pages == 12ULL);
    assert(out[0].md == &d1 && out[0].readOnly == false);
    assert(out[1].md == &d2 && out[1].readOnly == true);
    assert(q.count == 0u && q.totalBytes == 0ULL && q.totalPages == 0ULL);

    // Watermark by bytes (>= 64 MiB)
    assert(q.push(0x20000000ULL, 32ULL << 20, &d1, false));
    assert(!q.shouldFlushAfterPush(16ULL << 20));
    assert(q.shouldFlushAfterPush(32ULL << 20));
    assert(q.drain(out, 32u, &pages) == 1u);

    // Watermark by entry count (32)
    for (uint32_t i = 0; i < 31u; ++i) {
        assert(!q.shouldFlushAfterPush(4096ULL));
        assert(q.push(0x30000000ULL + i * 4096ULL, 4096ULL, &d3, false));
    }
    assert(q.push(0x30000000ULL + 31u * 4096ULL, 4096ULL, &d3, false));
    assert(q.shouldFlushAfterPush(4096ULL));
    assert(!q.push(0x30000000ULL + 32u * 4096ULL, 4096ULL, &d3, false));
    assert(q.drain(out, 32u, &pages) == 32u && pages == 32ULL);
}

static void testDcvsPolicyBounds()
{
    static constexpr uint32_t kMhz[x1e_dcvs::kNumOpps] = {
        0u, 300u, 390u, 550u, 687u, 744u, 800u, 925u, 1000u, 1100u, 1175u, 1250u, 1375u, 1500u
    };

    // Stock 1250 MHz cap must clamp to OPP 11
    x1e_dcvs::X1EDcvsParams p11{2u, 11u, 6u, 20u, 9u, 0u, 120000000ULL, 80000000ULL, 50000000ULL};
    x1e_dcvs::X1EDcvsState st{};
    st.curOpp = 11u;
    x1e_dcvs::X1EDcvsSample s{1000000000ULL, 10000000ULL, 10000000ULL, 0ULL, true};
    auto d11 = x1e_dcvs::x1eDcvsStep(kMhz, x1e_dcvs::kNumOpps, p11, st, s);
    assert(d11.wantOpp == 11u);

    // Unlocked 1500 MHz cap must allow OPP 13 under full load
    x1e_dcvs::X1EDcvsParams p13{2u, 13u, 6u, 20u, 9u, 0u, 120000000ULL, 80000000ULL, 50000000ULL};
    st.curOpp = 11u;
    auto d13 = x1e_dcvs::x1eDcvsStep(kMhz, x1e_dcvs::kNumOpps, p13, st, s);
    assert(d13.wantOpp == 13u);

    // Locked OPP 12 must honor 12 when maxOpp >= 12
    x1e_dcvs::X1EDcvsParams p12Lock = p13;
    p12Lock.oppLock = 12u;
    auto d12 = x1e_dcvs::x1eDcvsStep(kMhz, x1e_dcvs::kNumOpps, p12Lock, st, s);
    assert(d12.wantOpp == 12u && d12.locked);
}

static void testDcvsStepDownAboveSwapFloor()
{
    static constexpr uint32_t kMhz[x1e_dcvs::kNumOpps] = {
        0u, 300u, 390u, 550u, 687u, 744u, 800u, 925u, 1000u, 1100u, 1175u, 1250u, 1375u, 1500u
    };

    // Real-world Yoga 83ED defaults: min=2, max=11 (1250 MHz), target=50%, swapFloor=6 (800 MHz).
    x1e_dcvs::X1EDcvsParams p{2u, 11u, 6u, 50u, 6u, 0u, 120000000ULL, 80000000ULL, 50000000ULL};
    x1e_dcvs::X1EDcvsState st{};
    st.curOpp = 11u;
    st.idleSinceNs = 1000000000ULL;

    // Continuous swaps every 10 ms at light 10% GPU busy: must step down 11 -> 6 and hold at 6.
    uint64_t nowNs = 1000000000ULL;
    for (int tick = 0; tick < 40; ++tick) {
        nowNs += 10000000ULL;
        x1e_dcvs::X1EDcvsSample s{nowNs, 10000000ULL, 1000000ULL, 1ULL, false};
        auto dec = x1e_dcvs::x1eDcvsStep(kMhz, x1e_dcvs::kNumOpps, p, st, s);
        assert(dec.swapFloorActive);
        assert(dec.wantOpp >= 6u);
        if (dec.wantOpp != st.curOpp) {
            st.holdAfterUp = (dec.wantOpp > st.curOpp) ? 1u : 0u;
            st.curOpp = dec.wantOpp;
            st.downCount = 0u;
        }
    }
    assert(st.curOpp == 6u);
    assert(st.downCount == 0u);

    // Once swaps stop and swapHoldNs (120 ms) expires, must continue stepping down below swapFloor.
    for (int tick = 0; tick < 30; ++tick) {
        nowNs += 10000000ULL;
        x1e_dcvs::X1EDcvsSample s{nowNs, 10000000ULL, 1000000ULL, 0ULL, false};
        auto dec = x1e_dcvs::x1eDcvsStep(kMhz, x1e_dcvs::kNumOpps, p, st, s);
        if (dec.wantOpp != st.curOpp) {
            st.holdAfterUp = (dec.wantOpp > st.curOpp) ? 1u : 0u;
            st.curOpp = dec.wantOpp;
            st.downCount = 0u;
        }
    }
    assert(st.curOpp < 6u);
}

static void testDcvsHighLoadClearsStaleDownCount()
{
    static constexpr uint32_t kMhz[x1e_dcvs::kNumOpps] = {
        0u, 300u, 390u, 550u, 687u, 744u, 800u, 925u, 1000u, 1100u, 1175u, 1250u, 1375u, 1500u
    };

    x1e_dcvs::X1EDcvsParams p{2u, 11u, 6u, 50u, 0u, 0u, 120000000ULL, 80000000ULL, 50000000ULL};
    x1e_dcvs::X1EDcvsState st{};
    st.curOpp = 11u;
    st.idleSinceNs = 1000000000ULL;

    uint64_t nowNs = 1000000000ULL;
    // 3 quiet ticks accumulate downCount == 3
    for (int i = 0; i < 3; ++i) {
        nowNs += 10000000ULL;
        x1e_dcvs::X1EDcvsSample s{nowNs, 10000000ULL, 500000ULL, 0ULL, false};
        auto dec = x1e_dcvs::x1eDcvsStep(kMhz, x1e_dcvs::kNumOpps, p, st, s);
        assert(dec.wantOpp == 11u);
    }
    assert(st.downCount == 3u);

    // A 95% spike at maxOpp must clear stale downCount so the next single quiet tick doesn't drop.
    nowNs += 10000000ULL;
    x1e_dcvs::X1EDcvsSample spike{nowNs, 10000000ULL, 9500000ULL, 0ULL, true};
    auto dSpike = x1e_dcvs::x1eDcvsStep(kMhz, x1e_dcvs::kNumOpps, p, st, spike);
    assert(dSpike.wantOpp == 11u);
    assert(st.downCount == 0u);

    nowNs += 10000000ULL;
    x1e_dcvs::X1EDcvsSample after{nowNs, 10000000ULL, 500000ULL, 0ULL, false};
    auto dAfter = x1e_dcvs::x1eDcvsStep(kMhz, x1e_dcvs::kNumOpps, p, st, after);
    assert(dAfter.wantOpp == 11u);
}

static void testApplyOppFloorSemantics()
{
    x1e_dcvs::X1EDcvsState st{};
    uint32_t want = 13u;
    st.downCount = 3u;

    // Above floor (e.g. OC OPP 13 above cBoost 11 or animOpp 10): must preserve downCount.
    x1e_dcvs::applyOppFloor(want, 11u, st);
    assert(want == 13u && st.downCount == 3u);

    // At floor: must hold floor and reset downCount.
    want = 11u;
    x1e_dcvs::applyOppFloor(want, 11u, st);
    assert(want == 11u && st.downCount == 0u);

    // Below floor: must lift to floor and reset downCount.
    want = 8u;
    st.downCount = 2u;
    x1e_dcvs::applyOppFloor(want, 10u, st);
    assert(want == 10u && st.downCount == 0u);
}

int main()
{
    testSpeedBinDecode();
    testTlbBatchQueue();
    testDcvsPolicyBounds();
    testDcvsStepDownAboveSwapFloor();
    testDcvsHighLoadClearsStaleDownCount();
    testApplyOppFloorSemantics();
    std::printf("test_gpu_route2: ALL_PASSED\n");
    return 0;
}
