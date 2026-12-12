// Host test for src/airtime_governor.h. Built and run by
// tools/lora_usb/test_airtime_governor.py with the system C++ compiler.
//
//   airtime_governor_test toa    print the time-on-air table compared in Python
//   airtime_governor_test unit   deterministic unit checks
//   airtime_governor_test sim    randomized adversarial simulations
//   airtime_governor_test        unit and sim
//
// The simulations keep a real time line in microseconds, feed the governor a
// 32-bit millisecond clock that wraps and restarts at every simulated reboot,
// and check every one-hour window of the resulting transmissions exactly.
// The ledger simulations also keep the persistent governor's records in a
// simulated storage that survives reboots and can lose power before, during
// or after any write or erase.
#include "../src/airtime_governor.h"

#include <algorithm>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <memory>
#include <random>
#include <string>
#include <vector>

namespace
{

int failures = 0;

#define CHECK(cond)                                                       \
  do                                                                      \
  {                                                                       \
    if (!(cond))                                                          \
    {                                                                     \
      std::fprintf(stderr, "%s:%d: CHECK failed: %s\n", __FILE__, __LINE__, \
                   #cond);                                                \
      ++failures;                                                         \
    }                                                                     \
  } while (0)

using airtime::Decision;
using airtime::HourGovernor;
using airtime::LedgerState;
using airtime::PersistentHourGovernor;
using airtime::StorageRead;
typedef PersistentHourGovernor::Record Record;

// Firmware configuration (src/main.cpp, profile 4).
const uint32_t kBudgetUs = 324000000u;  // 9 % of an hour
const uint32_t kDisregardMs = 5;
const uint32_t kGuardUs = 50000;
const uint32_t kWindowMs = airtime::kWindowMs;
const uint32_t kBucketMs = airtime::kBucketMs;
const uint64_t kWindowUs = uint64_t(kWindowMs) * 1000u;

uint32_t toaBandO(uint32_t airBytes)
{
  return airtime::loraTimeOnAirUs(airBytes, 5, 125000, 5, 12);
}

// Ledger configuration (src/main.cpp, profile 4).
const uint32_t kReservationUs = 10000000u;
const uint8_t kProfile = 4;
const uint32_t kMaxLeaseUs = 119360u + kGuardUs;  // 218 bytes on air
const uint32_t kMaxGapUs = (kDisregardMs + 1) * 1000u;

// One transmission: begin, then finish after measuredUs.
Decision transmit(HourGovernor& g, uint32_t& nowMs, uint32_t toaUs, uint32_t leaseUs,
                  uint32_t measuredUs)
{
  const Decision d = g.begin(nowMs, toaUs, leaseUs);
  if (d == Decision::Allowed)
  {
    nowMs += (measuredUs + 999) / 1000;
    g.finish(nowMs, measuredUs);
  }
  return d;
}

// ---------------------------------------------------------------------------
// Unit checks
// ---------------------------------------------------------------------------

void testTimeOnAirReferences()
{
  // LoRaWAN reference values: 23-byte payload, CR4/5, 8-symbol preamble.
  CHECK(airtime::loraTimeOnAirUs(23, 7, 125000, 5, 8) == 61696u);
  CHECK(airtime::loraTimeOnAirUs(23, 12, 125000, 5, 8) == 1482752u);
  // This link's largest packet: 218 bytes, 12-symbol preamble.
  CHECK(airtime::loraTimeOnAirUs(218, 5, 250000, 5, 12) == 59680u);
  CHECK(toaBandO(218) == 119360u);
  CHECK(toaBandO(19) < toaBandO(218));
}

void testWarmupBlocksExactlyOneWindowAcrossWrap()
{
  HourGovernor g(kBudgetUs, kDisregardMs);
  const uint32_t start = 0xffffffffu - 5000u;  // millis() wraps during the hour
  g.reset(start, kWindowMs);
  CHECK(g.usedUs() == kBudgetUs);
  CHECK(g.remainingUs() == 0);
  CHECK(g.warmupLeftMs() == kWindowMs);
  CHECK(g.begin(start, 1000, 2000) == Decision::OverBudget);
  CHECK(g.retryAfterMs(2000) == kWindowMs);
  g.advance(start + kWindowMs - 1);
  CHECK(g.warmupLeftMs() == 1);
  CHECK(g.begin(start + kWindowMs - 1, 1000, 2000) == Decision::OverBudget);
  CHECK(g.begin(start + kWindowMs, 1000, 2000) == Decision::Allowed);
  CHECK(g.warmupLeftMs() == 0);
  CHECK(g.usedUs() == 0);
  CHECK(g.refused() == 2);
  CHECK(g.consistent());
}

void testWarmupZeroAndClamp()
{
  HourGovernor g(kBudgetUs, kDisregardMs);
  g.reset(123, 0);
  CHECK(g.usedUs() == 0);
  CHECK(g.warmupLeftMs() == 0);
  CHECK(g.begin(123, 1000, 2000) == Decision::Allowed);
  // A warm-up longer than the ring is clamped to window + one bucket.
  HourGovernor h(kBudgetUs, kDisregardMs);
  h.reset(0, 0xffffffffu);
  CHECK(h.warmupLeftMs() == kWindowMs + kBucketMs);
  CHECK(h.begin(kWindowMs + kBucketMs - 1, 1000, 2000) == Decision::OverBudget);
  CHECK(h.begin(kWindowMs + kBucketMs, 1000, 2000) == Decision::Allowed);
  // A partial warm-up rounds up to whole buckets.
  HourGovernor k(kBudgetUs, kDisregardMs);
  k.reset(0, 15000);
  CHECK(k.warmupLeftMs() == 20000);
  CHECK(k.begin(19999, 1000, 2000) == Decision::OverBudget);
  CHECK(k.begin(20000, 1000, 2000) == Decision::Allowed);
}

void testExactRefusalAtTheBudget()
{
  HourGovernor g(kBudgetUs, kDisregardMs);
  uint32_t now = 1000;
  g.reset(now, 0);
  const uint32_t lease = 100000;
  // Fill to budget - lease with gaps longer than T_disregard.
  for (uint32_t i = 0; i < kBudgetUs / lease - 1; ++i)
  {
    CHECK(transmit(g, now, lease, lease, lease) == Decision::Allowed);
    now += 10;
  }
  CHECK(g.usedUs() == kBudgetUs - lease);
  CHECK(g.remainingUs() == lease);
  CHECK(g.begin(now, lease + 1, lease + 1) == Decision::OverBudget);
  CHECK(g.begin(now, lease, lease) == Decision::Allowed);  // sum + lease == budget
  CHECK(g.remainingUs() == 0);
  CHECK(g.begin(now, 1, 1) == Decision::Busy);
  now += 100;
  g.finish(now, lease);
  CHECK(g.usedUs() == kBudgetUs);
  now += 10;
  CHECK(g.begin(now, 1, 1) == Decision::OverBudget);
  CHECK(g.refused() == 2);
  // Nothing expires within the hour after the first charge.
  CHECK(g.begin(1000 + kWindowMs - 1, 1, 1) == Decision::OverBudget);
  CHECK(g.consistent());
}

void testBucketEdges()
{
  // A charge ending anywhere in a bucket stays counted for at least one
  // window after its end and leaves the ring with that bucket.
  const uint32_t ends[] = {0, 1, 5000, kBucketMs - 1};
  for (uint32_t end : ends)
  {
    HourGovernor g(10000, kDisregardMs);  // 10 ms budget
    g.reset(0, 0);
    CHECK(g.begin(end, 10000, 10000) == Decision::Allowed);
    g.finish(end, 10000);
    CHECK(g.usedUs() == 10000);
    const uint32_t expiry = HourGovernor::kBuckets * kBucketMs;  // 3 610 000 ms
    CHECK(expiry - end >= kWindowMs);
    CHECK(g.retryAfterMs(1) == expiry - end);
    CHECK(g.begin(end + kWindowMs, 1, 1) == Decision::OverBudget);
    CHECK(g.begin(expiry - 1, 1, 1) == Decision::OverBudget);
    CHECK(g.begin(expiry, 1, 1) == Decision::Allowed);
    CHECK(g.consistent());
  }
}

void testDisregardGapIsCharged()
{
  HourGovernor g(kBudgetUs, kDisregardMs);
  g.reset(0, 0);
  CHECK(g.begin(100, 1000, 2000) == Decision::Allowed);
  CHECK(g.finish(101, 1000) == 1000u);
  CHECK(g.begin(104, 1000, 2000) == Decision::Allowed);  // 3 ms gap: one burst
  CHECK(g.finish(105, 1000) == 1000u + 6000u);           // the whole allowance
  CHECK(g.begin(111, 1000, 2000) == Decision::Allowed);  // 6 ms gap: separate
  CHECK(g.finish(112, 1000) == 1000u);
  CHECK(g.begin(117, 1000, 2000) == Decision::Allowed);  // 5 ms: may be one burst
  CHECK(g.finish(118, 1000) == 1000u + 6000u);
  // The gap is part of the reservation: it can cause a refusal.
  HourGovernor h(4000, kDisregardMs);
  h.reset(0, 0);
  CHECK(h.begin(0, 1000, 1000) == Decision::Allowed);
  h.finish(1, 1000);
  CHECK(h.begin(2, 1500, 1500) == Decision::OverBudget);  // 1000 + 1500 + 6000 > 4000
  CHECK(h.begin(7, 1500, 1500) == Decision::Allowed);     // gap 6 ms: not charged
}

void testChargesTheLargerAndCountsOverruns()
{
  HourGovernor g(kBudgetUs, kDisregardMs);
  g.reset(0, 0);
  CHECK(g.begin(0, 5000, 8000) == Decision::Allowed);
  CHECK(g.finish(10, 3000) == 5000u);  // measured below computed: charge computed
  CHECK(g.begin(100, 5000, 8000) == Decision::Allowed);
  CHECK(g.finish(110, 7000) == 7000u);  // measured above computed
  CHECK(g.overruns() == 0);
  CHECK(g.begin(200, 5000, 8000) == Decision::Allowed);
  CHECK(g.finish(210, 9000) == 9000u);  // beyond the lease
  CHECK(g.overruns() == 1);
  CHECK(g.begin(300, 5000, 1000) == Decision::Allowed);  // lease raised to the ToA
  CHECK(g.leaseUs() == 5000u);
  g.finish(310, 5000);
  CHECK(g.totalChargedUs() == 5000u + 7000u + 9000u + 5000u);
  // finish() without begin() still charges what was measured.
  CHECK(g.finish(400, 1234) == 1234u);
  CHECK(g.consistent());
}

void testClockBackwardsStaleAndJumps()
{
  HourGovernor g(10000, kDisregardMs);
  g.reset(1000, 0);
  CHECK(g.begin(1000, 10000, 10000) == Decision::Allowed);
  g.finish(1000, 10000);
  g.advance(500);  // backwards: ignored
  CHECK(g.usedUs() == 10000);
  g.advance(1000 + 0x80000000u);  // 2^31 ms ahead: treated as stale, ignored
  CHECK(g.usedUs() == 10000);
  CHECK(g.begin(1000 + kWindowMs, 1, 1) == Decision::OverBudget);
  g.advance(1000 + 864000000u);  // ten days ahead: everything expired
  CHECK(g.usedUs() == 0);
  CHECK(g.begin(1000 + 864000000u, 1, 1) == Decision::Allowed);
  CHECK(g.consistent());

  // A charge made just before millis() wraps expires on schedule after it.
  HourGovernor w(10000, kDisregardMs);
  const uint32_t start = 0xfffff000u;
  w.reset(start, 0);
  CHECK(w.begin(start, 10000, 10000) == Decision::Allowed);
  w.finish(start, 10000);
  const uint32_t expiry = start + HourGovernor::kBuckets * kBucketMs;  // wraps
  CHECK(expiry < start);
  for (uint32_t t = start; t != expiry - 1; t += 997)
  {
    if (uint32_t(expiry - 1 - t) < 997)
      break;
    w.advance(t);
  }
  CHECK(w.begin(expiry - 1, 1, 1) == Decision::OverBudget);
  CHECK(w.begin(expiry, 1, 1) == Decision::Allowed);
  CHECK(w.consistent());
}

void testRetryAfterIsMinimal()
{
  std::mt19937_64 rng(7);
  for (int round = 0; round < 300; ++round)
  {
    HourGovernor g(kBudgetUs, kDisregardMs);
    uint32_t now = uint32_t(rng());
    g.reset(now, (round % 3 == 0) ? uint32_t(rng() % (kWindowMs + 1)) : 0);
    const int count = int(rng() % 4000);
    for (int i = 0; i < count; ++i)
    {
      now += uint32_t(6 + rng() % 3000);
      const uint32_t toa = toaBandO(19 + uint32_t(rng() % 200));
      transmit(g, now, toa, toa + kGuardUs, toa + uint32_t(rng() % kGuardUs));
    }
    now += 6;  // keep the next request outside T_disregard
    g.advance(now);
    const uint32_t lease = toaBandO(19 + uint32_t(rng() % 200)) + kGuardUs;
    const uint32_t wait = g.retryAfterMs(lease);
    CHECK(wait != HourGovernor::kNever);
    if (wait == 0)
    {
      CHECK(g.begin(now, lease, lease) == Decision::Allowed);
      continue;
    }
    HourGovernor early = g;
    CHECK(early.begin(now + wait - 1, lease, lease) == Decision::OverBudget);
    HourGovernor onTime = g;
    CHECK(onTime.begin(now + wait, lease, lease) == Decision::Allowed);
  }
}


// ---------------------------------------------------------------------------
// Persistent ledger: unit checks
// ---------------------------------------------------------------------------

// Two slots and a log of the operations ("e0", "w1", ...).
struct MemStorage
{
  bool present[2] = {false, false};
  std::vector<uint8_t> bytes[2];
  bool failWrites = false, failErases = false, readError = false;
  int writesLeft = -1;  // >= 0: that many more writes succeed, then they fail
  std::string log;

  StorageRead read(uint8_t slot, uint8_t* data, size_t capacity, size_t* length)
  {
    if (readError)
      return StorageRead::Error;
    if (!present[slot])
      return StorageRead::Absent;
    if (bytes[slot].size() > capacity)
      return StorageRead::Error;
    if (!bytes[slot].empty())
      std::memcpy(data, &bytes[slot][0], bytes[slot].size());
    *length = bytes[slot].size();
    return StorageRead::Present;
  }
  bool write(uint8_t slot, const uint8_t* data, size_t length)
  {
    log += 'w';
    log += char('0' + slot);
    if (failWrites || writesLeft == 0)
      return false;
    if (writesLeft > 0)
      --writesLeft;
    present[slot] = true;
    bytes[slot].assign(data, data + length);
    return true;
  }
  bool erase(uint8_t slot)
  {
    log += 'e';
    log += char('0' + slot);
    if (failErases)
      return false;
    present[slot] = false;
    bytes[slot].clear();
    return true;
  }
  void put(uint8_t slot, const Record& record)
  {
    bytes[slot].assign(PersistentHourGovernor::kRecordBytes, 0);
    PersistentHourGovernor::encode(record, &bytes[slot][0]);
    present[slot] = true;
  }
  Record get(uint8_t slot) const
  {
    Record record = Record();
    CHECK(present[slot] && PersistentHourGovernor::decode(&bytes[slot][0], bytes[slot].size(),
                                                          &record));
    return record;
  }
};

Record blankRecord(uint32_t sequence)
{
  Record r = Record();
  r.version = PersistentHourGovernor::kVersion;
  r.profile = kProfile;
  r.groupBuckets = uint8_t(airtime::kGroupBuckets);
  r.groupCount = uint8_t(PersistentHourGovernor::kGroups);
  r.windowMs = kWindowMs;
  r.bucketMs = kBucketMs;
  r.budgetUs = kBudgetUs;
  r.disregardMs = kDisregardMs;
  r.sequence = sequence;
  r.reservationUs = kReservationUs;
  return r;
}

PersistentHourGovernor* newLedgered(uint32_t budgetUs = kBudgetUs)
{
  return new PersistentHourGovernor(budgetUs, kDisregardMs, kProfile, kReservationUs);
}

uint64_t groupSum(const Record& r)
{
  uint64_t sum = 0;
  for (uint32_t g = 0; g < PersistentHourGovernor::kGroups; ++g)
    sum += r.groups[g];
  return sum;
}

void testCrcAndRecordEncoding()
{
  const uint8_t vector[] = {'1', '2', '3', '4', '5', '6', '7', '8', '9'};
  CHECK(airtime::crc32(vector, sizeof(vector)) == 0xcbf43926u);
  CHECK(PersistentHourGovernor::kGroups == 60);
  CHECK(PersistentHourGovernor::kRecordBytes == 276);
  Record r = blankRecord(7);
  for (uint32_t g = 0; g < PersistentHourGovernor::kGroups; ++g)
    r.groups[g] = g * 1000003u + 1;
  uint8_t data[PersistentHourGovernor::kRecordBytes];
  PersistentHourGovernor::encode(r, data);
  Record back = Record();
  CHECK(PersistentHourGovernor::decode(data, sizeof(data), &back));
  CHECK(std::memcmp(&back, &r, sizeof(r)) == 0);
  // Every changed byte fails the check, and so does any other length.
  int undetected = 0;
  for (size_t i = 0; i < sizeof(data); ++i)
    for (uint8_t mask = 1; mask; mask = uint8_t(mask << 1))
    {
      data[i] ^= mask;
      undetected += PersistentHourGovernor::decode(data, sizeof(data), &back);
      data[i] ^= mask;
    }
  CHECK(undetected == 0);
  CHECK(!PersistentHourGovernor::decode(data, sizeof(data) - 1, &back));
  CHECK(!PersistentHourGovernor::decode(data, sizeof(data) + 1, &back));
  CHECK(PersistentHourGovernor::slotFor(1) == 0 && PersistentHourGovernor::slotFor(2) == 1 &&
        PersistentHourGovernor::slotFor(0xfffffffeu) == 1);
}

LedgerState restoreFrom(MemStorage& storage, PersistentHourGovernor& p, uint32_t nowMs = 5000)
{
  const std::string before = storage.log;
  const LedgerState state = p.restore(storage, nowMs);
  CHECK(storage.log == before);  // restore() never writes
  return state;
}

void testRestoreRules()
{
  const uint32_t gap = kMaxGapUs;
  {
    // No record: the full warm-up.
    MemStorage m;
    std::unique_ptr<PersistentHourGovernor> p(newLedgered());
    CHECK(restoreFrom(m, *p) == LedgerState::None);
    CHECK(p->governor().usedUs() == kBudgetUs);
    CHECK(p->governor().warmupLeftMs() == kWindowMs);
  }
  {
    // A new ledger's pair: sequence 2 wins.
    MemStorage m;
    Record r = blankRecord(2);
    r.groups[3] = 5000;
    m.put(0, blankRecord(1));
    m.put(1, r);
    std::unique_ptr<PersistentHourGovernor> p(newLedgered());
    CHECK(restoreFrom(m, *p) == LedgerState::Restored);
    CHECK(p->governor().usedUs() == 5000u + gap);
    CHECK(p->governor().warmupLeftMs() == 0);
  }
  {
    // Consecutive sequence numbers: the higher one wins, in either slot.
    for (uint32_t newer = 2; newer <= 3; ++newer)
    {
      MemStorage m;
      Record a = blankRecord(newer), b = blankRecord(newer - 1);
      a.groups[0] = 111;
      b.groups[0] = 222;
      m.put(PersistentHourGovernor::slotFor(newer), a);
      m.put(PersistentHourGovernor::slotFor(newer - 1), b);
      std::unique_ptr<PersistentHourGovernor> p(newLedgered());
      CHECK(restoreFrom(m, *p) == LedgerState::Restored);
      CHECK(p->governor().usedUs() == 111u + gap);
    }
  }
  // Every other state warms up.
  struct Case
  {
    const char* what;
    int slot0, slot1;  // sequence, 0: absent
  };
  const Case states[] = {
      {"slot 1 alone", 0, 2},          {"slot 0 alone after sequence 1", 3, 0},
      {"slot 0 alone with sequence 1", 1, 0},
      {"sequence gap", 1, 4},          {"equal sequences", 3, 3},
      {"wrong slot for the sequence", 2, 1}, {"sequence 0", 0, 0},
  };
  for (const Case& c : states)
  {
    MemStorage m;
    if (c.slot0)
      m.put(0, blankRecord(uint32_t(c.slot0)));
    if (c.slot1)
      m.put(1, blankRecord(uint32_t(c.slot1)));
    if (!c.slot0 && !c.slot1)
      m.put(0, blankRecord(0));
    std::unique_ptr<PersistentHourGovernor> p(newLedgered());
    const LedgerState state = restoreFrom(m, *p);
    if (state != LedgerState::Rejected)
      std::fprintf(stderr, "restore accepted: %s\n", c.what);
    CHECK(state == LedgerState::Rejected);
    CHECK(p->governor().warmupLeftMs() == kWindowMs);
  }
  // A record from another image, or a damaged one, warms up even when the
  // other slot holds a good record.
  for (int field = 0; field < 12; ++field)
  {
    MemStorage m;
    Record r = blankRecord(3);
    switch (field)
    {
      case 0: r.profile = 2; break;
      case 1: r.budgetUs = kBudgetUs + 1000000u; break;
      case 2: r.budgetUs = kBudgetUs - 1000000u; break;
      case 3: r.disregardMs = 4; break;
      case 4: r.groupBuckets = 3; break;
      case 5: r.windowMs = 1800000; break;
      case 6: r.bucketMs = 5000; break;
      case 7: r.version = 2; break;
      case 8: r.sequence = 0xffffffffu; break;
      default: break;
    }
    m.put(0, r);
    m.put(1, blankRecord(r.sequence == 0xffffffffu ? 0xfffffffeu : 2));
    if (field == 9)
      m.bytes[0][40] ^= 0x10;  // CRC mismatch
    if (field == 10)
      m.bytes[0].pop_back();  // truncated
    if (field == 11)
      m.bytes[0].resize(PersistentHourGovernor::kRecordBytes + 8);  // larger blob
    std::unique_ptr<PersistentHourGovernor> p(newLedgered());
    const LedgerState state = restoreFrom(m, *p);
    if (state != LedgerState::Rejected)
      std::fprintf(stderr, "restore accepted field case %d\n", field);
    CHECK(state == LedgerState::Rejected);
  }
  {
    // A storage read error warms up.
    MemStorage m;
    m.put(0, blankRecord(1));
    m.put(1, blankRecord(2));
    m.readError = true;
    std::unique_ptr<PersistentHourGovernor> p(newLedgered());
    CHECK(restoreFrom(m, *p) == LedgerState::Rejected);
  }
  {
    // The reservation is not part of compatibility: it is already charged.
    MemStorage m;
    Record r = blankRecord(2);
    r.reservationUs = 3000000;
    r.groups[0] = 3000000;
    m.put(0, blankRecord(1));
    m.put(1, r);
    std::unique_ptr<PersistentHourGovernor> p(newLedgered());
    CHECK(restoreFrom(m, *p) == LedgerState::Restored);
    CHECK(p->governor().usedUs() == 3000000u + gap);
  }
}

void testRestoredChargesNeverLeaveEarlier()
{
  // A charge at any offset and bucket phase leaves the restored ring no
  // earlier than it would have left the original, and at most a group plus
  // a bucket later.
  const uint32_t phases[] = {0, 1, 4999, kBucketMs - 1};
  uint32_t worstExtraMs = 0;
  for (uint32_t k = 0; k < HourGovernor::kBuckets; ++k)
    for (uint32_t phase : phases)
    {
      HourGovernor g(10000, kDisregardMs);
      g.reset(0, 0);
      CHECK(g.begin(phase, 10000, 10000) == Decision::Allowed);
      g.finish(phase, 10000);
      g.advance(phase + k * kBucketMs);
      const uint32_t original = g.retryAfterMs(1);
      uint32_t groups[PersistentHourGovernor::kGroups];
      g.foldIntoGroups(groups, PersistentHourGovernor::kGroups, airtime::kGroupBuckets);
      HourGovernor h(10000, kDisregardMs);
      h.restoreGroups(123456789u, groups, PersistentHourGovernor::kGroups,
                      airtime::kGroupBuckets, 0);
      CHECK(h.consistent() && h.usedUs() == 10000);
      const uint32_t restored = h.retryAfterMs(1);
      CHECK(restored >= original);
      worstExtraMs = std::max(worstExtraMs, restored - original);
    }
  CHECK(worstExtraMs <= (airtime::kGroupBuckets + 1) * kBucketMs);
  // Saturated buckets fold into a saturated group, never into less.
  HourGovernor big(0xffffffffu, kDisregardMs);
  big.reset(0, 0);
  big.finish(0, 0xffffffffu);
  big.advance(kBucketMs);
  big.finish(kBucketMs, 0xffffffffu);
  uint32_t groups[PersistentHourGovernor::kGroups];
  big.foldIntoGroups(groups, PersistentHourGovernor::kGroups, airtime::kGroupBuckets);
  CHECK(groups[0] == HourGovernor::kNever);
}

// Restored from a new ledger's empty pair (sequences 1 and 2): nothing
// charged but the T_disregard allowance. The next record is sequence 3, in
// slot 0.
PersistentHourGovernor* restoredBlank(MemStorage& m, uint32_t nowMs)
{
  m.put(0, blankRecord(1));
  m.put(1, blankRecord(2));
  PersistentHourGovernor* p = newLedgered();
  CHECK(restoreFrom(m, *p, nowMs) == LedgerState::Restored);
  m.log.clear();
  return p;
}

void testWriteAheadReservation()
{
  MemStorage m;
  uint32_t now = 1000;
  std::unique_ptr<PersistentHourGovernor> p(restoredBlank(m, now));
  // The first send after a restore stores a record first.
  const uint32_t toa = toaBandO(218), lease = toa + kGuardUs;
  CHECK(p->begin(m, now, toa, lease) == Decision::Allowed);
  CHECK(m.log == "w0");
  Record r = m.get(0);
  CHECK(r.sequence == 3);
  CHECK(groupSum(r) == kMaxGapUs + kReservationUs);  // the ring plus the reservation
  CHECK(r.groups[0] == kMaxGapUs + kReservationUs);
  now += 200;
  p->finish(now, toa);
  // Further sends store nothing while their leases fit the reservation.
  uint64_t since = toa;
  uint32_t sends = 0;
  while (since + lease <= kReservationUs)
  {
    now += 20;  // beyond T_disregard
    CHECK(p->begin(m, now, toa, lease) == Decision::Allowed);
    now += 200;
    since += p->finish(now, toa);
    ++sends;
  }
  CHECK(m.log == "w0");
  CHECK(sends == (kReservationUs - lease) / toa);
  // The next one does not fit: a new record first, in the other slot.
  now += 20;
  const uint64_t usedBefore = p->governor().usedUs();
  CHECK(p->begin(m, now, toa, lease) == Decision::Allowed);
  CHECK(m.log == "w0w1");
  r = m.get(1);
  CHECK(r.sequence == 4);
  CHECK(groupSum(r) == usedBefore + kReservationUs);
  p->finish(now + 200, toa);
  CHECK(p->writes() == 2 && p->failures() == 0);
  // A T_disregard gap is part of what must fit: after nine 1 s sends one
  // more 1 s lease fits the reservation exactly, but not with a gap charge.
  MemStorage n;
  std::unique_ptr<PersistentHourGovernor> q(restoredBlank(n, 0));
  const uint32_t second = 1000000;
  uint32_t t = 0;
  for (int i = 0; i < 9; ++i)
  {
    if (i)
      t += 20;  // beyond T_disregard
    CHECK(q->begin(n, t, second, second) == Decision::Allowed);
    t += 1000;
    q->finish(t, second);
  }
  CHECK(n.log == "w0");
  PersistentHourGovernor later = *q;
  MemStorage laterStorage = n;
  CHECK(later.begin(laterStorage, t + kDisregardMs + 1, second, second) == Decision::Allowed);
  CHECK(laterStorage.log == "w0");  // 6 ms after: no gap, fits
  CHECK(q->begin(n, t + kDisregardMs, second, second) == Decision::Allowed);
  CHECK(n.log == "w0w1");  // 5 ms after: the gap does not fit, a new record first
}

void testFailedWriteRefusesAndRetriesLater()
{
  MemStorage m;
  uint32_t now = 1000;
  std::unique_ptr<PersistentHourGovernor> p(restoredBlank(m, now));
  const uint32_t toa = toaBandO(100), lease = toa + kGuardUs;
  m.failWrites = true;
  CHECK(p->begin(m, now, toa, lease) == Decision::NotPersisted);
  CHECK(!p->governor().inFlight());
  CHECK(p->governor().refused() == 1 && p->failures() == 1 && p->writes() == 0);
  CHECK(p->governor().usedUs() == kMaxGapUs);  // nothing charged
  CHECK(m.log == "w0");
  CHECK(p->retryAfterMs(now, lease) == PersistentHourGovernor::kRetryMs);
  // No new attempt for kRetryMs.
  m.failWrites = false;
  CHECK(p->begin(m, now + PersistentHourGovernor::kRetryMs - 1, toa, lease) ==
        Decision::NotPersisted);
  CHECK(m.log == "w0");
  CHECK(p->governor().refused() == 2 && p->failures() == 1);
  CHECK(p->retryAfterMs(now + PersistentHourGovernor::kRetryMs - 1, lease) == 1);
  // Then the same sequence number goes to the same slot.
  CHECK(p->begin(m, now + PersistentHourGovernor::kRetryMs, toa, lease) == Decision::Allowed);
  CHECK(m.log == "w0w0");
  CHECK(m.get(0).sequence == 3);
  CHECK(p->writes() == 1 && p->retryAfterMs(now + PersistentHourGovernor::kRetryMs, lease) == 0);
}

void testWarmupThenFirstRecordErasesBothSlots()
{
  MemStorage m;
  m.put(0, blankRecord(5));
  m.put(1, blankRecord(9));  // inconsistent: warm up
  uint32_t now = 0xffffffffu - 1000u;  // millis() wraps during the warm-up
  std::unique_ptr<PersistentHourGovernor> p(newLedgered());
  CHECK(restoreFrom(m, *p, now) == LedgerState::Rejected);
  const uint32_t toa = toaBandO(50), lease = toa + kGuardUs;
  CHECK(p->begin(m, now + kWindowMs - 1, toa, lease) == Decision::OverBudget);
  CHECK(m.log.empty());  // no write during the warm-up
  // A failed erase is retried in full.
  m.failErases = true;
  CHECK(p->begin(m, now + kWindowMs, toa, lease) == Decision::NotPersisted);
  CHECK(m.log == "e0");
  m.failErases = false;
  m.log.clear();
  now += kWindowMs + PersistentHourGovernor::kRetryMs;
  CHECK(p->begin(m, now, toa, lease) == Decision::Allowed);
  CHECK(m.log == "e0e1w0w1");
  CHECK(m.get(0).sequence == 1 && m.get(1).sequence == 2);
  CHECK(p->writes() == 2);
  // A new boot restores it.
  p->finish(now + 100, toa);
  std::unique_ptr<PersistentHourGovernor> q(newLedgered());
  CHECK(restoreFrom(m, *q, 42) == LedgerState::Restored);
  CHECK(q->governor().usedUs() == kReservationUs + kMaxGapUs);
  // With no record at all there is nothing to erase.
  MemStorage empty;
  std::unique_ptr<PersistentHourGovernor> r(newLedgered());
  CHECK(restoreFrom(empty, *r, 0) == LedgerState::None);
  CHECK(r->begin(empty, kWindowMs, toa, lease) == Decision::Allowed);
  CHECK(empty.log == "w0w1" && empty.get(0).sequence == 1 && empty.get(1).sequence == 2);
}

void testNewLedgerNeedsBothSlots()
{
  // The second write of a new ledger fails: the send is refused, the lone
  // record is never restored, and the retry writes sequence 2 alone.
  MemStorage m;
  std::unique_ptr<PersistentHourGovernor> p(newLedgered());
  CHECK(restoreFrom(m, *p, 0) == LedgerState::None);
  const uint32_t toa = toaBandO(50), lease = toa + kGuardUs;
  m.writesLeft = 1;
  CHECK(p->begin(m, kWindowMs, toa, lease) == Decision::NotPersisted);
  CHECK(m.log == "w0w1");
  CHECK(m.present[0] && !m.present[1]);
  {
    std::unique_ptr<PersistentHourGovernor> q(newLedgered());
    CHECK(restoreFrom(m, *q, 0) == LedgerState::Rejected);
  }
  m.writesLeft = -1;
  m.log.clear();
  const uint32_t retry = kWindowMs + PersistentHourGovernor::kRetryMs;
  CHECK(p->begin(m, retry, toa, lease) == Decision::Allowed);
  CHECK(m.log == "w1");
  CHECK(m.get(0).sequence == 1 && m.get(1).sequence == 2);
  CHECK(p->writes() == 2);
  p->finish(retry + 100, toa);
  // The next record overwrites sequence 1.
  CHECK(p->begin(m, retry + 200, kReservationUs - kMaxGapUs, kReservationUs - kMaxGapUs) ==
        Decision::Allowed);
  CHECK(m.log == "w1w0" && m.get(0).sequence == 3);
  // If the newer record of a pair is later lost (NVS reports a damaged entry
  // as missing), the older one alone is not trusted.
  m.present[0] = false;
  std::unique_ptr<PersistentHourGovernor> r(newLedgered());
  CHECK(restoreFrom(m, *r, 0) == LedgerState::Rejected);
}

void testSequenceStartsOverBeforeItRunsOut()
{
  MemStorage m;
  m.put(0, blankRecord(0xfffffffdu));
  m.put(1, blankRecord(0xfffffffeu));
  std::unique_ptr<PersistentHourGovernor> p(newLedgered());
  CHECK(restoreFrom(m, *p) == LedgerState::Restored);
  CHECK(p->begin(m, 6000, 1000, 2000) == Decision::Allowed);
  CHECK(m.log == "e0e1w0w1");
  CHECK(m.get(0).sequence == 1 && m.get(1).sequence == 2);
  std::unique_ptr<PersistentHourGovernor> q(newLedgered());
  CHECK(restoreFrom(m, *q) == LedgerState::Restored);
}

void testRestoreCostsAtMostTheReservation()
{
  // Right after a record, a reset costs the reservation and the T_disregard
  // allowance: the restored ring holds what the old one held plus those.
  std::mt19937_64 rng(11);
  for (int round = 0; round < 50; ++round)
  {
    MemStorage m;
    uint32_t now = uint32_t(rng());
    std::unique_ptr<PersistentHourGovernor> p(restoredBlank(m, now));
    const int sends = int(rng() % 3000);
    for (int i = 0; i < sends; ++i)
    {
      now += uint32_t(6 + rng() % 3000);
      const uint32_t toa = toaBandO(19 + uint32_t(rng() % 200));
      if (p->begin(m, now, toa, toa + kGuardUs) == Decision::Allowed)
      {
        now += 150;
        p->finish(now, toa + uint32_t(rng() % kGuardUs));
      }
    }
    // Force a record now and reset right after it.
    now += 10;
    const uint32_t lease = kReservationUs - kMaxGapUs;
    p->advance(now);
    const uint64_t used = p->governor().usedUs();
    const uint32_t writes = p->writes();
    const Decision d = p->begin(m, now, lease, lease);
    if (d != Decision::Allowed)
      continue;  // no room for such a lease
    CHECK(p->writes() == writes + 1);
    std::unique_ptr<PersistentHourGovernor> q(newLedgered());
    CHECK(restoreFrom(m, *q, uint32_t(rng())) == LedgerState::Restored);
    CHECK(q->governor().usedUs() == used + kReservationUs + kMaxGapUs);
  }
}

void runUnit()
{
  testTimeOnAirReferences();
  testWarmupBlocksExactlyOneWindowAcrossWrap();
  testWarmupZeroAndClamp();
  testExactRefusalAtTheBudget();
  testBucketEdges();
  testDisregardGapIsCharged();
  testChargesTheLargerAndCountsOverruns();
  testClockBackwardsStaleAndJumps();
  testRetryAfterIsMinimal();
  testCrcAndRecordEncoding();
  testRestoreRules();
  testRestoredChargesNeverLeaveEarlier();
  testWriteAheadReservation();
  testFailedWriteRefusesAndRetriesLater();
  testWarmupThenFirstRecordErasesBothSlots();
  testNewLedgerNeedsBothSlots();
  testSequenceStartsOverBeforeItRunsOut();
  testRestoreCostsAtMostTheReservation();
  std::printf("unit: %s\n", failures ? "FAILED" : "ok");
}

// ---------------------------------------------------------------------------
// Exact window check
// ---------------------------------------------------------------------------

struct Interval
{
  uint64_t start, end;  // real microseconds
};

// Largest total on-air time in any closed window of windowUs, after merging
// emissions separated by less than disregardUs into one transmission (the
// gap then counts as transmit time). The window function is piecewise
// linear, so its maximum is at a window that starts at an interval start or
// ends at an interval end.
uint64_t maxWindowUs(std::vector<Interval> raw, uint64_t windowUs, uint64_t disregardUs)
{
  if (raw.empty())
    return 0;
  std::sort(raw.begin(), raw.end(),
            [](const Interval& a, const Interval& b) { return a.start < b.start; });
  std::vector<Interval> m;
  Interval cur = raw[0];
  for (size_t i = 1; i < raw.size(); ++i)
  {
    if (raw[i].start < cur.end + disregardUs)
      cur.end = std::max(cur.end, raw[i].end);
    else
    {
      m.push_back(cur);
      cur = raw[i];
    }
  }
  m.push_back(cur);
  const size_t n = m.size();
  std::vector<uint64_t> prefix(n + 1, 0);
  for (size_t i = 0; i < n; ++i)
    prefix[i + 1] = prefix[i] + (m[i].end - m[i].start);
  uint64_t best = 0;
  size_t j = 0;
  for (size_t i = 0; i < n; ++i)
  {
    const uint64_t s = m[i].start, e = s + windowUs;
    if (j < i)
      j = i;
    while (j < n && m[j].end <= e)
      ++j;
    uint64_t total = prefix[j] - prefix[i];
    if (j < n && m[j].start < e)
      total += e - m[j].start;
    best = std::max(best, total);
  }
  size_t k = 0;
  for (size_t i = 0; i < n; ++i)
  {
    const uint64_t e = m[i].end, s = e > windowUs ? e - windowUs : 0;
    while (k < i && m[k].end <= s)
      ++k;
    uint64_t total = prefix[i + 1] - prefix[k];
    if (m[k].start < s)
      total -= s - m[k].start;
    best = std::max(best, total);
  }
  return best;
}

void testWindowChecker()
{
  const uint64_t H = 1000;
  std::vector<Interval> v;
  v.push_back({0, 100});
  v.push_back({950, 1050});
  CHECK(maxWindowUs(v, H, 0) == 150);  // [0,1000] holds 100 + 50; [50,1050] 50 + 100
  v.push_back({1103, 1110});
  CHECK(maxWindowUs(v, H, 0) == 150);  // [110,1110] holds only 100 + 7
  v.push_back({1110 + 30, 1110 + 80});
  CHECK(maxWindowUs(v, H, 0) == 157);  // [950,1950] holds 100 + 7 + 50
  std::vector<Interval> gap;
  gap.push_back({0, 10});
  gap.push_back({13, 20});
  CHECK(maxWindowUs(gap, H, 5) == 20);  // merged across a 3 us gap
  CHECK(maxWindowUs(gap, H, 3) == 17);  // a gap equal to T_disregard is separate
}

// ---------------------------------------------------------------------------
// Adversarial simulation
// ---------------------------------------------------------------------------

enum Pattern
{
  GREEDY,     // ask again almost immediately, at and just before retryAfter
  BURSTY,     // greedy bursts separated by long silences
  RANDOM,     // exponential inter-arrival times
  EDGES,      // requests on bucket boundaries +/- 1 ms
  UNGOVERNED, // negative control: transmit without asking
  STEADY      // a packet at a fixed average duty cycle, dropped if refused
};

struct Scenario
{
  const char* name;
  Pattern pattern;
  double hours;
  double rebootMeanS;      // 0: no random reboots
  double loopStartH;       // reboot loop from loopStartH to loopEndH
  double loopEndH;
  uint32_t firstWarmupMs;  // warm-up of the first boot (the silent past)
  uint32_t warmupMs;       // warm-up after every later reboot
  uint32_t reactionMaxUs;  // how late a stuck transmission is stopped
  bool expectWithinBudget;
  bool expectFull;         // a greedy client should use nearly all of it
};

struct Clock
{
  uint64_t bootRealUs;
  uint32_t bootMs;
  uint32_t ms(uint64_t realUs) const
  {
    return uint32_t(bootMs + (realUs - bootRealUs) / 1000u);
  }
};

uint64_t uniform(std::mt19937_64& rng, uint64_t lo, uint64_t hi)  // [lo, hi]
{
  return lo + rng() % (hi - lo + 1);
}

bool runScenario(const Scenario& sc, uint64_t seed)
{
  std::mt19937_64 rng(seed);
  const uint64_t endUs = uint64_t(sc.hours * 3600e6);
  // Start one and a half hours before millis() wraps.
  Clock clk = {0, uint32_t(0u - 5400000u + uint32_t(rng() % 600000))};
  HourGovernor g(kBudgetUs, kDisregardMs);
  g.reset(clk.ms(0), sc.firstWarmupMs);
  uint32_t resetMs = clk.ms(0);
  std::exponential_distribution<double> rebootGap(sc.rebootMeanS > 0 ? 1.0 / sc.rebootMeanS
                                                                     : 1.0);
  auto nextRandomReboot = [&](uint64_t now) -> uint64_t {
    return sc.rebootMeanS > 0 ? now + uint64_t(rebootGap(rng) * 1e6) + 1 : ~uint64_t(0);
  };
  uint64_t nextReboot = nextRandomReboot(0);
  // Reboots at loopStart and then every 0.2-20 s until loopEnd; loopEnd ==
  // loopStart gives one reboot.
  const bool hasLoop = sc.loopStartH > 0;
  const uint64_t loopStart = uint64_t(sc.loopStartH * 3600e6);
  const uint64_t loopEnd = uint64_t(sc.loopEndH * 3600e6);
  if (hasLoop)
    nextReboot = std::min(nextReboot, loopStart);
  std::vector<Interval> tx;
  uint64_t t = 0, refused = 0, overrunUs = 0, reboots = 0;
  uint64_t burstEnd = uint64_t(uniform(rng, 1, 900) * 1e6);
  while (t < endUs)
  {
    if (t >= nextReboot)
    {
      ++reboots;
      // millis() restarts; randomise it to cover any phase, including a wrap.
      clk.bootRealUs = t;
      clk.bootMs = (rng() % 2) ? uint32_t(uniform(rng, 0, 3000)) : uint32_t(rng());
      g.reset(clk.ms(t), sc.warmupMs);  // RAM is lost, the counters do not matter
      resetMs = clk.ms(t);
      nextReboot = nextRandomReboot(t);
      if (hasLoop && t >= loopStart && t < loopEnd)
        nextReboot = std::min(nextReboot, t + uniform(rng, 200000, 20000000));
      else if (hasLoop && t < loopStart)
        nextReboot = std::min(nextReboot, loopStart);
    }
    if (sc.pattern == BURSTY && t >= burstEnd)
    {
      t = std::min(t + uniform(rng, 0, 1800) * 1000000u, nextReboot);
      burstEnd = t + uniform(rng, 1, 900) * 1000000u;
      continue;
    }
    const uint32_t airBytes = uint32_t(uniform(rng, 19, 218));
    const uint32_t toa = toaBandO(airBytes);
    const uint32_t lease = toa + kGuardUs;
    const bool allowed =
        sc.pattern == UNGOVERNED || g.begin(clk.ms(t), toa, lease) == Decision::Allowed;
    if (allowed)
    {
      uint64_t dur = toa + uniform(rng, 0, kGuardUs);
      if (rng() % 500 == 0)
      {
        // Stuck: no TX-done interrupt, stopped when the lease expires.
        const uint64_t late = sc.reactionMaxUs ? uniform(rng, 0, sc.reactionMaxUs) : 0;
        dur = lease + late;
        overrunUs = std::max(overrunUs, late);
      }
      const uint64_t txEnd = t + dur;
      tx.push_back({t, txEnd});
      if (nextReboot <= txEnd)
      {
        // The radio finishes the packet; the restarted governor never hears.
        t = nextReboot;
        continue;
      }
      if (sc.pattern != UNGOVERNED)
        g.finish(clk.ms(txEnd), uint32_t(dur));
      t = txEnd;
      switch (sc.pattern)
      {
        case RANDOM:
        {
          std::exponential_distribution<double> gap(1.0 / 150e3);
          t += uint64_t(gap(rng));
          break;
        }
        default:
          t += uniform(rng, 0, 8000);  // often inside T_disregard
      }
      continue;
    }
    ++refused;
    const uint32_t wait = g.retryAfterMs(lease);
    const uint32_t phase = (clk.ms(t) - resetMs) % kBucketMs;
    switch (sc.pattern)
    {
      case RANDOM:
        t += uniform(rng, 0, 10000000);
        break;
      case EDGES:
      {
        // Aim at the next bucket boundary, one millisecond either side.
        const int64_t shift = int64_t(rng() % 3) - 1;
        int64_t ms = int64_t(kBucketMs - phase) + shift;
        if (ms <= 0)
          ms += kBucketMs;
        t += uint64_t(ms) * 1000u;
        break;
      }
      default:
      {
        const uint32_t choice = uint32_t(rng() % 4);
        if (wait == HourGovernor::kNever || choice == 0)
          t += uniform(rng, 1000, 50000);
        else if (choice == 1 && wait > 1)
          t += uint64_t(wait - 1) * 1000u + uniform(rng, 0, 999);
        else
          t += uint64_t(wait) * 1000u + uniform(rng, 0, 999);
      }
    }
    t = std::min(t, nextReboot);  // a long wait must not skip a reboot
    if (!g.consistent())
    {
      std::fprintf(stderr, "%s: governor state inconsistent\n", sc.name);
      ++failures;
      return false;
    }
  }
  const uint64_t maxWindow = maxWindowUs(tx, kWindowUs, uint64_t(kDisregardMs) * 1000u);
  const uint64_t limit = kBudgetUs + overrunUs;
  const bool within = maxWindow <= limit;
  std::printf(
      "sim %-22s seed %2llu: %6zu tx, %7llu refused, %4llu reboots, max window "
      "%.3f s (budget %.0f s, overrun allowance %.3f ms)\n",
      sc.name, (unsigned long long)seed, tx.size(), (unsigned long long)refused,
      (unsigned long long)reboots, maxWindow / 1e6, kBudgetUs / 1e6, overrunUs / 1e3);
  bool ok = within == sc.expectWithinBudget;
  if (sc.expectFull && maxWindow < uint64_t(kBudgetUs) * 95 / 100)
  {
    std::fprintf(stderr, "%s: greedy client used only %.1f s of %.0f s\n", sc.name,
                 maxWindow / 1e6, kBudgetUs / 1e6);
    ok = false;
  }
  if (!ok)
  {
    std::fprintf(stderr, "%s seed %llu: max window %llu us, limit %llu us, expected %s\n",
                 sc.name, (unsigned long long)seed, (unsigned long long)maxWindow,
                 (unsigned long long)limit, sc.expectWithinBudget ? "within" : "over");
    ++failures;
  }
  return ok;
}


// ---------------------------------------------------------------------------
// Persistent ledger: adversarial simulation with power loss
// ---------------------------------------------------------------------------

// Two slots that survive reboots. Any write or erase may fail, or lose power
// before, during or after it. NVS keeps a key's old or new value across a
// power loss; beyondNvs also lets an interrupted write delete or tear the
// record.
struct SimStorage
{
  struct Slot
  {
    bool present;
    std::vector<uint8_t> bytes;
  };
  enum Outcome
  {
    OK,
    FAIL_CLEAN,
    FAIL_LANDED,
    CUT_BEFORE,
    CUT_DURING,
    CUT_AFTER
  };

  explicit SimStorage(std::mt19937_64& r) : rng(&r)
  {
    slot[0].present = slot[1].present = false;
  }

  Slot slot[2];
  std::mt19937_64* rng;
  double failClean = 0, failLanded = 0, cutBefore = 0, cutDuring = 0, cutAfter = 0;
  bool faults = true, faultErases = false, beyondNvs = false;
  bool amnesia = false;  // reads find nothing: the warm-up after every reset
  bool powerLost = false;
  uint64_t nowUs = 0;
  std::vector<uint64_t> stored;  // real times of writes that returned true
  uint64_t attempts = 0, erases = 0, cuts = 0, failed = 0;

  double draw()
  {
    return double((*rng)() >> 11) * (1.0 / 9007199254740992.0);
  }
  Outcome outcome(bool applies)
  {
    if (!faults || !applies)
      return OK;
    double r = draw();
    if ((r -= cutBefore) < 0)
      return CUT_BEFORE;
    if ((r -= cutDuring) < 0)
      return CUT_DURING;
    if ((r -= cutAfter) < 0)
      return CUT_AFTER;
    if ((r -= failClean) < 0)
      return FAIL_CLEAN;
    if ((r -= failLanded) < 0)
      return FAIL_LANDED;
    return OK;
  }
  void clear(uint8_t s)
  {
    slot[s].present = false;
    slot[s].bytes.clear();
  }
  void set(uint8_t s, const std::vector<uint8_t>& bytes)
  {
    slot[s].present = true;
    slot[s].bytes = bytes;
  }
  void tear(uint8_t s, const std::vector<uint8_t>& fresh)
  {
    std::vector<uint8_t> mixed =
        slot[s].present ? slot[s].bytes : std::vector<uint8_t>(fresh.size(), 0xff);
    mixed.resize(fresh.size(), 0xff);
    const size_t k = 1 + size_t((*rng)() % (fresh.size() - 1));
    std::copy(fresh.begin(), fresh.begin() + std::ptrdiff_t(k), mixed.begin());
    set(s, mixed);
  }
  // Damage one slot: a flipped bit, or (as ESP-IDF NVS reports an entry
  // that fails its own CRC) the slot reading as empty.
  void corrupt()
  {
    const uint8_t s = uint8_t((*rng)() % 2);
    if (!slot[s].present || slot[s].bytes.empty())
      return;
    if ((*rng)() % 2)
      clear(s);
    else
      slot[s].bytes[(*rng)() % slot[s].bytes.size()] ^= uint8_t(1u << ((*rng)() % 8));
  }

  StorageRead read(uint8_t s, uint8_t* data, size_t capacity, size_t* length)
  {
    if (amnesia || !slot[s].present)
      return StorageRead::Absent;
    if (slot[s].bytes.size() > capacity)
      return StorageRead::Error;
    if (!slot[s].bytes.empty())
      std::memcpy(data, &slot[s].bytes[0], slot[s].bytes.size());
    *length = slot[s].bytes.size();
    return StorageRead::Present;
  }
  bool write(uint8_t s, const uint8_t* data, size_t length)
  {
    ++attempts;
    const std::vector<uint8_t> fresh(data, data + length);
    switch (outcome(true))
    {
      case CUT_BEFORE:
        return cut();
      case CUT_DURING:
        switch ((*rng)() % (beyondNvs ? 4 : 2))
        {
          case 0:
            break;  // old contents kept
          case 1:
            set(s, fresh);
            break;
          case 2:
            clear(s);
            break;
          default:
            tear(s, fresh);
        }
        return cut();
      case CUT_AFTER:
        set(s, fresh);
        stored.push_back(nowUs);
        cut();
        return true;
      case FAIL_CLEAN:
        ++failed;
        return false;
      case FAIL_LANDED:
        set(s, fresh);
        ++failed;
        return false;
      default:
        set(s, fresh);
        stored.push_back(nowUs);
        return true;
    }
  }
  bool erase(uint8_t s)
  {
    ++erases;
    switch (outcome(faultErases))
    {
      case CUT_BEFORE:
        return cut();
      case CUT_DURING:
        if ((*rng)() % 2)
          clear(s);
        return cut();
      case CUT_AFTER:
        clear(s);
        cut();
        return true;
      case FAIL_CLEAN:
        ++failed;
        return false;
      case FAIL_LANDED:
        clear(s);
        ++failed;
        return false;
      default:
        clear(s);
        return true;
    }
  }
  bool cut()
  {
    powerLost = true;
    ++cuts;
    return false;
  }
};

// Negative control: records lose their reservation on the way in.
struct NoReservationView
{
  SimStorage* base;
  StorageRead read(uint8_t s, uint8_t* data, size_t capacity, size_t* length)
  {
    const StorageRead r = base->read(s, data, capacity, length);
    Record record;
    if (r == StorageRead::Present && PersistentHourGovernor::decode(data, *length, &record))
    {
      record.groups[0] -= std::min(record.groups[0], record.reservationUs);
      PersistentHourGovernor::encode(record, data);
    }
    return r;
  }
  bool write(uint8_t s, const uint8_t* data, size_t length)
  {
    return base->write(s, data, length);
  }
  bool erase(uint8_t s)
  {
    return base->erase(s);
  }
};

enum LedgerMode
{
  LEDGER,                  // the firmware's behaviour
  WARMUP_ONLY,             // comparison: a full warm-up after every reset
  CONTROL_NO_RESERVATION,  // negative control: restore without the reservation
  CONTROL_ELAPSED_OFF      // negative control: assume 50 min passed while off
};
const uint32_t kAssumedOffMs = 3000000;  // 50 min

struct LedgerScenario
{
  const char* name;
  Pattern pattern;
  double hours;
  double rebootMeanS;  // random reboots from rebootsFromH on; 0: none
  double rebootsFromH;
  double loopPeriodS;  // reboot loop from loopStartH to loopEndH; 0: none
  double loopStartH, loopEndH;
  double failClean, failLanded, cutBefore, cutDuring, cutAfter;
  double faultsFromH;  // storage faults from this time on
  bool faultErases, beyondNvs;
  bool tight;  // gaps beyond T_disregard: nothing over-charged, so a greedy
               // client ends within one lease of the budget
  double corruptPerBoot;
  uint32_t budgetsUs[2];  // images alternate at every boot if both are set
  uint32_t reactionMaxUs;
  double duty;  // STEADY
  LedgerMode mode;
  bool expectWithinBudget;
  bool expectFull;
  double maxRefused;  // STEADY: refused share of packets offered after the
                      // first hour; < 0: not checked
};

LedgerScenario ledgerScenario(const char* name, Pattern pattern, double hours)
{
  LedgerScenario s = LedgerScenario();
  s.name = name;
  s.pattern = pattern;
  s.hours = hours;
  s.budgetsUs[0] = kBudgetUs;
  // The first record is stored when the first warm-up ends; a reset before
  // that restarts the warm-up.
  s.rebootsFromH = 1.2;
  s.mode = LEDGER;
  s.expectWithinBudget = true;
  s.maxRefused = -1;
  return s;
}

struct LedgerTx
{
  uint64_t start, end;
  uint32_t budgetUs;  // of the image that allowed it
};

// For every transmission X, the on-air time in [X.start - window, X.end]
// (emissions less than T_disregard apart merged) must fit the budget of the
// image that allowed X plus the overrun allowance: every transmission that
// ends in that span before X starts must be in the ring when X is allowed.
// This implies the window check for every window whose last start is X, and
// holds each image to its own budget across a budget change. Returns the
// largest excess (positive: violation).
int64_t worstExcessUs(const std::vector<LedgerTx>& txs, uint64_t allowanceUs)
{
  if (txs.empty())
    return INT64_MIN;
  std::vector<Interval> raw;
  for (const LedgerTx& x : txs)
    raw.push_back({x.start, x.end});
  std::sort(raw.begin(), raw.end(),
            [](const Interval& a, const Interval& b) { return a.start < b.start; });
  const uint64_t disregardUs = uint64_t(kDisregardMs) * 1000u;
  std::vector<uint64_t> starts, ends;
  Interval cur = raw[0];
  for (size_t i = 1; i < raw.size(); ++i)
  {
    if (raw[i].start < cur.end + disregardUs)
      cur.end = std::max(cur.end, raw[i].end);
    else
    {
      starts.push_back(cur.start);
      ends.push_back(cur.end);
      cur = raw[i];
    }
  }
  starts.push_back(cur.start);
  ends.push_back(cur.end);
  std::vector<uint64_t> prefix(starts.size() + 1, 0);
  for (size_t i = 0; i < starts.size(); ++i)
    prefix[i + 1] = prefix[i] + (ends[i] - starts[i]);
  int64_t worst = INT64_MIN;
  for (const LedgerTx& x : txs)
  {
    const uint64_t a = x.start > kWindowUs ? x.start - kWindowUs : 0, b = x.end;
    const size_t lo = size_t(std::upper_bound(ends.begin(), ends.end(), a) - ends.begin());
    const size_t hiEnd = size_t(std::lower_bound(starts.begin(), starts.end(), b) - starts.begin());
    uint64_t total = 0;
    if (lo < hiEnd)
    {
      const size_t hi = hiEnd - 1;
      total = prefix[hi + 1] - prefix[lo];
      if (starts[lo] < a)
        total -= a - starts[lo];
      if (ends[hi] > b)
        total -= ends[hi] - b;
    }
    worst = std::max(worst, int64_t(total) - int64_t(x.budgetUs) - int64_t(allowanceUs));
  }
  return worst;
}

// Most stored records in any hour of real time.
size_t maxStoredPerHour(const std::vector<uint64_t>& times)
{
  size_t best = 0, j = 0;
  for (size_t i = 0; i < times.size(); ++i)
  {
    while (times[i] - times[j] >= kWindowUs)
      ++j;
    best = std::max(best, i - j + 1);
  }
  return best;
}

// The header's bound on stored records per hour.
size_t storedPerHourBound(uint32_t budgetUs)
{
  return 2 + budgetUs / (kReservationUs - kMaxLeaseUs - kMaxGapUs);
}

bool runLedgerScenario(const LedgerScenario& sc, uint64_t seed)
{
  std::mt19937_64 rng(seed * 1000003u + 17u);
  const uint64_t endUs = uint64_t(sc.hours * 3600e6);
  const uint64_t never = ~uint64_t(0);
  SimStorage storage(rng);
  storage.failClean = sc.failClean;
  storage.failLanded = sc.failLanded;
  storage.cutBefore = sc.cutBefore;
  storage.cutDuring = sc.cutDuring;
  storage.cutAfter = sc.cutAfter;
  storage.faultErases = sc.faultErases;
  storage.beyondNvs = sc.beyondNvs;
  storage.amnesia = sc.mode == WARMUP_ONLY;
  const uint32_t maxBudget = std::max(sc.budgetsUs[0], sc.budgetsUs[1]);

  Clock clk = {0, 0};
  std::unique_ptr<PersistentHourGovernor> dev;
  int image = 0;
  uint64_t boots = 0, restored = 0, warmups = 0, rejected = 0;
  auto boot = [&](uint64_t t) {
    if (boots++ > 0)
    {
      if (sc.budgetsUs[1])
        image ^= 1;
      if (storage.draw() < sc.corruptPerBoot)
        storage.corrupt();
    }
    // millis() restarts; randomise it to cover any phase, including a wrap.
    clk.bootRealUs = t;
    clk.bootMs = (rng() % 2) ? uint32_t(uniform(rng, 0, 3000)) : uint32_t(rng());
    const uint32_t now = clk.ms(t);
    dev.reset(new PersistentHourGovernor(sc.budgetsUs[image], kDisregardMs, kProfile,
                                         kReservationUs));
    LedgerState state;
    if (sc.mode == CONTROL_ELAPSED_OFF)
    {
      state = dev->restore(storage, now - kAssumedOffMs);
      dev->advance(now);
    }
    else if (sc.mode == CONTROL_NO_RESERVATION)
    {
      NoReservationView view = {&storage};
      state = dev->restore(view, now);
    }
    else
      state = dev->restore(storage, now);
    restored += state == LedgerState::Restored;
    warmups += state == LedgerState::None;
    rejected += state == LedgerState::Rejected;
  };

  std::exponential_distribution<double> rebootGap(sc.rebootMeanS > 0 ? 1.0 / sc.rebootMeanS
                                                                     : 1.0);
  auto nextRandom = [&](uint64_t now) -> uint64_t {
    if (sc.rebootMeanS <= 0)
      return never;
    return std::max(now, uint64_t(sc.rebootsFromH * 3600e6)) + uint64_t(rebootGap(rng) * 1e6) + 1;
  };
  const uint64_t loopEnd = uint64_t(sc.loopEndH * 3600e6);
  uint64_t nextLoop = sc.loopPeriodS > 0 ? uint64_t(sc.loopStartH * 3600e6) : never;
  uint64_t randomReboot = nextRandom(0);
  auto nextReboot = [&]() { return std::min(randomReboot, nextLoop); };
  auto rebootAt = [&](uint64_t t) {
    if (t >= randomReboot)
      randomReboot = nextRandom(t);
    while (t >= nextLoop)
    {
      nextLoop += uint64_t(sc.loopPeriodS * 1e6);
      if (nextLoop >= loopEnd)
        nextLoop = never;
    }
    boot(t);
  };

  boot(0);
  std::vector<LedgerTx> tx;
  uint64_t t = 0, refusedBudget = 0, refusedLedger = 0, overrunUs = 0;
  uint64_t offered = 0, dropped = 0, nextOffer = 0;
  uint64_t burstEnd = uint64_t(uniform(rng, 1, 900) * 1e6);
  const uint64_t countFrom = uint64_t(3610e6);  // after the first warm-up
  while (t < endUs)
  {
    if (t >= nextReboot())
    {
      rebootAt(t);
      continue;
    }
    if (sc.pattern == BURSTY && t >= burstEnd)
    {
      t = std::min(t + uniform(rng, 0, 1800) * 1000000u, nextReboot());
      burstEnd = t + uniform(rng, 1, 900) * 1000000u;
      continue;
    }
    if (sc.pattern == STEADY && t < nextOffer)
    {
      t = std::min(nextOffer, nextReboot());
      continue;
    }
    const uint32_t airBytes = uint32_t(sc.pattern == STEADY ? uniform(rng, 40, 200)
                                                            : uniform(rng, 19, 218));
    const uint32_t toa = toaBandO(airBytes);
    const uint32_t lease = toa + kGuardUs;
    if (sc.pattern == STEADY)
    {
      // The next packet at the target duty cycle, whatever happens to this one.
      nextOffer = t + uint64_t(double(toa) / sc.duty * (0.8 + 0.4 * storage.draw()));
      if (t >= countFrom)
        ++offered;
    }
    storage.nowUs = t;
    storage.faults = t >= uint64_t(sc.faultsFromH * 3600e6);
    const uint64_t opsBefore = storage.attempts + storage.erases;
    const Decision d = dev->begin(storage, clk.ms(t), toa, lease);
    if (storage.powerLost)
    {
      // Power lost while storing a record: nothing was transmitted.
      storage.powerLost = false;
      if (sc.pattern == STEADY && t >= countFrom)
        ++dropped;
      rebootAt(t);
      continue;
    }
    if (d == Decision::Allowed)
    {
      // The radio starts after the record is written.
      const bool wrote = storage.attempts + storage.erases > opsBefore;
      const uint64_t start = t + (wrote ? uniform(rng, 1000, 300000) : 0);
      if (start >= nextReboot())
      {
        t = nextReboot();  // reset while writing: nothing transmitted
        if (sc.pattern == STEADY && t >= countFrom)
          ++dropped;
        continue;
      }
      // Measured time: the time-on-air plus start-up and interrupt latency,
      // anywhere within the lease for the adversarial patterns.
      uint64_t dur = toa + uniform(rng, 0, sc.pattern == STEADY ? 5000 : kGuardUs);
      if (sc.reactionMaxUs && rng() % 500 == 0)
      {
        const uint64_t late = uniform(rng, 0, sc.reactionMaxUs);
        dur = lease + late;
        overrunUs = std::max(overrunUs, late);
      }
      if (nextReboot() < start + dur)
      {
        // Reset during the transmission: power loss stops the radio, a
        // processor reset leaves it to finish the packet. Either way it
        // ends within its lease, and the new governor never hears of it.
        tx.push_back({start, start + std::min<uint64_t>(dur, lease), sc.budgetsUs[image]});
        t = nextReboot();
        continue;
      }
      tx.push_back({start, start + dur, sc.budgetsUs[image]});
      dev->finish(clk.ms(start + dur), uint32_t(dur));
      t = start + dur;
      if (sc.pattern == RANDOM)
      {
        std::exponential_distribution<double> gap(1.0 / 150e3);
        t += uint64_t(gap(rng));
      }
      else if (sc.pattern != STEADY)
        t += uniform(rng, sc.tight ? 6000 : 0, 8000);  // often inside T_disregard
      continue;
    }
    if (d == Decision::NotPersisted)
      ++refusedLedger;
    else
      ++refusedBudget;
    if (sc.pattern == STEADY)
    {
      if (t >= countFrom)
        ++dropped;
      continue;
    }
    const uint32_t wait = dev->retryAfterMs(clk.ms(t), lease);
    if (sc.pattern == RANDOM)
      t += uniform(rng, 0, 10000000);
    else if (sc.pattern == EDGES)
    {
      const uint32_t phase = clk.ms(t) % kBucketMs;
      int64_t ms = int64_t(kBucketMs - phase) + int64_t(rng() % 3) - 1;
      if (ms <= 0)
        ms += kBucketMs;
      t += uint64_t(ms) * 1000u;
    }
    else
    {
      const uint32_t choice = uint32_t(rng() % 4);
      if (wait == HourGovernor::kNever || choice == 0)
        t += uniform(rng, 1000, 50000);
      else if (choice == 1 && wait > 1)
        t += uint64_t(wait - 1) * 1000u + uniform(rng, 0, 999);
      else
        t += uint64_t(wait) * 1000u + uniform(rng, 0, 999);
    }
    t = std::min(t, nextReboot());
    if (!dev->governor().consistent())
    {
      std::fprintf(stderr, "%s: governor state inconsistent\n", sc.name);
      ++failures;
      return false;
    }
  }

  std::vector<Interval> raw;
  for (const LedgerTx& x : tx)
    raw.push_back({x.start, x.end});
  const uint64_t maxWindow = maxWindowUs(raw, kWindowUs, uint64_t(kDisregardMs) * 1000u);
  const int64_t excess = worstExcessUs(tx, overrunUs);
  const bool within = excess <= 0 && maxWindow <= maxBudget + overrunUs;
  const size_t perHour = maxStoredPerHour(storage.stored);
  const size_t bound = storedPerHourBound(maxBudget);
  const double refusedShare = offered ? double(dropped) / double(offered) : 0.0;
  std::printf(
      "sim %-28s seed %2llu: %6zu tx, %6llu refused (%llu without a record), %5llu boots "
      "(%llu restored, %llu none, %llu rejected), %4zu records (most %2zu/h, bound %zu), "
      "%4llu writes failed, %4llu cuts, max window %.3f s, worst margin %+.3f s",
      sc.name, (unsigned long long)seed, tx.size(),
      (unsigned long long)(refusedBudget + refusedLedger), (unsigned long long)refusedLedger,
      (unsigned long long)boots,
      (unsigned long long)restored, (unsigned long long)warmups, (unsigned long long)rejected,
      storage.stored.size(), perHour, bound, (unsigned long long)storage.failed,
      (unsigned long long)storage.cuts, maxWindow / 1e6, tx.empty() ? 0.0 : -excess / 1e6);
  if (sc.pattern == STEADY)
    std::printf(", %.2f %% of %llu packets refused", 100.0 * refusedShare,
                (unsigned long long)offered);
  std::printf("\n");
  bool ok = within == sc.expectWithinBudget;
  if (tx.empty())
  {
    std::fprintf(stderr, "%s seed %llu: nothing transmitted\n", sc.name, (unsigned long long)seed);
    ok = false;
  }
  if (!ok)
    std::fprintf(stderr, "%s seed %llu: max window %llu us, worst excess %lld us, expected %s\n",
                 sc.name, (unsigned long long)seed, (unsigned long long)maxWindow,
                 (long long)excess, sc.expectWithinBudget ? "within" : "over");
  if (sc.expectWithinBudget && perHour > bound)
  {
    std::fprintf(stderr, "%s seed %llu: %zu records in one hour, bound %zu\n", sc.name,
                 (unsigned long long)seed, perHour, bound);
    ok = false;
  }
  if (sc.expectFull && maxWindow < uint64_t(maxBudget) * 95 / 100)
  {
    std::fprintf(stderr, "%s: greedy client used only %.1f s of %.0f s\n", sc.name,
                 maxWindow / 1e6, maxBudget / 1e6);
    ok = false;
  }
  if (sc.maxRefused >= 0 && refusedShare > sc.maxRefused)
  {
    std::fprintf(stderr, "%s seed %llu: %.2f %% refused, expected at most %.2f %%\n", sc.name,
                 (unsigned long long)seed, 100.0 * refusedShare, 100.0 * sc.maxRefused);
    ok = false;
  }
  if (!ok)
    ++failures;
  return ok;
}

void runLedgerSim(int seeds)
{
  std::vector<LedgerScenario> list;
  LedgerScenario s = ledgerScenario("ledger-greedy", GREEDY, 6);
  s.expectFull = true;
  list.push_back(s);
  s = ledgerScenario("ledger-greedy-random-reboots", GREEDY, 10);
  s.rebootMeanS = 700;
  list.push_back(s);
  s = ledgerScenario("ledger-greedy-overrun", GREEDY, 8);
  s.rebootMeanS = 1500;
  s.reactionMaxUs = 2000;
  list.push_back(s);
  s = ledgerScenario("ledger-bursty-faults", BURSTY, 24);
  s.rebootMeanS = 2400;
  s.failClean = s.failLanded = s.cutBefore = s.cutDuring = s.cutAfter = 0.03;
  s.faultErases = true;
  s.corruptPerBoot = 0.05;
  list.push_back(s);
  s = ledgerScenario("ledger-random", RANDOM, 8);
  s.rebootMeanS = 1200;
  list.push_back(s);
  s = ledgerScenario("ledger-edges", EDGES, 6);
  s.rebootMeanS = 800;
  list.push_back(s);
  s = ledgerScenario("ledger-cut-before-write", GREEDY, 12);
  s.cutBefore = 0.3;
  list.push_back(s);
  s = ledgerScenario("ledger-cut-during-write", GREEDY, 12);
  s.cutDuring = 0.3;
  s.faultErases = true;
  list.push_back(s);
  s = ledgerScenario("ledger-cut-after-write", GREEDY, 12);
  s.cutAfter = 0.3;
  s.faultErases = true;
  list.push_back(s);
  s = ledgerScenario("ledger-torn-writes", GREEDY, 24);
  s.cutDuring = 0.2;
  s.beyondNvs = true;
  s.faultErases = true;
  list.push_back(s);
  s = ledgerScenario("ledger-write-failures", GREEDY, 8);
  s.rebootMeanS = 1200;
  s.failClean = s.failLanded = 0.15;
  s.faultErases = true;
  list.push_back(s);
  s = ledgerScenario("ledger-corrupt-records", GREEDY, 24);
  s.rebootMeanS = 2400;
  s.corruptPerBoot = 0.15;
  list.push_back(s);
  s = ledgerScenario("ledger-tight-reboots", GREEDY, 12);
  s.tight = true;
  s.rebootMeanS = 300;
  list.push_back(s);
  s = ledgerScenario("ledger-tight-write-failures", GREEDY, 12);
  s.tight = true;
  s.rebootMeanS = 300;
  s.failClean = 0.3;
  s.failLanded = 0.1;
  list.push_back(s);
  s = ledgerScenario("ledger-tight-cuts", GREEDY, 12);
  s.tight = true;
  s.cutBefore = s.cutAfter = 0.15;
  list.push_back(s);
  s = ledgerScenario("ledger-budget-change", GREEDY, 12);
  s.rebootMeanS = 1500;
  s.budgetsUs[0] = 360000000u;
  s.budgetsUs[1] = 200000000u;
  list.push_back(s);
  // Reboot loops at periods around the bucket, group, record and window
  // lengths.
  static const char* const loopNames[] = {
      "ledger-loop-0.3s", "ledger-loop-3s",    "ledger-loop-10s",   "ledger-loop-59s",
      "ledger-loop-61s",  "ledger-loop-307s",  "ledger-loop-1799s", "ledger-loop-3599s",
      "ledger-loop-3601s"};
  const double loopPeriods[] = {0.3, 3, 10, 59, 61, 307, 1799, 3599, 3601};
  for (size_t i = 0; i < sizeof(loopPeriods) / sizeof(loopPeriods[0]); ++i)
  {
    s = ledgerScenario(loopNames[i], GREEDY, 5);
    s.loopPeriodS = loopPeriods[i];
    s.loopStartH = 1.1;
    s.loopEndH = loopPeriods[i] < 1 ? 2.0 : 3.0;
    list.push_back(s);
  }
  // The same with a steady sender, whose records are rarely full.
  static const char* const steadyLoopNames[] = {"ledger-loop-steady-3s", "ledger-loop-steady-61s",
                                                "ledger-loop-steady-307s",
                                                "ledger-loop-steady-1799s"};
  const double steadyLoopPeriods[] = {3, 61, 307, 1799};
  for (size_t i = 0; i < sizeof(steadyLoopPeriods) / sizeof(steadyLoopPeriods[0]); ++i)
  {
    s = ledgerScenario(steadyLoopNames[i], STEADY, 6);
    s.duty = 0.084;
    s.loopPeriodS = steadyLoopPeriods[i];
    s.loopStartH = 1.2;
    s.loopEndH = 4.0;
    list.push_back(s);
  }
  // The band O RTCM lane (about 8.4 % duty) and a robot's light uplink (4 %),
  // with a reset every 3 h on average, and the RTCM lane with one every
  // 30 min; for comparison, the same with a full warm-up after every reset.
  s = ledgerScenario("ledger-steady-rtcm", STEADY, 24);
  s.rebootMeanS = 10800;
  s.duty = 0.084;
  s.maxRefused = 0.03;
  list.push_back(s);
  s = ledgerScenario("ledger-steady-rtcm-30min", STEADY, 24);
  s.rebootMeanS = 1800;
  s.duty = 0.084;
  s.maxRefused = 0.15;
  list.push_back(s);
  s = ledgerScenario("ledger-light-uplink", STEADY, 24);
  s.rebootMeanS = 10800;
  s.duty = 0.04;
  s.maxRefused = 0.001;
  list.push_back(s);
  s = ledgerScenario("warmup-only-steady-rtcm", STEADY, 24);
  s.rebootMeanS = 10800;
  s.duty = 0.084;
  s.mode = WARMUP_ONLY;
  list.push_back(s);
  s = ledgerScenario("warmup-only-steady-rtcm-30min", STEADY, 24);
  s.rebootMeanS = 1800;
  s.duty = 0.084;
  s.mode = WARMUP_ONLY;
  list.push_back(s);
  // Negative controls: the checks must catch these.
  // Power is lost right before many records. A cut before the first record
  // of a burst restores a stale record and blocks for most of an hour, so
  // run long enough for cuts inside bursts.
  s = ledgerScenario("control-no-reservation", GREEDY, 12);
  s.cutBefore = 0.3;
  s.faultsFromH = 1.1;
  s.mode = CONTROL_NO_RESERVATION;
  s.expectWithinBudget = false;
  list.push_back(s);
  s = ledgerScenario("control-elapsed-off-time", GREEDY, 4);
  s.loopPeriodS = 600;
  s.loopStartH = 1.5;
  s.loopEndH = 4;
  s.mode = CONTROL_ELAPSED_OFF;
  s.expectWithinBudget = false;
  list.push_back(s);
  for (const LedgerScenario& sc : list)
    for (int seed = 1; seed <= seeds; ++seed)
      runLedgerScenario(sc, uint64_t(seed));
}

void runSim(int seeds)
{
  testWindowChecker();
  const uint32_t full = kWindowMs;
  const Scenario scenarios[] = {
      // name, pattern, hours, reboot mean s, loop start h, loop end h,
      // first warm-up, warm-up, reaction, within budget, full use
      {"greedy", GREEDY, 6, 0, 0, 0, 0, full, 0, true, true},
      {"greedy-overrun", GREEDY, 6, 0, 0, 0, 0, full, 2000, true, true},
      {"bursty", BURSTY, 12, 0, 0, 0, 0, full, 0, true, false},
      {"random", RANDOM, 8, 0, 0, 0, 0, full, 0, true, false},
      {"edges", EDGES, 6, 0, 0, 0, 0, full, 0, true, false},
      {"greedy-random-reboots", GREEDY, 12, 1500, 0, 0, 0, full, 0, true, false},
      {"greedy-reboot-loop", GREEDY, 7, 0, 2, 4, 0, full, 0, true, false},
      {"bursty-reboots", BURSTY, 12, 900, 5, 6, 0, full, 0, true, false},
      {"warm-from-boot", GREEDY, 4, 0, 0, 0, full, full, 0, true, false},
      // Negative controls: the checker must catch these.
      {"control-no-governor", UNGOVERNED, 2, 0, 0, 0, 0, full, 0, false, false},
      // One reboot just after the greedy client spent its budget (it does so
      // in the first minutes of each hour); a 30 min warm-up then lets a
      // second budget into the same hour.
      {"control-short-warmup", GREEDY, 3, 0, 1.12, 1.12, 0, full / 2, 0, false, false},
  };
  for (const Scenario& sc : scenarios)
  {
    const int runs = (sc.pattern == UNGOVERNED || sc.warmupMs < full) ? 1 : seeds;
    for (int seed = 1; seed <= runs; ++seed)
      runScenario(sc, uint64_t(seed));
  }
  runLedgerSim(seeds);
  std::printf("sim: %s\n", failures ? "FAILED" : "ok");
}

void printTimeOnAir()
{
  const uint8_t sfs[] = {5, 6, 7, 9, 12};
  const uint32_t bandwidths[] = {125000, 250000, 500000};
  const uint32_t lengths[] = {0, 1, 19, 23, 51, 52, 100, 200, 218, 255};
  for (uint8_t sf : sfs)
    for (uint32_t bw : bandwidths)
      for (uint8_t cr = 5; cr <= 8; cr += 3)
        for (uint32_t len : lengths)
          std::printf("toa %u %u %u %u %u %u\n", unsigned(sf), unsigned(bw), unsigned(cr), 12u,
                      unsigned(len), unsigned(airtime::loraTimeOnAirUs(len, sf, bw, cr, 12)));
}

}  // namespace

int main(int argc, char** argv)
{
  const std::string mode = argc > 1 ? argv[1] : "all";
  const int seeds = argc > 2 ? std::atoi(argv[2]) : 4;
  if (mode == "toa")
  {
    printTimeOnAir();
    return 0;
  }
  if (mode == "unit" || mode == "all")
    runUnit();
  if (mode == "sim" || mode == "all")
    runSim(seeds > 0 ? seeds : 1);
  if (mode != "unit" && mode != "sim" && mode != "all")
  {
    std::fprintf(stderr, "usage: %s [toa|unit|sim [seeds]]\n", argv[0]);
    return 2;
  }
  return failures ? 1 : 0;
}
