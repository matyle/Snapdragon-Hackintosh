#!/bin/sh
# SPDX-License-Identifier: MIT
# Monotonic early-boot wall-clock floor for Snapdragon X1E bare-metal macOS.
#
# Qualcomm X1E PMIC RTC is a read-only counter whose OS wall-clock offset is not
# shared across UEFI cold boots or Linux/Windows dual-boot transitions. When XNU
# boots with a wall clock days or weeks behind real time, timed's first NTP step
# (+days) exceeds the router's DHCP lease duration and can immediately invalidate
# ipconfigd's initial Wi-Fi DHCP lease as well as early TLS handshakes.
#
# Modes:
#   x1e-clock-floor.sh          # LaunchDaemon loop (lift regressed clock, persist every 60s & on SIGTERM)
#   x1e-clock-floor.sh --once   # Single early-boot check + persist pass
#   x1e-clock-floor.sh status   # Print current UTC epoch and saved monotonic floor

set -eu

STATE_FILE="${X1E_CLOCK_FLOOR_STATE:-/private/var/db/x1e-clock-floor.epoch}"
MIN_SANE_EPOCH="${X1E_CLOCK_FLOOR_MIN_EPOCH:-1767225600}" # 2026-01-01T00:00:00Z

read_now_epoch() {
    if [ -n "${X1E_CLOCK_FLOOR_FAKE_NOW:-}" ]; then
        printf '%s\n' "$X1E_CLOCK_FLOOR_FAKE_NOW"
    else
        /bin/date -u +%s
    fi
}

apply_clock_epoch() {
    target="$1"
    if [ -n "${X1E_CLOCK_FLOOR_SET_HOOK:-}" ]; then
        printf '%s\n' "$target" > "$X1E_CLOCK_FLOOR_SET_HOOK"
        return 0
    fi
    formatted="$(/bin/date -u -r "$target" "+%m%d%H%M%Y.%S")"
    /bin/date -u "$formatted" >/dev/null
}

read_saved_floor() {
    if [ ! -f "$STATE_FILE" ]; then
        printf '0\n'
        return 0
    fi
    val="$(/usr/bin/awk '/^[0-9]+$/ {print $1; exit}' "$STATE_FILE" 2>/dev/null || true)"
    printf '%s\n' "${val:-0}"
}

save_epoch_if_monotonic() {
    candidate="$1"
    if [ "$candidate" -lt "$MIN_SANE_EPOCH" ]; then
        return 0
    fi
    prev="$(read_saved_floor)"
    if [ "$candidate" -ge "$prev" ]; then
        dir="$(/usr/bin/dirname "$STATE_FILE")"
        /bin/mkdir -p "$dir"
        tmp="${STATE_FILE}.tmp.$$"
        printf '%s\n' "$candidate" > "$tmp"
        /bin/chmod 0644 "$tmp"
        /bin/mv -f "$tmp" "$STATE_FILE"
    fi
}

restore_if_regressed() {
    floor="$(read_saved_floor)"
    now="$(read_now_epoch)"
    if [ "$floor" -lt "$MIN_SANE_EPOCH" ]; then
        save_epoch_if_monotonic "$now"
        return 0
    fi
    if [ "$now" -lt "$floor" ]; then
        target=$((floor + 2))
        apply_clock_epoch "$target"
        if [ -z "${X1E_CLOCK_FLOOR_SET_HOOK:-}" ] && [ -x /usr/bin/logger ]; then
            /usr/bin/logger -t x1e-clock-floor "Lifted regressed boot clock from epoch ${now} to monotonic floor ${target}"
        fi
        save_epoch_if_monotonic "$target"
    else
        save_epoch_if_monotonic "$now"
    fi
}

if [ "${1:-}" = "status" ]; then
    printf 'now_epoch=%s\nsaved_floor=%s\nstate_file=%s\n' "$(read_now_epoch)" "$(read_saved_floor)" "$STATE_FILE"
    exit 0
fi

trap 'save_epoch_if_monotonic "$(read_now_epoch)"; exit 0' TERM INT HUP

restore_if_regressed

if [ "${1:-}" = "--once" ]; then
    exit 0
fi

while :; do
    /bin/sleep 60 &
    wait $! || true
    save_epoch_if_monotonic "$(read_now_epoch)"
done
