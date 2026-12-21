#include <Arduino.h>
#include <RadioLib.h>
#include <esp_system.h>

#include "airtime_governor.h"

constexpr uint8_t V = 1;

// ---------------------------------------------------------------------------
// Radio profile, selected at compile time (PlatformIO env or -D flag).
//
// Profile id 1 was the historical 868.3 MHz / 500 kHz bench profile. It is
// reserved and no longer built: continuous RTCM there needs far more than the
// 1 % duty cycle of PTSFS 2025:1 section 141.
//
// Profiles 2 and 3 use Swedish SRD band P (PTSFS 2025:1 section 148):
// 869.7-870.0 MHz, at most 5 mW e.r.p., no duty-cycle or LBT requirement,
// occupied bandwidth at most 300 kHz.
//
// Profile 4 is an opt-in band O lane (PTSFS 2025:1 section 146): 869.40-869.65
// MHz, at most 500 mW e.r.p., duty cycle at most 10 % (cumulative transmit
// time over one hour), occupied bandwidth at most 250 kHz (EN 300 220-2
// V3.3.1 Table 4), so BW125 fits and BW250 does not. The airtime governor
// below enforces the duty cycle in the modem itself.
//
// Profile 5 uses the 2.4 GHz band (PTSFS 2025:1 section 186): 2400-2483.5 MHz,
// at most 25 mW e.i.r.p., no duty-cycle, access or bandwidth condition.  It
// needs an SX1280 board; the SX1262 cannot tune there.
//
// These are design targets. Nothing in the firmware or the repository has
// measured e.r.p., occupied bandwidth, band-edge emissions or frequency drift.
// ---------------------------------------------------------------------------
#ifndef MOWGLI_LORA_PROFILE_ID
#define MOWGLI_LORA_PROFILE_ID 2
#endif
#if MOWGLI_LORA_PROFILE_ID == 2
// P_SF5_BW250: default, lowest airtime.
constexpr uint8_t SF = 5;
constexpr uint32_t FREQ_HZ = 869850000UL, BW_HZ = 250000UL;
#elif MOWGLI_LORA_PROFILE_ID == 3
// P_SF6_BW250: range option, about 2.5 dB more sensitivity, about 1.9x airtime.
constexpr uint8_t SF = 6;
constexpr uint32_t FREQ_HZ = 869850000UL, BW_HZ = 250000UL;
#elif MOWGLI_LORA_PROFILE_ID == 4
// O_SF5_BW125: band O lane, up to 500 mW e.r.p. at no more than 10 % airtime.
constexpr uint8_t SF = 5;
constexpr uint32_t FREQ_HZ = 869525000UL, BW_HZ = 125000UL;
#define MOWGLI_LORA_BAND_O 1
#elif MOWGLI_LORA_PROFILE_ID == 5
// G_SF9_BW812: 2.4 GHz lane.  The channel lies above Wi-Fi channel 13 and the
// BLE advertising channel at 2480 MHz, and 0.79 MHz inside the band edge.
constexpr uint8_t SF = 9;
constexpr uint32_t FREQ_HZ = 2482300000UL, BW_HZ = 812500UL;
#define MOWGLI_LORA_BAND_2G4 1
#else
#error "MOWGLI_LORA_PROFILE_ID must be 2 (P_SF5_BW250), 3 (P_SF6_BW250), 4 (O_SF5_BW125) or 5 (G_SF9_BW812); id 1 is reserved"
#endif
constexpr uint8_t PROFILE_ID = MOWGLI_LORA_PROFILE_ID;
constexpr uint8_t CR = 5;
// SX126x needs a preamble of at least 12 symbols at SF5/SF6.
constexpr uint16_t PREAMBLE_SYMBOLS = 12;

#ifdef MOWGLI_LORA_BAND_2G4
// LilyGO T3-S3 V1.2/V1.3 with SX1280 and CB2401 front end ("SX1280PA").  The
// front end's transmit and receive amplifiers are switched by two GPIOs.
constexpr uint8_t SCK_PIN = 5, MISO_PIN = 3, MOSI_PIN = 6, NSS_PIN = 7, DIO1_PIN = 9, RST_PIN = 8,
                  BUSY_PIN = 36, FEM_TX_PIN = 10, FEM_RX_PIN = 21;
// Gain from the SX1280 output to the antenna connector.  25 dB is the CB2401
// datasheet's typical small-signal gain; LilyGO states 22 dB.  The higher
// figure is assumed so that the declared power is not exceeded; replace it
// with a measurement of the board.
#ifndef MOWGLI_LORA_FEM_TX_GAIN_DB
#define MOWGLI_LORA_FEM_TX_GAIN_DB 25
#endif
static_assert(MOWGLI_LORA_FEM_TX_GAIN_DB >= 15 && MOWGLI_LORA_FEM_TX_GAIN_DB <= 30,
              "MOWGLI_LORA_FEM_TX_GAIN_DB must be 15..30: the board always has its amplifier in line");
#else
// Seeed XIAO ESP32-S3 with the Wio-SX1262 board-to-board kit.
constexpr uint8_t SCK_PIN = 7, MISO_PIN = 8, MOSI_PIN = 9, NSS_PIN = 41, DIO1_PIN = 39,
                  RST_PIN = 42, BUSY_PIN = 40;
#endif

constexpr float FREQ_MHZ = float(double(FREQ_HZ) / 1e6);
constexpr float BW_KHZ = float(double(BW_HZ) / 1e3);

// Per-band limits. The nominal channel edges (centre +/- BW/2) must lie inside
// the band, and the nominal LoRa bandwidth must stay below the band's maximum
// occupied bandwidth because the 99 % occupied bandwidth of a LoRa signal is
// wider than its nominal bandwidth. Neither is a measured occupied bandwidth.
#ifdef MOWGLI_LORA_BAND_O
// Band O: 869.40-869.65 MHz, 500 mW e.r.p. = 26.99 dBm, duty cycle <= 10 %.
constexpr uint32_t BAND_LOW_HZ = 869400000UL, BAND_HIGH_HZ = 869650000UL;
constexpr uint32_t BAND_MAX_OBW_HZ = 250000UL;
constexpr int32_t ERP_LIMIT_CDBM = 2699;
constexpr uint32_t DUTY_CYCLE_PERMILLE = 100;
#define MOWGLI_LORA_AIRTIME_GOVERNED 1
#define MOWGLI_LORA_DEFAULT_TX_POWER_DBM 22
static_assert(FREQ_HZ - BW_HZ / 2 >= BAND_LOW_HZ && FREQ_HZ + BW_HZ / 2 <= BAND_HIGH_HZ,
              "channel edges (centre +/- bandwidth/2) must lie inside 869.400-869.650 MHz (band O)");
static_assert(BW_HZ < BAND_MAX_OBW_HZ,
              "band O allows at most 250 kHz occupied bandwidth: use LoRa BW125, not BW250");
#elif defined(MOWGLI_LORA_BAND_2G4)
// 2400-2483.5 MHz, 25 mW e.i.r.p. = 13.98 dBm e.i.r.p. = 11.83 dBm e.r.p.
constexpr uint32_t BAND_LOW_HZ = 2400000000UL, BAND_HIGH_HZ = 2483500000UL;
constexpr int32_t ERP_LIMIT_CDBM = 1182;
constexpr uint32_t DUTY_CYCLE_PERMILLE = 0;
#define MOWGLI_LORA_AIRTIME_GOVERNED 0
#define MOWGLI_LORA_DEFAULT_TX_POWER_DBM 11
static_assert(FREQ_HZ - BW_HZ / 2 >= BAND_LOW_HZ && FREQ_HZ + BW_HZ / 2 <= BAND_HIGH_HZ,
              "channel edges (centre +/- bandwidth/2) must lie inside 2400.0-2483.5 MHz");
#else
// Band P: 869.7-870.0 MHz, 5 mW e.r.p. = 6.99 dBm, no duty-cycle limit.
constexpr uint32_t BAND_LOW_HZ = 869700000UL, BAND_HIGH_HZ = 870000000UL;
constexpr uint32_t BAND_MAX_OBW_HZ = 300000UL;
constexpr int32_t ERP_LIMIT_CDBM = 699;
constexpr uint32_t DUTY_CYCLE_PERMILLE = 0;
#define MOWGLI_LORA_AIRTIME_GOVERNED 0
#define MOWGLI_LORA_DEFAULT_TX_POWER_DBM 4
static_assert(FREQ_HZ - BW_HZ / 2 >= BAND_LOW_HZ && FREQ_HZ + BW_HZ / 2 <= BAND_HIGH_HZ,
              "channel edges (centre +/- bandwidth/2) must lie inside 869.700-870.000 MHz (band P)");
static_assert(BW_HZ < BAND_MAX_OBW_HZ, "band P allows at most 300 kHz occupied bandwidth");
#endif

// ---------------------------------------------------------------------------
// E.r.p. guard.
//   e.r.p.[cdBm] = power*100 + antenna gain[cdBi] - 215 - cable loss[cdB]
// (215 cdB converts dBi to dBd; a half-wave dipole has 0 dBd = 2.15 dBi.)
// Band P allows 5 mW e.r.p. = 6.99 dBm = 699 cdBm; band O allows 500 mW
// e.r.p. = 26.99 dBm = 2699 cdBm.
//
// The band P default is +4 dBm into a 2.15 dBi antenna with no cable loss:
// about 2.5 mW e.r.p., roughly 3 dB below the limit. That margin is
// deliberate: SX1262 output tolerance, matching network loss and the real
// antenna gain are all unmeasured.
//
// The band O default is +22 dBm, the SX1262 maximum, into the same antenna:
// about 158 mW e.r.p., roughly 5 dB below the limit. A higher-gain antenna
// must be declared; at +22 dBm the guard accepts at most 7.14 dBi of antenna
// gain net of cable loss.
//
// The 2.4 GHz limit is stated as e.i.r.p.: 25 mW e.i.r.p. = 13.98 dBm e.i.r.p.
// = 11.83 dBm e.r.p. = 1182 cdBm here.  MOWGLI_LORA_TX_POWER_DBM is the power
// at the antenna connector, after the front end.  The default is +11 dBm into
// a 2.15 dBi antenna: 13.15 dBm e.i.r.p., 0.8 dB below the limit.
// ---------------------------------------------------------------------------
#ifndef MOWGLI_LORA_TX_POWER_DBM
#define MOWGLI_LORA_TX_POWER_DBM MOWGLI_LORA_DEFAULT_TX_POWER_DBM
#endif
#ifndef MOWGLI_LORA_ANTENNA_GAIN_CDBI
#define MOWGLI_LORA_ANTENNA_GAIN_CDBI 215
#endif
#ifndef MOWGLI_LORA_CABLE_LOSS_CDB
#define MOWGLI_LORA_CABLE_LOSS_CDB 0
#endif
constexpr int8_t POWER = MOWGLI_LORA_TX_POWER_DBM;
constexpr int16_t ANTENNA_GAIN_CDBI = MOWGLI_LORA_ANTENNA_GAIN_CDBI;
constexpr int16_t CABLE_LOSS_CDB = MOWGLI_LORA_CABLE_LOSS_CDB;
constexpr int32_t ERP_CDBM_WIDE = int32_t(MOWGLI_LORA_TX_POWER_DBM) * 100 +
                                  int32_t(MOWGLI_LORA_ANTENNA_GAIN_CDBI) - 215 -
                                  int32_t(MOWGLI_LORA_CABLE_LOSS_CDB);
#ifdef MOWGLI_LORA_BAND_2G4
// The SX1280 setting.  The front end's absolute maximum input is +5 dBm.
constexpr int8_t CHIP_POWER = MOWGLI_LORA_TX_POWER_DBM - MOWGLI_LORA_FEM_TX_GAIN_DB;
static_assert(MOWGLI_LORA_TX_POWER_DBM - MOWGLI_LORA_FEM_TX_GAIN_DB >= -18 &&
                  MOWGLI_LORA_TX_POWER_DBM - MOWGLI_LORA_FEM_TX_GAIN_DB <= 2,
              "MOWGLI_LORA_TX_POWER_DBM - MOWGLI_LORA_FEM_TX_GAIN_DB must be -18..2 dBm: the SX1280 "
              "starts at -18 dBm and more than +5 dBm destroys the front end");
#else
constexpr int8_t CHIP_POWER = POWER;
static_assert(MOWGLI_LORA_TX_POWER_DBM >= -9 && MOWGLI_LORA_TX_POWER_DBM <= 22,
              "MOWGLI_LORA_TX_POWER_DBM must be within the SX1262 -9 to +22 dBm range");
#endif
static_assert(MOWGLI_LORA_ANTENNA_GAIN_CDBI >= -1000 && MOWGLI_LORA_ANTENNA_GAIN_CDBI <= 3000,
              "MOWGLI_LORA_ANTENNA_GAIN_CDBI is in hundredths of dBi and must be -1000..3000");
static_assert(MOWGLI_LORA_CABLE_LOSS_CDB >= 0 && MOWGLI_LORA_CABLE_LOSS_CDB <= 3000,
              "MOWGLI_LORA_CABLE_LOSS_CDB is in hundredths of dB and must be 0..3000");
#ifdef MOWGLI_LORA_BAND_O
static_assert(ERP_CDBM_WIDE <= ERP_LIMIT_CDBM,
              "e.r.p. exceeds 500 mW (26.99 dBm) for band O: e.r.p. [cdBm] = "
              "MOWGLI_LORA_TX_POWER_DBM*100 + MOWGLI_LORA_ANTENNA_GAIN_CDBI - 215 - "
              "MOWGLI_LORA_CABLE_LOSS_CDB must be <= 2699. Lower MOWGLI_LORA_TX_POWER_DBM or "
              "use a lower-gain antenna or a lossier cable; see docs/HARDWARE.md");
#elif defined(MOWGLI_LORA_BAND_2G4)
static_assert(ERP_CDBM_WIDE <= ERP_LIMIT_CDBM,
              "e.i.r.p. exceeds 25 mW (13.98 dBm) for the 2.4 GHz band: MOWGLI_LORA_TX_POWER_DBM*100 + "
              "MOWGLI_LORA_ANTENNA_GAIN_CDBI - MOWGLI_LORA_CABLE_LOSS_CDB must be <= 1397. Lower "
              "MOWGLI_LORA_TX_POWER_DBM or use a lower-gain antenna or a lossier cable; see "
              "docs/HARDWARE.md");
#else
static_assert(ERP_CDBM_WIDE <= ERP_LIMIT_CDBM,
              "e.r.p. exceeds 5 mW (6.99 dBm) for band P: e.r.p. [cdBm] = "
              "MOWGLI_LORA_TX_POWER_DBM*100 + MOWGLI_LORA_ANTENNA_GAIN_CDBI - 215 - "
              "MOWGLI_LORA_CABLE_LOSS_CDB must be <= 699. Lower MOWGLI_LORA_TX_POWER_DBM or "
              "use a lower-gain antenna or a lossier cable; see docs/HARDWARE.md");
#endif
constexpr int16_t ERP_CDBM = int16_t(ERP_CDBM_WIDE);

constexpr uint32_t TX_WATCHDOG_MS = 2000;
constexpr size_t UH = 16, UM = 256, UD = 274, UE = 278, AM = 200, AD = 218, QD = 6;
constexpr uint8_t HELLO = 1, SEND = 2, GET_STATUS = 3, GET_DIAGNOSTICS = 4, GET_RADIO_CONFIG = 5,
                  GET_AIRTIME = 6, INFO = 0x81, TXOK = 0x82, STAT = 0x83, DIAGNOSTICS = 0x84,
                  RADIO_CONFIG = 0x85, AIRTIME = 0x86, RX_EVENT = 0x90, ERR = 0xff;
// INFO capability bits. BENCH_PROFILE (1<<3) is deliberately not set by regulated builds;
// AIRTIME_GOVERNOR (1<<6) only by builds for a band with a duty-cycle limit.
constexpr uint32_t CAP_OPAQUE_RADIO = 1u << 0, CAP_RX_METRICS = 1u << 1,
                   CAP_LOCAL_TX_RESULT = 1u << 2, CAP_REGULATED_PROFILE = 1u << 4,
                   CAP_RADIO_CONFIG = 1u << 5, CAP_AIRTIME_GOVERNOR = 1u << 6;
constexpr uint32_t CAPABILITIES = CAP_OPAQUE_RADIO | CAP_RX_METRICS | CAP_LOCAL_TX_RESULT |
                                  CAP_REGULATED_PROFILE | CAP_RADIO_CONFIG |
                                  (MOWGLI_LORA_AIRTIME_GOVERNED ? CAP_AIRTIME_GOVERNOR : 0u);
constexpr size_t RADIO_CONFIG_LEN = 20, AIRTIME_LEN = 48;
constexpr uint16_t E_UNSUPPORTED = 1, E_BAD = 2, E_NOTREADY = 3, E_WRONG = 4, E_BUSY = 5,
                   E_STALE = 6, E_REUSED = 7, E_RADIO = 8, E_AIRTIME = 9;

#if MOWGLI_LORA_AIRTIME_GOVERNED
#include <nvs.h>

// ---------------------------------------------------------------------------
// Airtime governor (src/airtime_governor.h), built only for a band with a
// duty-cycle limit.
//
// Budget: at most MOWGLI_LORA_AIRTIME_BUDGET_S of on-air time in any 3600 s
// window, default 324 s (9 %). The compile-time maximum is 350 s, 10 s below
// the band's limit (360 s, 10 %) for clock error; the default leaves 36 s
// for measurement tolerance.
// On-air time: each transmission is charged the larger of its measured time
// (from just before startTransmit to the TX-done interrupt being handled)
// and its computed time-on-air, plus any gap of at most 5 ms (the declared
// T_disregard of EN 300 220-2) since the previous transmission.
// Lease: a transmission reserves its computed time-on-air plus
// AIRTIME_GUARD_US for TCXO start-up, SPI and interrupt latency, and is
// stopped if it is still running when the lease expires.
// Reset: the governor keeps a write-ahead ledger in NVS (namespace "airtime",
// keys "ledger0" and "ledger1"). Before a send that would not fit the
// AIRTIME_RESERVATION_US reserved by the last record, it stores a new record
// of the window plus a fresh reservation; if NVS refuses, the send is refused
// with AIRTIME_EXHAUSTED. After a reset it restores the newest record, with
// its reservation, as if no time had passed, instead of assuming an hour.
// Without a valid record (first boot, erased NVS, a record from an image
// with another budget or profile, or only one of the two slots) it assumes
// the hour before the reset used the whole budget and transmits nothing for
// 3600 s. The ledger cannot know what other firmware sent: after any band O
// firmware without it, erase NVS or wait an hour before running this one. A reboot loop never adds
// airtime. No USB request can reset, raise or bypass the budget.
// ---------------------------------------------------------------------------
#ifndef MOWGLI_LORA_AIRTIME_BUDGET_S
#define MOWGLI_LORA_AIRTIME_BUDGET_S 324
#endif
constexpr uint32_t AIRTIME_LIMIT_S = 3600UL * DUTY_CYCLE_PERMILLE / 1000UL;
constexpr uint32_t AIRTIME_MAX_BUDGET_S = AIRTIME_LIMIT_S - 10;
static_assert(MOWGLI_LORA_AIRTIME_BUDGET_S >= 1 && MOWGLI_LORA_AIRTIME_BUDGET_S <= AIRTIME_MAX_BUDGET_S,
              "MOWGLI_LORA_AIRTIME_BUDGET_S must be 1..350 s per hour (band O allows 360 s)");
constexpr uint32_t AIRTIME_BUDGET_US = uint32_t(MOWGLI_LORA_AIRTIME_BUDGET_S) * 1000000UL;
constexpr uint32_t AIRTIME_DISREGARD_MS = 5;
constexpr uint32_t AIRTIME_GUARD_US = 50000;
// Airtime a stored record reserves for the sends after it: at most 34
// records per hour at the default budget, 37 at 350 s (see the firmware
// README for the flash wear). The protocol self-test checks that the longest lease and a
// T_disregard gap fit.
constexpr uint32_t AIRTIME_RESERVATION_US = 10000000;
static_assert(AIRTIME_RESERVATION_US / 1000UL <= 0xffffUL,
              "AIRTIME reports the reservation in u16 milliseconds");
airtime::PersistentHourGovernor governor(AIRTIME_BUDGET_US, AIRTIME_DISREGARD_MS, PROFILE_ID,
                                         AIRTIME_RESERVATION_US);
uint32_t txLeaseUs = 0;

// Ledger storage for the governor: two NVS blobs that it writes alternately.
// The Arduino core initialises NVS before setup().
struct NvsLedgerStorage
{
  nvs_handle_t handle = 0;
  bool opened = false;

  bool open()
  {
    if (!opened)
      opened = nvs_open("airtime", NVS_READWRITE, &handle) == ESP_OK;
    return opened;
  }
  static const char* key(uint8_t slot)
  {
    return slot ? "ledger1" : "ledger0";
  }
  airtime::StorageRead read(uint8_t slot, uint8_t* data, size_t capacity, size_t* length)
  {
    if (!open())
      return airtime::StorageRead::Error;
    size_t n = capacity;
    const esp_err_t err = nvs_get_blob(handle, key(slot), data, &n);
    if (err == ESP_ERR_NVS_NOT_FOUND)
      return airtime::StorageRead::Absent;
    if (err != ESP_OK)
      return airtime::StorageRead::Error;  // includes a blob larger than capacity
    *length = n;
    return airtime::StorageRead::Present;
  }
  bool write(uint8_t slot, const uint8_t* data, size_t length)
  {
    uint8_t check[airtime::PersistentHourGovernor::kRecordBytes];
    size_t n = sizeof(check);
    // Read the blob back: a write counts only if NVS returns what was sent.
    return length <= sizeof(check) && open() &&
           nvs_set_blob(handle, key(slot), data, length) == ESP_OK &&
           nvs_commit(handle) == ESP_OK && nvs_get_blob(handle, key(slot), check, &n) == ESP_OK &&
           n == length && memcmp(check, data, length) == 0;
  }
  bool erase(uint8_t slot)
  {
    if (!open())
      return false;
    const esp_err_t err = nvs_erase_key(handle, key(slot));
    return (err == ESP_OK || err == ESP_ERR_NVS_NOT_FOUND) && nvs_commit(handle) == ESP_OK;
  }
};
NvsLedgerStorage ledgerStorage;
#endif

#ifdef MOWGLI_LORA_BAND_2G4
SX1280 radio = new Module(NSS_PIN, DIO1_PIN, RST_PIN, BUSY_PIN);
#else
SX1262 radio = new Module(NSS_PIN, DIO1_PIN, RST_PIN, BUSY_PIN);
#endif
enum RS : uint8_t
{
  DOWN = 0,
  RECV = 1,
  TRANSMITTING = 2
};
volatile bool irq = false;
RS rs = DOWN;
bool ready = false;
struct C
{
  uint32_t tx = 0, rx = 0, rxBad = 0, usbBad = 0, radio = 0, drops = 0;
  // End-to-end diagnostic counters.  They deliberately count stages rather
  // than inferred outcomes, so a host can identify where an RX event stopped.
  uint32_t usbFrames = 0, usbAccepted = 0, sendAccepted = 0, txStarted = 0;
  uint32_t rxEventQueued = 0, rxEventWritten = 0;
} c;
struct F
{
  uint8_t b[UD];
  size_t n;
  bool event;
};
F q[QD];
size_t qh = 0, qt = 0, qn = 0;
uint8_t in[UE];
size_t inN = 0;
bool over = false;
uint32_t boot = 1, airNext = 1, session = 0, lastSeq = 0, txSession = 0, txSeq = 0, txAir = 0,
         txStart = 0;
uint32_t txStartedMillis = 0;
bool active = false, pending = false, haveLast = false;
bool protocolSelfTestPassed = false;
uint8_t lastReq[UD], lastResp[UD];
uint8_t txPacket[AD];
size_t lastReqN = 0, lastRespN = 0;
void isr()
{
  irq = true;
}
uint16_t crc(const uint8_t* d, size_t n)
{
  uint16_t x = 0xffff;
  while (n--)
  {
    x ^= uint16_t(*d++) << 8;
    for (uint8_t i = 0; i < 8; i++)
      x = (x & 0x8000) ? uint16_t((x << 1) ^ 0x1021) : uint16_t(x << 1);
  }
  return x;
}
void w16(uint8_t* p, uint16_t x)
{
  p[0] = x >> 8;
  p[1] = x;
}
void w32(uint8_t* p, uint32_t x)
{
  p[0] = x >> 24;
  p[1] = x >> 16;
  p[2] = x >> 8;
  p[3] = x;
}
uint16_t r16(const uint8_t* p)
{
  return uint16_t(p[0]) << 8 | p[1];
}
uint32_t r32(const uint8_t* p)
{
  return uint32_t(p[0]) << 24 | uint32_t(p[1]) << 16 | uint32_t(p[2]) << 8 | p[3];
}
size_t enc(const uint8_t* a, size_t n, uint8_t* o)
{
  size_t ri = 0, wi = 1, ci = 0;
  uint8_t code = 1;
  while (ri < n)
  {
    if (!a[ri])
    {
      o[ci] = code;
      code = 1;
      ci = wi++;
      ri++;
    }
    else
    {
      o[wi++] = a[ri++];
      if (++code == 0xff)
      {
        o[ci] = code;
        code = 1;
        ci = wi++;
      }
    }
  }
  o[ci] = code;
  return wi;
}
bool dec(const uint8_t* a, size_t n, uint8_t* o, size_t* on)
{
  size_t ri = 0, wi = 0;
  while (ri < n)
  {
    uint8_t code = a[ri++];
    if (!code || ri + code - 1 > n)
      return false;
    for (uint8_t i = 1; i < code; i++)
    {
      if (wi >= UD)
        return false;
      o[wi++] = a[ri++];
    }
    if (code != 0xff && ri < n)
    {
      if (wi >= UD)
        return false;
      o[wi++] = 0;
    }
  }
  *on = wi;
  return true;
}
size_t radioConfigPayload(uint8_t* p)
{
  w32(p, FREQ_HZ);
  w32(p + 4, BW_HZ);
  p[8] = SF;
  p[9] = CR;
  w16(p + 10, PREAMBLE_SYMBOLS);
  p[12] = uint8_t(POWER);
  p[13] = 0;
  w16(p + 14, uint16_t(ANTENNA_GAIN_CDBI));
  w16(p + 16, uint16_t(CABLE_LOSS_CDB));
  w16(p + 18, uint16_t(ERP_CDBM));
  return RADIO_CONFIG_LEN;
}
bool protocolSelfTest()
{
  static const uint8_t kCrcVector[] = {'1', '2', '3', '4', '5', '6', '7', '8', '9'};
  static const uint8_t kUsbVector[] = {
      'M', 'U', 1, 0x03, 0, 0, 0, 0, 0, 1, 0, 0, 0, 2, 0, 0, 0xec, 0x59};
  if (crc(kCrcVector, sizeof(kCrcVector)) != 0x29b1 ||
      crc(kUsbVector, sizeof(kUsbVector) - 2) != r16(kUsbVector + sizeof(kUsbVector) - 2))
    return false;
  uint8_t encoded[UE], decoded[UD];
  const size_t encodedLength = enc(kUsbVector, sizeof(kUsbVector), encoded);
  size_t decodedLength = 0;
  if (!dec(encoded, encodedLength, decoded, &decodedLength) ||
      decodedLength != sizeof(kUsbVector) || memcmp(decoded, kUsbVector, sizeof(kUsbVector)) != 0)
    return false;
  // The RADIO_CONFIG payload must round-trip the compiled profile and stay
  // within the band's e.r.p. limit.
  uint8_t config[RADIO_CONFIG_LEN];
  if (radioConfigPayload(config) != RADIO_CONFIG_LEN || r32(config) != FREQ_HZ ||
      r32(config + 4) != BW_HZ || config[8] != SF || config[9] != CR ||
      r16(config + 10) != PREAMBLE_SYMBOLS || int8_t(config[12]) != POWER || config[13] != 0 ||
      int16_t(r16(config + 14)) != ANTENNA_GAIN_CDBI ||
      int16_t(r16(config + 16)) != CABLE_LOSS_CDB || int16_t(r16(config + 18)) != ERP_CDBM ||
      ERP_CDBM > ERP_LIMIT_CDBM)
    return false;
#if MOWGLI_LORA_AIRTIME_GOVERNED
  // Time-on-air reference values (LoRaWAN SF7/BW125, this link's largest
  // packet), the longest lease (below the TX watchdog, and with a
  // T_disregard gap within one ledger reservation) and the ledger CRC.
  static const uint8_t kCrc32Vector[] = {'1', '2', '3', '4', '5', '6', '7', '8', '9'};
  const uint32_t longestLeaseUs =
      airtime::loraTimeOnAirUs(AD, SF, BW_HZ, CR, PREAMBLE_SYMBOLS) + AIRTIME_GUARD_US;
  if (airtime::loraTimeOnAirUs(23, 7, 125000, 5, 8) != 61696u ||
      airtime::loraTimeOnAirUs(218, 5, 250000, 5, 12) != 59680u ||
      longestLeaseUs >= TX_WATCHDOG_MS * 1000UL ||
      longestLeaseUs + (AIRTIME_DISREGARD_MS + 1) * 1000UL > AIRTIME_RESERVATION_US ||
      airtime::crc32(kCrc32Vector, sizeof(kCrc32Vector)) != 0xcbf43926u)
    return false;
#endif
  return true;
}
bool putQ(const uint8_t* b, size_t n, bool event)
{
  if (qn == QD)
  {
    if (event)
    {
      c.drops++;
      return false;
    }
    // Never let a correlated response disappear behind unsolicited RX events.
    size_t eventOffset = QD;
    for (size_t offset = 0; offset < qn; ++offset)
    {
      if (q[(qh + offset) % QD].event)
      {
        eventOffset = offset;
        break;
      }
    }
    if (eventOffset == QD)
      return false;  // Queue holds only responses; preserve their ordering.
    for (size_t offset = eventOffset; offset + 1 < qn; ++offset)
      q[(qh + offset) % QD] = q[(qh + offset + 1) % QD];
    qt = (qt + QD - 1) % QD;
    --qn;
    ++c.drops;
  }
  memcpy(q[qt].b, b, n);
  q[qt].n = n;
  q[qt].event = event;
  qt = (qt + 1) % QD;
  qn++;
  if (event)
    ++c.rxEventQueued;
  return true;
}
size_t frame(uint8_t type, uint32_t ses, uint32_t seq, const uint8_t* p, size_t pn, uint8_t* out)
{
  out[0] = 'M';
  out[1] = 'U';
  out[2] = V;
  out[3] = type;
  out[4] = out[5] = 0;
  w32(out + 6, ses);
  w32(out + 10, seq);
  w16(out + 14, pn);
  if (pn)
    memcpy(out + 16, p, pn);
  w16(out + 16 + pn, crc(out, 16 + pn));
  return 18 + pn;
}
void flush()
{
  if (!qn)
    return;
  uint8_t e[UE];
  size_t n = enc(q[qh].b, q[qh].n, e);
  if (Serial.availableForWrite() < int(n + 1))
    return;
  e[n] = 0;
  const bool wasEvent = q[qh].event;
  const size_t written = Serial.write(e, n + 1);
  if (written == n + 1 && wasEvent)
    ++c.rxEventWritten;
  else if (written != n + 1)
  {
    if (wasEvent)
      ++c.drops;
    else
      ++c.usbBad;
  }
  qh = (qh + 1) % QD;
  qn--;
}
void reply(uint8_t type, uint32_t seq, const uint8_t* p, size_t n, bool cache = true)
{
  uint8_t b[UD];
  size_t z = frame(type, session, seq, p, n, b);
  if (cache)
  {
    memcpy(lastResp, b, z);
    lastRespN = z;
    haveLast = true;
  }
  putQ(b, z, false);
}
void error(uint32_t seq, uint16_t code, int16_t detail, uint8_t type, bool cache = true)
{
  uint8_t p[5];
  w16(p, code);
  w16(p + 2, uint16_t(detail));
  p[4] = type;
  reply(ERR, seq, p, 5, cache);
}
void errorFor(uint32_t ses, uint32_t seq, uint16_t code, int16_t detail, uint8_t type)
{
  uint8_t p[5], b[UD];
  w16(p, code);
  w16(p + 2, uint16_t(detail));
  p[4] = type;
  const size_t frameLength = frame(ERR, ses, seq, p, 5, b);
  putQ(b, frameLength, false);
}
void saveReq(const uint8_t* b, size_t n)
{
  memcpy(lastReq, b, n);
  lastReqN = n;
}
void resetSession(uint32_t s)
{
  session = s;
  active = true;
  lastSeq = 0;
  haveLast = false;
  lastReqN = lastRespN = 0;
  pending = false;
}
void listen()
{
  if (!ready)
    return;
  irq = false;
  int st = radio.startReceive();
  if (st == RADIOLIB_ERR_NONE)
    rs = RECV;
  else
  {
    rs = DOWN;
    c.radio++;
  }
}
void received(const uint8_t* b, size_t n, float rssi, float snr)
{
  if (n < 18 || b[0] != 'M' || b[1] != 'L' || b[2] != V || b[3] != 1 || b[4] || b[5])
  {
    c.rxBad++;
    return;
  }
  uint16_t pn = r16(b + 14);
  if (!pn || pn > AM || n != 18 + pn || r16(b + n - 2) != crc(b, n - 2))
  {
    c.rxBad++;
    return;
  }
  c.rx++;
  if (!active)
    return;
  uint8_t p[UM];
  w32(p, r32(b + 6));
  w32(p + 4, r32(b + 10));
  w16(p + 8, uint16_t(lroundf(rssi * 100)));
  w16(p + 10, uint16_t(lroundf(snr * 100)));
  w32(p + 12, millis());
  memcpy(p + 16, b + 16, pn);
  uint8_t f[UD];
  const size_t frameLength = frame(RX_EVENT, session, 0, p, 16 + pn, f);
  putQ(f, frameLength, true);
}
void radioTask()
{
  if (!irq || !ready)
    return;
  irq = false;
  if (rs == TRANSMITTING)
  {
    int st = radio.finishTransmit();
    rs = DOWN;
#if MOWGLI_LORA_AIRTIME_GOVERNED
    governor.finish(millis(), micros() - txStart);
#endif
    if (st == RADIOLIB_ERR_NONE)
    {
      c.tx++;
      if (active && session == txSession)
      {
        uint8_t p[12];
        w32(p, boot);
        w32(p + 4, txAir);
        w32(p + 8, micros() - txStart);
        pending = false;
        reply(TXOK, txSeq, p, 12);
      }
    }
    else
    {
      c.radio++;
      if (active && session == txSession)
      {
        pending = false;
        error(txSeq, E_RADIO, st, SEND);
      }
    }
    listen();
    return;
  }
  uint8_t b[AD] = {};
  size_t n = radio.getPacketLength();
  int st = radio.readData(b, sizeof(b));
  float r = radio.getRSSI(), s = radio.getSNR();
  if (st == RADIOLIB_ERR_NONE)
    received(b, n, r, s);
  else
    c.radio++;
  listen();
}
void txWatchdog()
{
#if MOWGLI_LORA_AIRTIME_GOVERNED
  // Stop a transmission that outlives its airtime lease. A pending TX-done
  // interrupt means the radio has already finished: radioTask handles it.
  if (rs != TRANSMITTING || irq ||
      (micros() - txStart < txLeaseUs && millis() - txStartedMillis < TX_WATCHDOG_MS))
    return;
#else
  if (rs != TRANSMITTING || millis() - txStartedMillis < TX_WATCHDOG_MS)
    return;
#endif
  ++c.radio;
  radio.standby();
  rs = DOWN;
#if MOWGLI_LORA_AIRTIME_GOVERNED
  governor.finish(millis(), micros() - txStart);
#endif
  if (active && session == txSession)
  {
    pending = false;
    error(txSeq, E_RADIO, RADIOLIB_ERR_UNKNOWN, SEND);
  }
  listen();
}
void info(uint32_t seq)
{
  uint8_t p[22] = {};
  uint64_t m = ESP.getEfuseMac();
  for (uint8_t i = 0; i < 6; i++)
    p[i] = m >> (8 * i);
  w32(p + 6, boot);
  w32(p + 10, CAPABILITIES);
  w16(p + 14, AM);
  p[16] = ready;
  p[17] = PROFILE_ID;
  w32(p + 18, millis());
  reply(INFO, seq, p, 22);
}
void radioConfig(uint32_t seq)
{
  // Read-only description of the compiled profile; never touches the radio.
  uint8_t p[RADIO_CONFIG_LEN];
  reply(RADIO_CONFIG, seq, p, radioConfigPayload(p));
}
void status(uint32_t seq)
{
  uint8_t p[36] = {};
  w32(p, boot);
  w32(p + 4, millis());
  p[8] = uint8_t(rs);
  w32(p + 12, c.tx);
  w32(p + 16, c.rx);
  w32(p + 20, c.rxBad);
  w32(p + 24, c.usbBad);
  w32(p + 28, c.radio);
  w32(p + 32, c.drops);
  reply(STAT, seq, p, 36);
}
#if MOWGLI_LORA_AIRTIME_GOVERNED
uint32_t clampU32(uint64_t x)
{
  return x > 0xffffffffULL ? 0xffffffffUL : uint32_t(x);
}
void airtimeStatus(uint32_t seq)
{
  governor.advance(millis());
  const airtime::HourGovernor& g = governor.governor();
  uint8_t p[AIRTIME_LEN];
  w16(p, uint16_t(airtime::kWindowMs / 1000));
  w16(p + 2, uint16_t(airtime::kBucketMs / 1000));
  w32(p + 4, AIRTIME_LIMIT_S * 1000UL);
  w32(p + 8, AIRTIME_BUDGET_US / 1000UL);
  w32(p + 12, clampU32((g.usedUs() + 999) / 1000));
  w32(p + 16, clampU32(g.remainingUs() / 1000));
  w32(p + 20, g.warmupLeftMs());
  w32(p + 24, g.refused());
  w32(p + 28, g.overruns());
  w32(p + 32, uint32_t(g.totalChargedUs() / 1000));
  // Ledger extension: what the last boot restored, the reservation per
  // record, and records stored and failed writes since boot.
  p[36] = uint8_t(governor.state());
  p[37] = 0;
  w16(p + 38, uint16_t(governor.reservationUs() / 1000UL));
  w32(p + 40, governor.writes());
  w32(p + 44, governor.failures());
  reply(AIRTIME, seq, p, AIRTIME_LEN);
}
int16_t retryAfterSeconds(uint32_t ms)
{
  const uint32_t s = ms == airtime::HourGovernor::kNever ? 32767 : (ms + 999) / 1000;
  return int16_t(s < 1 ? 1 : (s > 32767 ? 32767 : s));
}
#endif
void diagnostics(uint32_t seq)
{
  // Versioned by message type.  Keep LINK_STATUS at its published 36-byte
  // shape so existing hosts remain compatible.
  uint8_t p[40] = {};
  w32(p, c.usbFrames);
  w32(p + 4, c.usbAccepted);
  w32(p + 8, c.sendAccepted);
  w32(p + 12, c.txStarted);
  w32(p + 16, c.tx);
  w32(p + 20, c.rx);
  w32(p + 24, c.rxEventQueued);
  w32(p + 28, c.rxEventWritten);
  w32(p + 32, c.drops);
  w32(p + 36, qn);
  reply(DIAGNOSTICS, seq, p, sizeof(p));
}
void sendAir(const uint8_t* p, size_t pn, uint32_t seq)
{
  if (!ready)
  {
    error(seq, E_NOTREADY, 0, SEND);
    return;
  }
  if (rs == TRANSMITTING || pending)
  {
    error(seq, E_BUSY, 0, SEND);
    return;
  }
#if MOWGLI_LORA_AIRTIME_GOVERNED
  // Ask before building the packet, so that a refusal consumes no air
  // sequence. Every allowed request is charged, even if startTransmit fails.
  const uint32_t toaUs = airtime::loraTimeOnAirUs(18 + pn, SF, BW_HZ, CR, PREAMBLE_SYMBOLS);
  const uint32_t leaseUs = toaUs + AIRTIME_GUARD_US;
  // A send that needs a new ledger record stores it here, before anything
  // is transmitted; the lease timer starts after that write.
  const airtime::Decision decision = governor.begin(ledgerStorage, millis(), toaUs, leaseUs);
  if (decision != airtime::Decision::Allowed)
  {
    if (decision == airtime::Decision::Busy)
      error(seq, E_BUSY, 0, SEND);
    else
      error(seq, E_AIRTIME, retryAfterSeconds(governor.retryAfterMs(millis(), leaseUs)), SEND);
    return;
  }
  txLeaseUs = governor.governor().leaseUs();
#endif
  txPacket[0] = 'M';
  txPacket[1] = 'L';
  txPacket[2] = V;
  txPacket[3] = 1;
  txPacket[4] = txPacket[5] = 0;
  w32(txPacket + 6, boot);
  uint32_t a = airNext++;
  if (!a)
    a = airNext++;
  w32(txPacket + 10, a);
  w16(txPacket + 14, pn);
  memcpy(txPacket + 16, p, pn);
  w16(txPacket + 16 + pn, crc(txPacket, 16 + pn));
  // Establish state first: a fast DIO1 completion must not be cleared after TX
  // starts.
  irq = false;
  rs = TRANSMITTING;
  pending = true;
  txSession = session;
  txSeq = seq;
  txAir = a;
  txStart = micros();
  txStartedMillis = millis();
  int st = radio.startTransmit(txPacket, 18 + pn);
  if (st != RADIOLIB_ERR_NONE)
  {
    c.radio++;
    rs = DOWN;
#if MOWGLI_LORA_AIRTIME_GOVERNED
    // The radio may have started; charge it as a full transmission.
    governor.finish(millis(), micros() - txStart);
#endif
    pending = false;
    error(seq, E_RADIO, st, SEND);
    listen();
    return;
  }
  ++c.txStarted;
}
void handle(const uint8_t* b, size_t n)
{
  if (n < 18 || b[0] != 'M' || b[1] != 'U' || b[2] != V || b[4] || b[5] || r16(b + 14) + 18 != n ||
      r16(b + n - 2) != crc(b, n - 2))
  {
    c.usbBad++;
    return;
  }
  uint8_t t = b[3];
  uint32_t s = r32(b + 6), seq = r32(b + 10);
  uint16_t pn = r16(b + 14);
  const uint8_t* p = b + 16;
  if (!s || !seq)
  {
    c.usbBad++;
    return;
  }
  ++c.usbFrames;
  if (t == HELLO)
  {
    if (pn)
    {
      // Invalid HELLO is correlated but never changes the active session.
      errorFor(s, seq, E_BAD, 0, t);
      return;
    }
    if (active && s == session && pending)
    {
      // A same-session HELLO cannot erase a pending send's retry cache.
      error(seq, E_BUSY, 0, t, false);
      return;
    }
    if (!active || s != session)
      resetSession(s);
    else if (seq < lastSeq)
    {
      error(seq, E_STALE, 0, t, false);
      return;
    }
    else if (seq == lastSeq)
    {
      if (haveLast && n == lastReqN && !memcmp(b, lastReq, n))
        putQ(lastResp, lastRespN, false);
      else
        error(seq, E_REUSED, 0, t, false);
      return;
    }
    saveReq(b, n);
    lastSeq = seq;
    ++c.usbAccepted;
    info(seq);
    return;
  }
  if (!active || s != session)
  {
    errorFor(s, seq, E_WRONG, 0, t);
    return;
  }
  if (seq < lastSeq)
  {
    error(seq, E_STALE, 0, t, false);
    return;
  }
  if (seq == lastSeq)
  {
    if (pending)
    {
      error(seq, E_BUSY, 0, t, false);
      return;
    }
    if (haveLast && n == lastReqN && !memcmp(b, lastReq, n))
      putQ(lastResp, lastRespN, false);
    else
      error(seq, E_REUSED, 0, t, false);
    return;
  }
  if (pending)
  {
    error(seq, E_BUSY, 0, t, false);
    return;
  }
  saveReq(b, n);
  lastSeq = seq;
  haveLast = false;
  if (t == SEND)
  {
    if (!pn || pn > AM)
      error(seq, E_BAD, 0, t);
    else
    {
      ++c.usbAccepted;
      ++c.sendAccepted;
      sendAir(p, pn, seq);
    }
  }
  else if (t == GET_STATUS)
  {
    if (pn)
      error(seq, E_BAD, 0, t);
    else
    {
      ++c.usbAccepted;
      status(seq);
    }
  }
  else if (t == GET_DIAGNOSTICS)
  {
    if (pn)
      error(seq, E_BAD, 0, t);
    else
    {
      ++c.usbAccepted;
      diagnostics(seq);
    }
  }
  else if (t == GET_RADIO_CONFIG)
  {
    if (pn)
      error(seq, E_BAD, 0, t);
    else
    {
      ++c.usbAccepted;
      radioConfig(seq);
    }
  }
#if MOWGLI_LORA_AIRTIME_GOVERNED
  else if (t == GET_AIRTIME)
  {
    if (pn)
      error(seq, E_BAD, 0, t);
    else
    {
      ++c.usbAccepted;
      airtimeStatus(seq);
    }
  }
#endif
  else
    error(seq, E_UNSUPPORTED, 0, t);
}
void usbTask()
{
  while (Serial.available())
  {
    int x = Serial.read();
    if (x < 0)
      break;
    uint8_t z = uint8_t(x);
    if (!z)
    {
      if (!over && inN)
      {
        uint8_t b[UD];
        size_t n;
        if (dec(in, inN, b, &n))
          handle(b, n);
        else
          c.usbBad++;
      }
      inN = 0;
      over = false;
      continue;
    }
    if (over)
      continue;
    if (inN == sizeof(in))
    {
      over = true;
      c.usbBad++;
    }
    else
      in[inN++] = z;
  }
}
bool startRadio()
{
#ifdef MOWGLI_LORA_BAND_2G4
  // The front end must be under control before the first transmission.
  radio.setRfSwitchPins(FEM_RX_PIN, FEM_TX_PIN);
  // High sensitivity mode: datasheet sensitivity is 2 dB better for about
  // 0.7 mA more receive current.  The register keeps its value in standby.
  return radio.begin(FREQ_MHZ, BW_KHZ, SF, CR, RADIOLIB_SX128X_SYNC_WORD_PRIVATE, CHIP_POWER,
                     PREAMBLE_SYMBOLS) == RADIOLIB_ERR_NONE &&
         radio.setCRC(2) == RADIOLIB_ERR_NONE &&
         radio.setHighSensitivityMode(true) == RADIOLIB_ERR_NONE;
#else
  // Rx boosted gain: the SX1262 resets to power-saving gain (register 0x08AC =
  // 0x94); boosted (0x96) gives the datasheet sensitivity for about 1 mA more
  // receive current. RadioLib re-applies it after recalibration once set.
  return radio.begin(FREQ_MHZ, BW_KHZ, SF, CR, RADIOLIB_SX126X_SYNC_WORD_PRIVATE, CHIP_POWER,
                     PREAMBLE_SYMBOLS, 1.8, false) == RADIOLIB_ERR_NONE &&
         radio.setCRC(true) == RADIOLIB_ERR_NONE &&
         radio.setDio2AsRfSwitch(true) == RADIOLIB_ERR_NONE &&
         radio.setRxBoostedGainMode(true) == RADIOLIB_ERR_NONE;
#endif
}
void setup()
{
  Serial.begin(115200);
  uint32_t d = millis() + 2000;
  while (!Serial && millis() < d)
    delay(10);
  boot = esp_random();
  if (!boot)
    boot = 1;
  airNext = esp_random();
  if (!airNext)
    airNext = 1;
#if MOWGLI_LORA_AIRTIME_GOVERNED
  // Restore the airtime ledger, or start the one-hour warm-up.
  governor.restore(ledgerStorage, millis());
#endif
  SPI.begin(SCK_PIN, MISO_PIN, MOSI_PIN, NSS_PIN);
  protocolSelfTestPassed = protocolSelfTest();
  if (!protocolSelfTestPassed)
  {
    ++c.radio;
    return;
  }
  if (startRadio())
  {
    ready = true;
    radio.setDio1Action(isr);
    listen();
  }
  else
    c.radio++;
}
void loop()
{
#if MOWGLI_LORA_AIRTIME_GOVERNED
  governor.advance(millis());
#endif
  usbTask();
  radioTask();
  txWatchdog();
  flush();
}
