// SPDX-License-Identifier: BSD-2-Clause-Patent
//
// X1EGpuDcvsPolicy.h: Clean-room pure DCVS decision policy for Adreno X1-85
// (90 Hz frame-budget aware with swap-activity floor & runtime sysctl overrides).

#ifndef X1E_GPU_DCVS_POLICY_H
#define X1E_GPU_DCVS_POLICY_H

#include <stdint.h>

namespace x1e_dcvs {

static constexpr uint32_t kMinSafeOpp  = 1u;
static constexpr uint32_t kMaxSafeOpp  = 11u;
static constexpr uint32_t kMaxTableOpp = 13u;
static constexpr uint32_t kNumOpps     = 14u;

struct X1EDcvsParams {
    uint32_t minOpp;
    uint32_t maxOpp;
    uint32_t wakeOpp;
    uint32_t targetPct;
    uint32_t swapFloorOpp; // 0 = disabled, otherwise 1..11 (e.g. 9 = 1000 MHz)
    uint32_t oppLock;      // 0 = auto, 1..11 = force fixed OPP
    uint64_t swapHoldNs;   // keep swap floor active for this long after last swap (e.g. 120 ms)
    uint64_t idleFloorNs;  // drop to minOpp after this long without work (e.g. 80 ms)
    uint64_t wakeBoostNs;  // wake boost window (e.g. 50 ms)
};

struct X1EDcvsState {
    uint32_t curOpp;
    bool     idle;
    uint32_t downCount;
    uint32_t holdAfterUp;
    uint64_t runNs;
    uint64_t idleSinceNs;
    uint64_t lastSwapNs;
    uint64_t wakeEndNs;
    bool     hasLastSwap;
};

struct X1EDcvsSample {
    uint64_t nowNs;
    uint64_t dtNs;
    uint64_t busyNs;
    uint64_t swapDelta;
    bool     ringBusy;
};

struct X1EDcvsDecision {
    uint32_t wantOpp;
    bool     wakeBoosted;
    bool     swapFloorActive;
    bool     locked;
};

static inline uint32_t clampOpp(uint32_t opp, uint32_t lo, uint32_t hi)
{
    if (opp < lo) return lo;
    if (opp > hi) return hi;
    return opp;
}

static inline void applyOppFloor(uint32_t &want, uint32_t floorOpp, X1EDcvsState &st)
{
    if (want < floorOpp)
        want = floorOpp;
    if (want <= floorOpp)
        st.downCount = 0u;
}

static inline uint32_t tableMaxOpp(uint32_t oppCount)
{
    if (oppCount <= kMinSafeOpp)
        return kMinSafeOpp;
    const uint32_t last = oppCount - 1u;
    return (last < kMaxTableOpp) ? last : kMaxTableOpp;
}

static inline uint32_t oppForMHz(const uint32_t *mhzTable, uint32_t count,
                                 uint64_t mhz, uint32_t minOpp, uint32_t maxOpp)
{
    const uint32_t tMax = tableMaxOpp(count);
    uint32_t lo = clampOpp(minOpp, kMinSafeOpp, tMax);
    uint32_t hi = clampOpp(maxOpp, lo, tMax);
    if (hi >= count) hi = count - 1u;
    for (uint32_t i = lo; i <= hi; i++) {
        if (static_cast<uint64_t>(mhzTable[i]) >= mhz)
            return i;
    }
    return hi;
}

static inline X1EDcvsDecision x1eDcvsStep(const uint32_t *mhzTable, uint32_t oppCount,
                                          const X1EDcvsParams &rawParams,
                                          X1EDcvsState &st, const X1EDcvsSample &s)
{
    X1EDcvsDecision out = { st.curOpp, false, false, false };
    if (!s.dtNs || !mhzTable || oppCount <= kMinSafeOpp)
        return out;

    const uint32_t tMax = tableMaxOpp(oppCount);
    const uint32_t minOpp = clampOpp(rawParams.minOpp, kMinSafeOpp, tMax);
    const uint32_t maxOpp = clampOpp(rawParams.maxOpp, minOpp, tMax);
    const uint32_t wakeOpp = clampOpp(rawParams.wakeOpp, minOpp, maxOpp);
    uint32_t targetPct = rawParams.targetPct;
    if (targetPct < 10u) targetPct = 10u;
    if (targetPct > 90u) targetPct = 90u;

    uint32_t cur = clampOpp(st.curOpp, minOpp, maxOpp);

    if (rawParams.oppLock > 0u) {
        const uint32_t lockedOpp = clampOpp(rawParams.oppLock, minOpp, maxOpp);
        st.downCount = 0u;
        st.holdAfterUp = 0u;
        st.idle = false;
        st.idleSinceNs = s.nowNs;
        out.wantOpp = lockedOpp;
        out.locked = true;
        return out;
    }

    if (s.swapDelta > 0ULL) {
        st.lastSwapNs = s.nowNs;
        st.hasLastSwap = true;
    }

    const bool swapActive = (rawParams.swapFloorOpp > 0u) &&
        ((s.swapDelta > 0ULL) ||
         (st.hasLastSwap && s.nowNs >= st.lastSwapNs && (s.nowNs - st.lastSwapNs) <= rawParams.swapHoldNs));

    const uint64_t busyNs = (s.busyNs > s.dtNs) ? s.dtNs : s.busyNs;
    const bool active = (busyNs * 100ULL >= s.dtNs) || s.ringBusy || (s.swapDelta > 0ULL);

    const uint32_t curMHz = mhzTable[cur];
    const uint64_t needMHz = (busyNs * static_cast<uint64_t>(curMHz) * 100ULL) /
                             (s.dtNs * static_cast<uint64_t>(targetPct));
    st.runNs = (busyNs * 100ULL >= s.dtNs * 95ULL) ? (st.runNs + s.dtNs) : 0ULL;

    uint32_t want = cur;
    bool rested = false;
    if (busyNs * 100ULL > s.dtNs * 85ULL || st.runNs >= 50000000ULL) {
        want = maxOpp;
        st.downCount = 0u;
    } else {
        const uint32_t upOpp = oppForMHz(mhzTable, oppCount, (needMHz * 11ULL) / 10ULL, minOpp, maxOpp);
        if (upOpp > cur) {
            want = upOpp;
        } else if (active) {
            if (cur > minOpp) {
                const uint32_t lowerMHz = mhzTable[cur - 1u];
                if (needMHz * 10ULL <= static_cast<uint64_t>(lowerMHz) * 8ULL) {
                    if (++st.downCount >= 4u + st.holdAfterUp)
                        want = cur - 1u;
                } else {
                    st.downCount = 0u;
                }
            } else {
                st.downCount = 0u;
            }
        } else {
            const uint64_t quietNs = (s.nowNs >= st.idleSinceNs) ? (s.nowNs - st.idleSinceNs) : 0ULL;
            if (quietNs >= rawParams.idleFloorNs) {
                want = minOpp;
                rested = true;
            }
        }
    }

    if (active)
        st.idleSinceNs = s.nowNs;
    if (rested && !swapActive)
        st.idle = true;
    if (active && st.idle) {
        st.idle = false;
        st.wakeEndNs = s.nowNs + rawParams.wakeBoostNs;
        out.wakeBoosted = true;
    }
    if (s.nowNs < st.wakeEndNs)
        applyOppFloor(want, wakeOpp, st);

    if (swapActive) {
        const uint32_t swapFloor = clampOpp(rawParams.swapFloorOpp, minOpp, maxOpp);
        applyOppFloor(want, swapFloor, st);
        out.swapFloorActive = true;
    }

    want = clampOpp(want, minOpp, maxOpp);
    out.wantOpp = want;
    return out;
}

} // namespace x1e_dcvs

#endif // X1E_GPU_DCVS_POLICY_H
