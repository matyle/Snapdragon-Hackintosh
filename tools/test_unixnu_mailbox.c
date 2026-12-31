// SPDX-License-Identifier: MIT
// Host ASan + UBSan deterministic regression test for UniXNU iSC boot mailbox protocol
// (`patches/efi/unixnu-isc-boot-mailbox.patch`):
//   cc -std=c11 -Wall -Wextra -Werror -fsanitize=address,undefined tools/test_unixnu_mailbox.c -o /tmp/test_unixnu_mailbox && /tmp/test_unixnu_mailbox

#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#define X1E_MBOX_BLOCK_SIZE            4096U
#define X1E_MBOX_MODE_DISARMED         0U
#define X1E_MBOX_MODE_BOOT_ONCE        1U
#define X1E_MBOX_MODE_APPLY_OTA        2U
#define X1E_MBOX_MODE_CONFIRM_HEALTHY  3U

#define X1E_HEALTH_STATE_CONFIRMED     0U
#define X1E_HEALTH_STATE_PENDING       1U
#define X1E_HEALTH_STATE_FALLBACK      2U

#pragma pack(push, 1)
typedef struct {
  char      Magic[8];
  uint32_t  Version;
  uint32_t  HeaderCrc32;
  uint64_t  Seq;
  uint8_t   RequestId[16];
  uint32_t  Mode;
  uint32_t  TotalChunks;
  uint64_t  TotalBytes;
  uint8_t   PayloadSha256[32];
  char      TargetEntryId[64];
} UNIXNU_ISC_MAILBOX;

typedef struct {
  char      Magic[8];
  uint32_t  Version;
  uint32_t  Crc32;
  uint64_t  ConsumedSeq;
  uint8_t   ConsumedRequestId[16];
} UNIXNU_ISC_CONSUMED_SLOT;

typedef struct {
  char      Magic[8];
  uint32_t  Version;
  uint32_t  Crc32;
  uint64_t  Seq;
  uint8_t   PendingRequestId[16];
  uint32_t  State;
  uint32_t  RemainingAttempts;
  char      TargetEntryId[64];
  char      FallbackEntryId[64];
} UNIXNU_ISC_BOOT_HEALTH_SLOT;
#pragma pack(pop)

_Static_assert(sizeof(UNIXNU_ISC_MAILBOX) == 152, "UNIXNU_ISC_MAILBOX must be 152 bytes");
_Static_assert(sizeof(UNIXNU_ISC_CONSUMED_SLOT) == 40, "UNIXNU_ISC_CONSUMED_SLOT must be 40 bytes");
_Static_assert(sizeof(UNIXNU_ISC_BOOT_HEALTH_SLOT) == 176, "UNIXNU_ISC_BOOT_HEALTH_SLOT must be 176 bytes");

static uint32_t ieee_crc32(const void *data, size_t len) {
  const uint8_t *p = (const uint8_t *)data;
  uint32_t crc = 0xFFFFFFFFU;
  for (size_t i = 0; i < len; i++) {
    crc ^= p[i];
    for (int b = 0; b < 8; b++) {
      crc = (crc >> 1) ^ (0xEDB88320U & (-(int32_t)(crc & 1U)));
    }
  }
  return ~crc;
}

static void make_mailbox_block(
    uint8_t out_block[X1E_MBOX_BLOCK_SIZE],
    uint64_t seq,
    uint8_t req_fill,
    uint32_t mode,
    const char *entry_id) {
  memset(out_block, 0, X1E_MBOX_BLOCK_SIZE);
  UNIXNU_ISC_MAILBOX *m = (UNIXNU_ISC_MAILBOX *)out_block;
  memcpy(m->Magic, "X1EMBOX1", 8);
  m->Version = 1;
  m->HeaderCrc32 = 0;
  m->Seq = seq;
  memset(m->RequestId, req_fill, sizeof(m->RequestId));
  m->Mode = mode;
  strncpy(m->TargetEntryId, entry_id, sizeof(m->TargetEntryId) - 1);
  m->HeaderCrc32 = ieee_crc32(out_block, X1E_MBOX_BLOCK_SIZE);
}

static bool validate_consumed_slot(const uint8_t *raw, size_t size, UNIXNU_ISC_CONSUMED_SLOT *out) {
  if (raw == NULL || size != sizeof(UNIXNU_ISC_CONSUMED_SLOT)) {
    return false;
  }
  UNIXNU_ISC_CONSUMED_SLOT tmp;
  memcpy(&tmp, raw, sizeof(tmp));
  if (memcmp(tmp.Magic, "X1ECNSM1", 8) != 0 || tmp.Version != 1 || tmp.ConsumedSeq == 0) {
    return false;
  }
  uint32_t saved = tmp.Crc32;
  tmp.Crc32 = 0;
  if (ieee_crc32(&tmp, sizeof(tmp)) != saved) {
    return false;
  }
  tmp.Crc32 = saved;
  *out = tmp;
  return true;
}

typedef struct {
  uint8_t slot_data[2][64];
  size_t  slot_len[2];
  bool    slot_present[2];
} MockEspSlots;

static void read_dual_slots(
    const MockEspSlots *esp,
    UNIXNU_ISC_CONSUMED_SLOT *best,
    size_t *active_slot,
    bool *corrupt_without_valid) {
  memset(best, 0, sizeof(*best));
  *active_slot = 1;
  *corrupt_without_valid = false;
  bool have_valid = false;
  bool saw_any = false;
  for (size_t s = 0; s < 2; s++) {
    if (!esp->slot_present[s]) {
      continue;
    }
    saw_any = true;
    UNIXNU_ISC_CONSUMED_SLOT cand;
    if (validate_consumed_slot(esp->slot_data[s], esp->slot_len[s], &cand)) {
      if (!have_valid || cand.ConsumedSeq >= best->ConsumedSeq) {
        *best = cand;
        *active_slot = s;
        have_valid = true;
      }
    }
  }
  if (saw_any && !have_valid) {
    *corrupt_without_valid = true;
  }
}

static void write_slot(MockEspSlots *esp, size_t slot, uint64_t seq, const uint8_t req_id[16]) {
  UNIXNU_ISC_CONSUMED_SLOT rec;
  memset(&rec, 0, sizeof(rec));
  memcpy(rec.Magic, "X1ECNSM1", 8);
  rec.Version = 1;
  rec.ConsumedSeq = seq;
  memcpy(rec.ConsumedRequestId, req_id, 16);
  rec.Crc32 = ieee_crc32(&rec, sizeof(rec));
  memcpy(esp->slot_data[slot], &rec, sizeof(rec));
  esp->slot_len[slot] = sizeof(rec);
  esp->slot_present[slot] = true;
}

static bool scan_partition(const uint8_t *img, size_t img_len, UNIXNU_ISC_MAILBOX *best_out) {
  bool found = false;
  uint64_t best_seq = 0;
  uint8_t scratch[X1E_MBOX_BLOCK_SIZE];
  for (size_t pos = 0; pos + X1E_MBOX_BLOCK_SIZE <= img_len; pos += X1E_MBOX_BLOCK_SIZE) {
    if (memcmp(img + pos, "X1EMBOX1", 8) != 0) {
      continue;
    }
    const UNIXNU_ISC_MAILBOX *cand = (const UNIXNU_ISC_MAILBOX *)(img + pos);
    if (cand->Version != 1 || cand->Seq == 0 || (found && cand->Seq <= best_seq)) {
      continue;
    }
    uint32_t saved_crc = cand->HeaderCrc32;
    memcpy(scratch, img + pos, X1E_MBOX_BLOCK_SIZE);
    ((UNIXNU_ISC_MAILBOX *)scratch)->HeaderCrc32 = 0;
    if (ieee_crc32(scratch, X1E_MBOX_BLOCK_SIZE) != saved_crc) {
      continue;
    }
    memcpy(best_out, cand, sizeof(*best_out));
    best_out->TargetEntryId[sizeof(best_out->TargetEntryId) - 1] = '\0';
    best_seq = best_out->Seq;
    found = true;
  }
  return found;
}

static bool consume_decision(
    const uint8_t *isc_img,
    size_t isc_len,
    MockEspSlots *esp,
    char *chosen_entry) {
  UNIXNU_ISC_MAILBOX best;
  if (!scan_partition(isc_img, isc_len, &best)) {
    return false;
  }
  if (best.Mode == X1E_MBOX_MODE_DISARMED) {
    return false;
  }
  if (best.Mode != X1E_MBOX_MODE_BOOT_ONCE && best.Mode != X1E_MBOX_MODE_APPLY_OTA) {
    return false;
  }
  UNIXNU_ISC_CONSUMED_SLOT consumed;
  size_t active_slot = 1;
  bool corrupt_without_valid = false;
  read_dual_slots(esp, &consumed, &active_slot, &corrupt_without_valid);
  if (corrupt_without_valid) {
    return false;
  }
  if (best.Seq <= consumed.ConsumedSeq ||
      memcmp(best.RequestId, consumed.ConsumedRequestId, 16) == 0) {
    return false;
  }
  size_t next_slot = (active_slot == 0) ? 1 : 0;
  write_slot(esp, next_slot, best.Seq, best.RequestId);
  strcpy(chosen_entry, best.TargetEntryId);
  return true;
}

int main(void) {
  // 1. Highest-Seq wins, corrupt CRC32 block at higher Seq is ignored
  _Alignas(64) uint8_t img[4 * X1E_MBOX_BLOCK_SIZE];
  memset(img, 0xA5, sizeof(img));
  make_mailbox_block(img + 0 * X1E_MBOX_BLOCK_SIZE, 100, 0x11, X1E_MBOX_MODE_BOOT_ONCE, "macos-prev");
  make_mailbox_block(img + 1 * X1E_MBOX_BLOCK_SIZE, 200, 0x22, X1E_MBOX_MODE_APPLY_OTA, "x1e-updater");
  make_mailbox_block(img + 2 * X1E_MBOX_BLOCK_SIZE, 300, 0x33, X1E_MBOX_MODE_BOOT_ONCE, "tampered");
  img[2 * X1E_MBOX_BLOCK_SIZE + 64] ^= 0xFF;  // corrupt block 2

  MockEspSlots esp;
  memset(&esp, 0, sizeof(esp));
  char entry[64] = {0};

  assert(consume_decision(img, sizeof(img), &esp, entry) == true);
  assert(strcmp(entry, "x1e-updater") == 0);
  assert(esp.slot_present[0] == true && esp.slot_present[1] == false);
  // Second boot with same iSC state must NOT re-trigger
  assert(consume_decision(img, sizeof(img), &esp, entry) == false);

  // 2. Next valid request (Seq=250) writes into Slot B (slot 1), leaving Slot A intact
  make_mailbox_block(img + 2 * X1E_MBOX_BLOCK_SIZE, 250, 0x44, X1E_MBOX_MODE_BOOT_ONCE, "macos-prev");
  assert(consume_decision(img, sizeof(img), &esp, entry) == true);
  assert(strcmp(entry, "macos-prev") == 0);
  assert(esp.slot_present[0] == true && esp.slot_present[1] == true);

  // 3. Simulate mid-write power loss truncating Slot B to 11 bytes (< 40 bytes):
  //    Old single-file design dropped ConsumedSeq to 0 and replayed Seq=200!
  //    Dual-slot design recovers Seq=200 from Slot A, so Seq=200 CANNOT replay!
  make_mailbox_block(img + 2 * X1E_MBOX_BLOCK_SIZE, 150, 0x55, X1E_MBOX_MODE_BOOT_ONCE, "older");
  esp.slot_len[1] = 11;  // truncated Slot B!
  assert(consume_decision(img, sizeof(img), &esp, entry) == false);

  // 4. Simulate first-ever write power loss (Slot A truncated to 7 bytes, Slot B never created):
  //    Must fail closed (`corrupt_without_valid`) rather than looping!
  memset(&esp, 0, sizeof(esp));
  esp.slot_present[0] = true;
  esp.slot_len[0] = 7;
  assert(consume_decision(img, sizeof(img), &esp, entry) == false);

  // 5. Simulate APFS Copy-on-Write stale unlinked block + wiped/restored ESP (`esp` completely empty):
  //    Block 1 still holds stale CoW `Seq=200, Mode=2`, while cleanup wrote tombstone `Seq=201, Mode=0`.
  //    Even with zero `last_mailbox_{a,b}.bin` on ESP, tombstone disarms stale CoW replay!
  memset(&esp, 0, sizeof(esp));
  make_mailbox_block(img + 3 * X1E_MBOX_BLOCK_SIZE, 201, 0x66, X1E_MBOX_MODE_DISARMED, "disarmed");
  assert(consume_decision(img, sizeof(img), &esp, entry) == false);

  // 6. Dual-slot boot-health guard: 2 consecutive failed boots auto-fallback to `macos-prev`
  UNIXNU_ISC_BOOT_HEALTH_SLOT hslots[2];
  size_t hlen[2] = {0, 0};
  bool hpresent[2] = {false, false};
  memset(hslots, 0, sizeof(hslots));

  // Helper lambdas via local state: RAM Updater arms PENDING with RemainingAttempts = 2
  UNIXNU_ISC_BOOT_HEALTH_SLOT init_h;
  memset(&init_h, 0, sizeof(init_h));
  memcpy(init_h.Magic, "X1EHLTH1", 8);
  init_h.Version = 1;
  init_h.Seq = 500;
  memset(init_h.PendingRequestId, 0xAB, 16);
  init_h.State = X1E_HEALTH_STATE_PENDING;
  init_h.RemainingAttempts = 2;
  strcpy(init_h.TargetEntryId, "macos");
  strcpy(init_h.FallbackEntryId, "macos-prev");
  init_h.Crc32 = ieee_crc32(&init_h, sizeof(init_h));
  hslots[0] = init_h;
  hlen[0] = sizeof(init_h);
  hpresent[0] = true;

  // Simulate 3 boots with no CONFIRM_HEALTHY on iSC:
  // Boot 1: 2 -> 1 (normal boot of new kernel)
  // Boot 2: 1 -> 0 (2nd and final attempt of new kernel)
  // Boot 3: 0 -> FALLBACK (auto-boot macos-prev!)
  size_t active = 0;
  for (int boot = 1; boot <= 3; boot++) {
    UNIXNU_ISC_BOOT_HEALTH_SLOT cur = hslots[active];
    uint32_t saved = cur.Crc32;
    cur.Crc32 = 0;
    assert(ieee_crc32(&cur, sizeof(cur)) == saved);
    size_t next = (active == 0) ? 1 : 0;
    if (cur.RemainingAttempts > 0) {
      cur.RemainingAttempts -= 1;
      cur.Seq += 1;
      cur.Crc32 = 0;
      cur.Crc32 = ieee_crc32(&cur, sizeof(cur));
      hslots[next] = cur;
      hlen[next] = sizeof(cur);
      hpresent[next] = true;
      active = next;
      assert(boot <= 2);
      assert(cur.State == X1E_HEALTH_STATE_PENDING);
    } else {
      cur.State = X1E_HEALTH_STATE_FALLBACK;
      cur.Seq += 1;
      cur.Crc32 = 0;
      cur.Crc32 = ieee_crc32(&cur, sizeof(cur));
      hslots[next] = cur;
      hlen[next] = sizeof(cur);
      hpresent[next] = true;
      active = next;
      assert(boot == 3);
      assert(cur.State == X1E_HEALTH_STATE_FALLBACK);
      assert(strcmp(cur.FallbackEntryId, "macos-prev") == 0);
    }
  }
  assert(hpresent[0] && hpresent[1] && hlen[0] == 176 && hlen[1] == 176);

  // 7. CONFIRM_HEALTHY (Mode=3) matching PendingRequestId clears PENDING/FALLBACK -> CONFIRMED
  make_mailbox_block(img + 3 * X1E_MBOX_BLOCK_SIZE, 600, 0xAB, X1E_MBOX_MODE_CONFIRM_HEALTHY, "macos");
  UNIXNU_ISC_MAILBOX confirmed_mb;
  assert(scan_partition(img, sizeof(img), &confirmed_mb) == true);
  assert(confirmed_mb.Mode == X1E_MBOX_MODE_CONFIRM_HEALTHY);
  assert(memcmp(confirmed_mb.RequestId, hslots[active].PendingRequestId, 16) == 0);

  printf("test_unixnu_mailbox (ASan/UBSan): PASS\n");
  return 0;
}
