// Airtime governor for duty-cycle-limited bands.
//
// Header-only and hardware-independent: the modem firmware and the host-side
// test program (host_test/airtime_governor_test.cpp, run by
// tools/lora_usb/test_airtime_governor.py) compile the same code. It must stay
// C++11, because the ESP32 Arduino core builds with -std=gnu++11.
//
// What it guarantees
// ------------------
// The cumulative on-air time in any window of WindowMs never exceeds the
// budget, provided that
//   1. every transmission calls begin() first and only transmits when begin()
//      returns Decision::Allowed;
//   2. the caller stops a transmission that is still running when its lease
//      (the leaseUs passed to begin()) expires, and then calls finish();
//   3. finish() receives the measured time from just before the transmission
//      was started to just after it was seen complete.
// The measured charge can exceed the lease by the caller's reaction time
// (one firmware main-loop pass); that overrun is recorded, counted in
// overruns() and charged in full, so later decisions account for it.
//
// How
// ---
// Time is split into buckets of BucketMs. The ring holds the current bucket
// and the WindowMs / BucketMs buckets before it, which together cover at
// least the last WindowMs. A finished transmission is charged to the bucket
// that is current when finish() runs, that is to its end time. begin()
// allows a transmission only if every charge in the ring plus the new
// reservation fits the budget. For any window, take the last transmission
// that starts in it: every earlier transmission in the window ended inside
// the window, so its charge was still in the ring when the last one was
// allowed. The window total is therefore at most the budget.
//
// What counts as on-air time
// --------------------------
// Each transmission is charged max(measured, computed time-on-air). When
// begin() runs at most DisregardMs after the end of the previous
// transmission, DisregardMs + 1 ms is charged as well: EN 300 220-2 counts
// emissions separated by less than T_disregard (declared by the equipment, at
// most 5 ms) as one transmission. The full allowance is charged because the
// radio starts some time after begin(), so the true gap is not known there;
// whatever it is, it is either beyond T_disregard or within the allowance.
//
// Clock
// -----
// advance() takes a 32-bit millisecond clock such as Arduino millis() and
// survives its wrap. A reading that appears to go backwards (or a gap of
// 2^31 ms or more since the previous call) counts as no elapsed time, which
// only makes the governor more conservative. Call advance() often (the
// firmware calls it on every main-loop pass).
//
// Reset
// -----
// reset(now, warmupMs) assumes the whole budget was used just before the
// reset, placed so that it expires warmupMs (rounded up to whole buckets)
// after the reset. With warmupMs = WindowMs nothing is transmitted for the
// first window after a reset. That is the only choice that holds for any
// reset pattern without persistent state: if the last run used its budget
// just before a reset, any shorter warm-up would let two budgets fall into
// one window, and a reboot loop could repeat that.
//
// Persistent ledger
// -----------------
// PersistentGovernor wraps a Governor and keeps a write-ahead ledger in
// storage the caller provides (the firmware uses NVS), so that a reset costs
// at most the reservation below instead of a full window. It keeps the
// guarantee above under any pattern of resets and power loss, provided that
//   4. a transmission in flight at a reset ends within its lease: power loss
//      stops the radio, and after a processor-only reset the radio finishes
//      the packet, which takes its computed time-on-air;
//   5. the storage keeps every record whose write() returned true, and a
//      write() or erase() interrupted by power loss leaves that slot with
//      its old contents, its new contents, nothing, or contents that fail
//      the record check; it never changes the other slot. A slot whose
//      contents are damaged later may read as holding nothing (ESP-IDF NVS
//      reports an entry that fails its own CRC as not found);
//   6. every firmware that transmits in this band from the device keeps this
//      ledger in the same storage. A record says nothing about what another
//      image sent: after any other band O firmware (an earlier build without
//      the ledger, or another project), the storage must be erased, or an
//      hour must pass, before this image runs.
//
// A record holds the ring folded into groups of GroupBuckets buckets plus a
// reservation of reservationUs charged to the newest group. begin() allows a
// transmission only if the charges finished since the last stored record,
// plus the new lease and T_disregard gap, fit the reservation; otherwise it
// stores a new record first and refuses (Decision::NotPersisted) if that
// fails. After a reset, the first transmission also needs a new record.
//
// restore() rebuilds the ring from the newest record as if no time had
// passed since it was stored: the current bucket starts at the restore, and
// each group is charged to its newest bucket. Every charge is therefore
// placed in a bucket no older than the one it was in, shifted by the real
// time since the record (at least zero), so nothing leaves the ring earlier
// than it would have without the reset. The reservation lands in the current
// bucket, newer than every transmission since the record, and covers them:
// they were allowed only while they fitted it, including the one in flight
// at the reset (assumption 4). restore() also charges DisregardMs + 1 ms, in
// case the first transmission after the reset follows the last one before it
// by less than T_disregard. The window argument above then holds across the
// reset: every transmission that ends in a window before its last start is
// in the ring at that start, either directly or through a record and its
// reservation.
//
// Records alternate between two slots. Sequence number n goes to slot
// (n - 1) % 2, and a failed write is retried into the same slot with the same
// number, so the slot holding the newest stored record is never written
// until a newer one has been stored. A new ledger (first record after a
// warm-up, or after the sequence numbers run out) stores the same snapshot
// as sequence 1 in slot 0 and then as sequence 2 in slot 1, and allows no
// transmission until both are stored; if the second write fails, the retry
// writes sequence 2 alone, from a newer snapshot. restore() therefore
// accepts exactly two states: no record (first boot, erased storage: full
// warm-up), or both slots holding consecutive sequence numbers (the higher
// wins). Any other state, including one slot alone, means the full warm-up:
// a lone record may be the older of two whose newer one was lost
// (assumption 5). So does a record that fails its CRC, or one of another
// layout, budget, window, bucket, T_disregard or radio profile; the first
// record stored after such a rejection is preceded by erasing both slots, so
// no leftover record can later pair with the new sequence numbers. A
// restored record may also be one whose write() reported failure but landed:
// it is newer than the last stored one, and the transmissions after it
// fitted the older record's reservation.
//
// Each stored record adds at least reservationUs minus the longest lease and
// T_disregard gap ((DisregardMs + 1) ms) to the ring, spent by transmissions
// or restored as a charge after a reset, and the ring holds at most the
// budget when a record is stored; a new ledger's pair adds one reservation.
// In any hour there are therefore at most
//   2 + budget / (reservationUs - longest lease - (DisregardMs + 1) ms)
// stored records, whatever the reset pattern: a reboot loop can waste budget
// but can neither exceed it nor store records faster. After a failed write,
// no new record is attempted for kRetryMs; a reset clears that pause, so
// storage that keeps failing sees at most one attempt per boot beyond it.
#pragma once

#include <stddef.h>
#include <stdint.h>

namespace airtime
{

// SX126x LoRa time-on-air (Semtech SX1261/2 datasheet rev 2.1, section 6.1.4)
// for an explicit header with the PHY CRC on, rounded up to whole
// microseconds. Low data rate optimisation is assumed on for symbols of
// 16 ms or longer, as RadioLib enables it. Mirrors tools/lora_usb/airtime.py.
inline uint32_t loraTimeOnAirUs(uint32_t payloadBytes, uint8_t spreadingFactor,
                                uint32_t bandwidthHz, uint8_t codingRateDenominator,
                                uint16_t preambleSymbols)
{
  const uint64_t chips = uint64_t(1) << spreadingFactor;
  const bool ldro = chips * 1000u >= uint64_t(bandwidthHz) * 16u;
  const int64_t sf = spreadingFactor;
  int64_t numerator = 8 * int64_t(payloadBytes) + 16 - 4 * sf + 20;
  int64_t denominator = 4 * sf;
  // Fixed part (preamble + 6.25 or 4.25 + 8 symbols) times four.
  uint64_t fixedX4 = (uint64_t(preambleSymbols) + 8) * 4 + 25;
  if (spreadingFactor > 6)
  {
    numerator += 8;
    fixedX4 = (uint64_t(preambleSymbols) + 8) * 4 + 17;
    if (ldro)
      denominator = 4 * (sf - 2);
  }
  if (numerator < 0)
    numerator = 0;
  const uint64_t payloadSymbols =
      uint64_t((numerator + denominator - 1) / denominator) * codingRateDenominator;
  const uint64_t symbolsX4 = fixedX4 + payloadSymbols * 4;
  const uint64_t num = symbolsX4 * chips * 1000000u;
  const uint64_t den = uint64_t(bandwidthHz) * 4u;
  return uint32_t((num + den - 1) / den);
}

enum class Decision : uint8_t
{
  Allowed = 0,
  OverBudget = 1,
  Busy = 2,
  // PersistentGovernor only: the record that must precede this transmission
  // could not be stored, so nothing may be transmitted.
  NotPersisted = 3
};

template <uint32_t WindowMs, uint32_t BucketMs>
class Governor
{
public:
  static_assert(BucketMs > 0 && WindowMs % BucketMs == 0,
                "the window must be a whole number of buckets");
  static_assert(WindowMs < 0x80000000u, "the window must be shorter than 2^31 ms");
  static_assert(WindowMs / BucketMs >= 1 && WindowMs / BucketMs < 65535u,
                "unsupported bucket count");

  // The current bucket plus one full window of earlier buckets.
  static const uint32_t kBuckets = WindowMs / BucketMs + 1;
  static const uint32_t kNever = 0xffffffffu;
  static const uint32_t kWindowMs = WindowMs;
  static const uint32_t kBucketMs = BucketMs;

  Governor(uint32_t budgetUs, uint32_t disregardMs)
      : budgetUs_(budgetUs), disregardMs_(disregardMs)
  {
    reset(0, WindowMs);
  }

  // Forget all history and assume the budget was used just before nowMs, so
  // that nothing may start for warmupMs (rounded up to whole buckets, at most
  // one window plus one bucket).
  void reset(uint32_t nowMs, uint32_t warmupMs)
  {
    for (uint32_t i = 0; i < kBuckets; ++i)
      buckets_[i] = 0;
    head_ = 0;
    sumUs_ = 0;
    lastMs_ = nowMs;
    intoBucketMs_ = 0;
    inFlight_ = false;
    leaseUs_ = timeOnAirUs_ = gapUs_ = 0;
    haveLastEnd_ = false;
    lastEndMs_ = 0;
    warmupLeftMs_ = 0;
    if (warmupMs > WindowMs + BucketMs)
      warmupMs = WindowMs + BucketMs;
    const uint32_t rotations = (warmupMs + BucketMs - 1) / BucketMs;
    if (rotations > 0)
    {
      // The bucket at offset k behind the current one leaves the ring after
      // kBuckets - k rotations; the first rotation is BucketMs away.
      const uint32_t offset = kBuckets - rotations;
      add(slot(offset), budgetUs_);
      warmupLeftMs_ = rotations * BucketMs;
    }
  }

  void advance(uint32_t nowMs)
  {
    const uint32_t delta = nowMs - lastMs_;
    if (delta >= 0x80000000u)
      return;  // backwards or stale: count no time
    lastMs_ = nowMs;
    warmupLeftMs_ = warmupLeftMs_ > delta ? warmupLeftMs_ - delta : 0;
    const uint32_t total = intoBucketMs_ + delta;  // < BucketMs + 2^31
    uint32_t steps = total / BucketMs;
    intoBucketMs_ = total % BucketMs;
    if (steps >= kBuckets)
    {
      for (uint32_t i = 0; i < kBuckets; ++i)
        buckets_[i] = 0;
      sumUs_ = 0;
      return;
    }
    while (steps--)
    {
      head_ = (head_ + 1) % kBuckets;
      sumUs_ -= buckets_[head_];
      buckets_[head_] = 0;
    }
  }

  // Ask to start a transmission whose computed time-on-air is timeOnAirUs.
  // The caller must stop it at leaseUs after the start (leaseUs below
  // timeOnAirUs is raised to it). Refusals are counted.
  Decision begin(uint32_t nowMs, uint32_t timeOnAirUs, uint32_t leaseUs)
  {
    advance(nowMs);
    if (inFlight_)
      return Decision::Busy;
    if (leaseUs < timeOnAirUs)
      leaseUs = timeOnAirUs;
    uint32_t gapUs = 0;
    if (haveLastEnd_)
    {
      // The radio starts after begin(), so charge the whole allowance (see
      // "What counts as on-air time").
      if (lastMs_ - lastEndMs_ <= disregardMs_)
        gapUs = (disregardMs_ + 1) * 1000u;
    }
    if (sumUs_ + leaseUs + gapUs > budgetUs_)
    {
      ++refused_;
      return Decision::OverBudget;
    }
    inFlight_ = true;
    leaseUs_ = leaseUs;
    timeOnAirUs_ = timeOnAirUs;
    gapUs_ = gapUs;
    return Decision::Allowed;
  }

  // Record the end of the transmission allowed by the last begin(). Returns
  // the charge in microseconds.
  uint32_t finish(uint32_t nowMs, uint32_t measuredUs)
  {
    advance(nowMs);
    uint32_t onAir = measuredUs > timeOnAirUs_ ? measuredUs : timeOnAirUs_;
    if (inFlight_ && onAir > leaseUs_)
      ++overruns_;
    const uint64_t charge = uint64_t(onAir) + gapUs_;
    const uint32_t added = add(head_, charge > kNever ? kNever : uint32_t(charge));
    totalChargedUs_ += added;
    inFlight_ = false;
    leaseUs_ = timeOnAirUs_ = gapUs_ = 0;
    haveLastEnd_ = true;
    lastEndMs_ = lastMs_;
    return added;
  }

  // Milliseconds until a transmission with this lease would fit, assuming no
  // new charges and no T_disregard gap; 0 if it fits now, kNever if it never
  // can.
  uint32_t retryAfterMs(uint32_t leaseUs) const
  {
    if (leaseUs > budgetUs_)
      return kNever;
    const uint64_t pending = inFlight_ ? uint64_t(leaseUs_) + gapUs_ : 0;
    if (sumUs_ + pending + leaseUs <= budgetUs_)
      return 0;
    uint64_t freed = 0;
    for (uint32_t k = kBuckets; k-- > 0;)
    {
      freed += buckets_[slot(k)];
      if (sumUs_ - freed + pending + leaseUs <= budgetUs_)
        return (BucketMs - intoBucketMs_) + (kBuckets - 1 - k) * BucketMs;
    }
    return kNever;  // only the in-flight reservation is left, retry later
  }

  // Charges currently counted against new transmissions, including the
  // warm-up assumption.
  uint64_t usedUs() const
  {
    return sumUs_;
  }
  uint64_t remainingUs() const
  {
    const uint64_t pending = inFlight_ ? uint64_t(leaseUs_) + gapUs_ : 0;
    return sumUs_ + pending >= budgetUs_ ? 0 : budgetUs_ - sumUs_ - pending;
  }
  uint32_t budgetUs() const
  {
    return budgetUs_;
  }
  uint32_t warmupLeftMs() const
  {
    return warmupLeftMs_;
  }
  uint32_t refused() const
  {
    return refused_;
  }
  uint32_t overruns() const
  {
    return overruns_;
  }
  uint64_t totalChargedUs() const
  {
    return totalChargedUs_;
  }
  bool inFlight() const
  {
    return inFlight_;
  }
  uint32_t leaseUs() const
  {
    return leaseUs_;
  }

  uint32_t gapUs() const
  {
    return gapUs_;
  }
  uint32_t disregardMs() const
  {
    return disregardMs_;
  }

  // Withdraw the transmission allowed by the last begin() before it starts.
  // Nothing is charged; it counts as refused.
  void cancel()
  {
    if (!inFlight_)
      return;
    inFlight_ = false;
    leaseUs_ = timeOnAirUs_ = gapUs_ = 0;
    ++refused_;
  }

  // Sum the ring into groups: group g holds the buckets g * groupBuckets to
  // g * groupBuckets + groupBuckets - 1 behind the current one, and the last
  // group also every older bucket. Sums saturate at kNever, far above any
  // budget, so a saturated group still blocks every transmission until it
  // expires.
  void foldIntoGroups(uint32_t* groups, uint32_t groupCount, uint32_t groupBuckets) const
  {
    for (uint32_t g = 0; g < groupCount; ++g)
      groups[g] = 0;
    for (uint32_t k = 0; k < kBuckets; ++k)
    {
      uint32_t g = k / groupBuckets;
      if (g >= groupCount)
        g = groupCount - 1;
      const uint32_t room = kNever - groups[g];
      const uint32_t charge = buckets_[slot(k)];
      groups[g] += charge < room ? charge : room;
    }
  }

  // Forget all history (as reset(nowMs, 0)), then charge each group to its
  // newest bucket, g * groupBuckets behind the current one, and extraUs to
  // the current bucket. A group beyond the ring goes to the current bucket.
  void restoreGroups(uint32_t nowMs, const uint32_t* groups, uint32_t groupCount,
                     uint32_t groupBuckets, uint32_t extraUs)
  {
    reset(nowMs, 0);
    for (uint32_t g = 0; g < groupCount; ++g)
    {
      const uint64_t offset = uint64_t(g) * groupBuckets;
      add(offset < kBuckets ? slot(uint32_t(offset)) : head_, groups[g]);
    }
    add(head_, extraUs);
  }

  // Self-check for tests: the running sum matches the buckets.
  bool consistent() const
  {
    uint64_t sum = 0;
    for (uint32_t i = 0; i < kBuckets; ++i)
      sum += buckets_[i];
    return sum == sumUs_ && intoBucketMs_ < BucketMs && head_ < kBuckets;
  }

private:
  uint32_t slot(uint32_t offsetBehindHead) const
  {
    return (head_ + kBuckets - offsetBehindHead) % kBuckets;
  }

  // Saturating add that keeps the running sum equal to the bucket total.
  uint32_t add(uint32_t index, uint32_t chargeUs)
  {
    const uint32_t room = kNever - buckets_[index];
    const uint32_t added = chargeUs < room ? chargeUs : room;
    buckets_[index] += added;
    sumUs_ += added;
    return added;
  }

  const uint32_t budgetUs_;
  const uint32_t disregardMs_;
  uint32_t buckets_[kBuckets];
  uint32_t head_ = 0;
  uint64_t sumUs_ = 0;
  uint32_t lastMs_ = 0;
  uint32_t intoBucketMs_ = 0;
  bool inFlight_ = false;
  uint32_t leaseUs_ = 0, timeOnAirUs_ = 0, gapUs_ = 0;
  bool haveLastEnd_ = false;
  uint32_t lastEndMs_ = 0;
  uint32_t warmupLeftMs_ = 0;
  uint32_t refused_ = 0;
  uint32_t overruns_ = 0;
  uint64_t totalChargedUs_ = 0;
};

template <uint32_t WindowMs, uint32_t BucketMs>
const uint32_t Governor<WindowMs, BucketMs>::kBuckets;
template <uint32_t WindowMs, uint32_t BucketMs>
const uint32_t Governor<WindowMs, BucketMs>::kNever;
template <uint32_t WindowMs, uint32_t BucketMs>
const uint32_t Governor<WindowMs, BucketMs>::kWindowMs;
template <uint32_t WindowMs, uint32_t BucketMs>
const uint32_t Governor<WindowMs, BucketMs>::kBucketMs;

// The firmware's configuration: EN 300 220-2 observes duty cycle over one
// hour (T_obs); 10 s buckets keep the ring at 361 entries (1.4 KiB).
const uint32_t kWindowMs = 3600000u;
const uint32_t kBucketMs = 10000u;
typedef Governor<kWindowMs, kBucketMs> HourGovernor;

// ---------------------------------------------------------------------------
// Persistent ledger (see "Persistent ledger" at the top of this file).
// ---------------------------------------------------------------------------

// CRC-32 (IEEE 802.3, reflected, as zlib): "123456789" gives 0xcbf43926.
inline uint32_t crc32(const uint8_t* data, size_t length)
{
  uint32_t crc = 0xffffffffu;
  while (length--)
  {
    crc ^= *data++;
    for (int i = 0; i < 8; ++i)
      crc = (crc >> 1) ^ (0xedb88320u & (0u - (crc & 1u)));
  }
  return ~crc;
}

// What restore() found.
enum class LedgerState : uint8_t
{
  None = 0,      // no record (first boot or erased storage): full warm-up
  Restored = 1,  // restored from the newest record
  Rejected = 2   // unreadable, inconsistent or incompatible records: full warm-up
};

enum class StorageRead : uint8_t
{
  Absent = 0,
  Present = 1,
  Error = 2
};

// Storage is any type with these members, for slots 0 and 1:
//   StorageRead read(uint8_t slot, uint8_t* data, size_t capacity,
//                    size_t* length);
//     Absent if the slot holds nothing; Present with the stored length (at
//     most capacity bytes copied); Error if it cannot tell.
//   bool write(uint8_t slot, const uint8_t* data, size_t length);
//     true only once the record is durably stored.
//   bool erase(uint8_t slot);
//     true once the slot durably holds nothing (also if it held nothing).
template <class G, uint32_t GroupBuckets>
class PersistentGovernor
{
public:
  static_assert(GroupBuckets >= 1 && (G::kBuckets - 1) % GroupBuckets == 0,
                "the window must be a whole number of groups");
  static const uint32_t kGroups = (G::kBuckets - 1) / GroupBuckets;
  static_assert(kGroups >= 1 && kGroups <= 255, "unsupported group count");

  // Record layout, little-endian:
  //   0 u32 magic, 4 u8 version, 5 u8 radio profile, 6 u8 buckets per group,
  //   7 u8 group count, 8 u32 window ms, 12 u32 bucket ms, 16 u32 budget us,
  //   20 u32 T_disregard ms, 24 u32 sequence, 28 u32 reservation us,
  //   32 u32 charge us per group (newest first), then u32 CRC-32 of all
  //   preceding bytes.
  static const uint32_t kMagic = 0x4c474d41u;  // "AMGL"
  static const uint8_t kVersion = 1;
  static const size_t kHeaderBytes = 32;
  static const size_t kRecordBytes = kHeaderBytes + 4 * kGroups + 4;
  // No new record is attempted this long after a failed write.
  static const uint32_t kRetryMs = 60000;
  static const uint32_t kLastSequence = 0xfffffffeu;

  struct Record
  {
    uint8_t version, profile, groupBuckets, groupCount;
    uint32_t windowMs, bucketMs, budgetUs, disregardMs, sequence, reservationUs;
    uint32_t groups[kGroups];
  };

  // The governor starts as after reset(0, window): nothing may be sent
  // until restore() or a full window has passed.
  PersistentGovernor(uint32_t budgetUs, uint32_t disregardMs, uint8_t profileId,
                     uint32_t reservationUs)
      : governor_(budgetUs, disregardMs), profile_(profileId), reservationUs_(reservationUs)
  {
  }

  // Call once at boot, before begin(). Restores the newest record, or starts
  // the full warm-up.
  template <class Storage>
  LedgerState restore(Storage& storage, uint32_t nowMs)
  {
    Record records[2];
    const SlotState a = load(storage, 0, records[0]);
    const SlotState b = load(storage, 1, records[1]);
    const Record* newest = 0;
    bool rejected = true;
    if (a == SlotAbsent && b == SlotAbsent)
      rejected = false;
    else if (a == SlotValid && b == SlotValid)
    {
      if (records[0].sequence == records[1].sequence + 1)
        newest = &records[0];
      else if (records[1].sequence == records[0].sequence + 1)
        newest = &records[1];
    }
    sinceUs_ = 0;
    stale_ = true;  // the restored reservation is spent
    retryPending_ = false;
    if (newest)
    {
      const uint64_t gap = (uint64_t(governor_.disregardMs()) + 1) * 1000u;
      governor_.restoreGroups(nowMs, newest->groups, kGroups, GroupBuckets,
                              gap > G::kNever ? G::kNever : uint32_t(gap));
      nextSequence_ = newest->sequence + 1;
      needErase_ = false;
      state_ = LedgerState::Restored;
    }
    else
    {
      governor_.reset(nowMs, G::kWindowMs);
      nextSequence_ = 1;
      needErase_ = rejected;  // both slots are empty otherwise
      state_ = rejected ? LedgerState::Rejected : LedgerState::None;
    }
    return state_;
  }

  // As Governor::begin(), but first stores a new record if this
  // transmission would not fit the reservation of the last one.
  template <class Storage>
  Decision begin(Storage& storage, uint32_t nowMs, uint32_t timeOnAirUs, uint32_t leaseUs)
  {
    const Decision decision = governor_.begin(nowMs, timeOnAirUs, leaseUs);
    if (decision != Decision::Allowed)
      return decision;
    const uint64_t reserve = uint64_t(governor_.leaseUs()) + governor_.gapUs();
    if (!stale_ && sinceUs_ + reserve <= reservationUs_)
      return Decision::Allowed;
    if (reserve > reservationUs_)
    {
      governor_.cancel();  // can never fit one reservation
      return Decision::OverBudget;
    }
    if (retryLeftMs(nowMs) > 0)
    {
      governor_.cancel();
      return Decision::NotPersisted;
    }
    if (!persist(storage))
    {
      ++failures_;
      retryPending_ = true;
      retryAtMs_ = nowMs + kRetryMs;
      governor_.cancel();
      return Decision::NotPersisted;
    }
    return Decision::Allowed;
  }

  uint32_t finish(uint32_t nowMs, uint32_t measuredUs)
  {
    const uint32_t charged = governor_.finish(nowMs, measuredUs);
    sinceUs_ += charged;
    return charged;
  }

  void advance(uint32_t nowMs)
  {
    governor_.advance(nowMs);
  }

  // Governor::retryAfterMs(), or the time until a new record may be
  // attempted after a failed write if that is later.
  uint32_t retryAfterMs(uint32_t nowMs, uint32_t leaseUs) const
  {
    const uint32_t budget = governor_.retryAfterMs(leaseUs);
    const uint32_t retry = retryLeftMs(nowMs);
    return budget > retry ? budget : retry;
  }

  const G& governor() const
  {
    return governor_;
  }
  LedgerState state() const
  {
    return state_;
  }
  uint32_t reservationUs() const
  {
    return reservationUs_;
  }
  // Records stored and failed writes (or erases) since construction.
  uint32_t writes() const
  {
    return writes_;
  }
  uint32_t failures() const
  {
    return failures_;
  }

  // The record that would be stored now: the ring folded into groups, plus
  // the reservation in the newest group.
  void snapshot(Record* record, uint32_t sequence) const
  {
    record->version = kVersion;
    record->profile = profile_;
    record->groupBuckets = uint8_t(GroupBuckets);
    record->groupCount = uint8_t(kGroups);
    record->windowMs = G::kWindowMs;
    record->bucketMs = G::kBucketMs;
    record->budgetUs = governor_.budgetUs();
    record->disregardMs = governor_.disregardMs();
    record->sequence = sequence;
    record->reservationUs = reservationUs_;
    governor_.foldIntoGroups(record->groups, kGroups, GroupBuckets);
    const uint32_t room = G::kNever - record->groups[0];
    record->groups[0] += reservationUs_ < room ? reservationUs_ : room;
  }

  // Serialise a record into kRecordBytes bytes.
  static void encode(const Record& record, uint8_t* out)
  {
    put32(out, kMagic);
    out[4] = record.version;
    out[5] = record.profile;
    out[6] = record.groupBuckets;
    out[7] = record.groupCount;
    put32(out + 8, record.windowMs);
    put32(out + 12, record.bucketMs);
    put32(out + 16, record.budgetUs);
    put32(out + 20, record.disregardMs);
    put32(out + 24, record.sequence);
    put32(out + 28, record.reservationUs);
    for (uint32_t g = 0; g < kGroups; ++g)
      put32(out + kHeaderBytes + 4 * g, record.groups[g]);
    put32(out + kRecordBytes - 4, crc32(out, kRecordBytes - 4));
  }

  // Parse a record of this layout; false if the length, magic, version,
  // group count or CRC does not match.
  static bool decode(const uint8_t* data, size_t length, Record* record)
  {
    if (length != kRecordBytes || get32(data) != kMagic || data[4] != kVersion ||
        data[7] != kGroups || get32(data + kRecordBytes - 4) != crc32(data, kRecordBytes - 4))
      return false;
    record->version = data[4];
    record->profile = data[5];
    record->groupBuckets = data[6];
    record->groupCount = data[7];
    record->windowMs = get32(data + 8);
    record->bucketMs = get32(data + 12);
    record->budgetUs = get32(data + 16);
    record->disregardMs = get32(data + 20);
    record->sequence = get32(data + 24);
    record->reservationUs = get32(data + 28);
    for (uint32_t g = 0; g < kGroups; ++g)
      record->groups[g] = get32(data + kHeaderBytes + 4 * g);
    return true;
  }

  // Written by an image with this profile, budget, window, bucket, group
  // size and T_disregard, with a usable sequence number. The reservation may
  // differ: a record's reservation is already in its newest group.
  bool compatible(const Record& record) const
  {
    return record.profile == profile_ && record.groupBuckets == GroupBuckets &&
           record.windowMs == G::kWindowMs && record.bucketMs == G::kBucketMs &&
           record.budgetUs == governor_.budgetUs() &&
           record.disregardMs == governor_.disregardMs() && record.sequence >= 1 &&
           record.sequence <= kLastSequence;
  }

  static uint8_t slotFor(uint32_t sequence)
  {
    return uint8_t((sequence - 1) & 1u);
  }

private:
  enum SlotState
  {
    SlotAbsent,
    SlotValid,
    SlotInvalid
  };

  static void put32(uint8_t* p, uint32_t x)
  {
    p[0] = uint8_t(x);
    p[1] = uint8_t(x >> 8);
    p[2] = uint8_t(x >> 16);
    p[3] = uint8_t(x >> 24);
  }
  static uint32_t get32(const uint8_t* p)
  {
    return uint32_t(p[0]) | uint32_t(p[1]) << 8 | uint32_t(p[2]) << 16 | uint32_t(p[3]) << 24;
  }

  template <class Storage>
  SlotState load(Storage& storage, uint8_t slot, Record& record) const
  {
    uint8_t data[kRecordBytes + 1];
    size_t length = 0;
    const StorageRead read = storage.read(slot, data, sizeof(data), &length);
    if (read == StorageRead::Absent)
      return SlotAbsent;
    if (read != StorageRead::Present || !decode(data, length, &record) || !compatible(record) ||
        slotFor(record.sequence) != slot)
      return SlotInvalid;
    return SlotValid;
  }

  template <class Storage>
  bool persist(Storage& storage)
  {
    if (nextSequence_ > kLastSequence)
    {
      needErase_ = true;  // start over at sequence 1
      nextSequence_ = 1;
    }
    if (needErase_)
    {
      if (!storage.erase(0) || !storage.erase(1))
        return false;
      needErase_ = false;
    }
    Record record;
    snapshot(&record, nextSequence_);
    uint8_t data[kRecordBytes];
    encode(record, data);
    if (!storage.write(slotFor(nextSequence_), data, kRecordBytes))
      return false;
    ++writes_;
    if (++nextSequence_ == 2)
    {
      // A new ledger: the same snapshot again as sequence 2, so that
      // restore() never has to trust a lone record. Nothing is sent until it
      // is stored; if this write fails, the retry writes sequence 2 alone.
      record.sequence = 2;
      encode(record, data);
      if (!storage.write(slotFor(2), data, kRecordBytes))
        return false;
      ++writes_;
      ++nextSequence_;
    }
    sinceUs_ = 0;
    stale_ = false;
    retryPending_ = false;
    return true;
  }

  uint32_t retryLeftMs(uint32_t nowMs) const
  {
    if (!retryPending_)
      return 0;
    const uint32_t left = retryAtMs_ - nowMs;
    return left > kRetryMs ? 0 : left;  // past the retry time if it wrapped
  }

  G governor_;
  const uint8_t profile_;
  const uint32_t reservationUs_;
  LedgerState state_ = LedgerState::None;
  uint64_t sinceUs_ = 0;  // charges finished since the last stored record
  bool stale_ = true;     // no record stored since boot
  bool needErase_ = true;
  uint32_t nextSequence_ = 1;
  bool retryPending_ = false;
  uint32_t retryAtMs_ = 0;
  uint32_t writes_ = 0;
  uint32_t failures_ = 0;
};

template <class G, uint32_t GroupBuckets>
const uint32_t PersistentGovernor<G, GroupBuckets>::kGroups;
template <class G, uint32_t GroupBuckets>
const uint32_t PersistentGovernor<G, GroupBuckets>::kMagic;
template <class G, uint32_t GroupBuckets>
const uint8_t PersistentGovernor<G, GroupBuckets>::kVersion;
template <class G, uint32_t GroupBuckets>
const size_t PersistentGovernor<G, GroupBuckets>::kHeaderBytes;
template <class G, uint32_t GroupBuckets>
const size_t PersistentGovernor<G, GroupBuckets>::kRecordBytes;
template <class G, uint32_t GroupBuckets>
const uint32_t PersistentGovernor<G, GroupBuckets>::kRetryMs;
template <class G, uint32_t GroupBuckets>
const uint32_t PersistentGovernor<G, GroupBuckets>::kLastSequence;

// The firmware's ledger: 60 groups of six 10 s buckets (one minute), a
// 276-byte record.
const uint32_t kGroupBuckets = 6;
typedef PersistentGovernor<HourGovernor, kGroupBuckets> PersistentHourGovernor;

}  // namespace airtime
