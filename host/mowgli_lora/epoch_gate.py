"""Robot-side epoch gate: forward MSM observations only as complete epochs.

One receiver epoch is one MSM per constellation with the same station and
epoch time; every MSM but the last has the multiple-message bit (DF393) set.
Each RTCM frame crosses the radio on its own, so an epoch can arrive with some
constellations missing.  The RTKLIB study in
``docs/research/RTK_CORRECTION_SIM.md`` found such partial epochs to be the one
harmful kind of loss (fewer fixes and wrong fixes), while dropping every
incomplete epoch kept the fix and gave no wrong fix.  A wrong fix is worse than
a lost epoch on a mower, so the gate drops every epoch it cannot show to be
complete.

Holding and release
-------------------

MSMs are held per epoch, keyed by station ID and GPS time of day, so all
constellations of one epoch share a key.  The MSM with DF393 clear ends the
epoch: the held frames are then released together, in arrival order, if the
epoch is complete; otherwise all of them are dropped.  An epoch is dropped as

``next_epoch``
    an MSM of another epoch arrived before the end mark;
``timeout``
    no end mark arrived before the oldest held frame reached the link's
    freshness limit, ``RTCM_TRANSPORT_TTL_MS`` from its source time.  The base
    sends nothing older and the robot accepts no older fragment, and a frame
    that old may not be released anyway, so waiting longer cannot help;
``stale``
    the end mark arrived, but the oldest held frame is already that old;
``gap``
    a downlink frame is missing between the epoch's first MSM and its end mark
    (see `Message IDs`_);
``missing_constellation``
    an expected constellation has no MSM with satellites in the epoch (see
    `Expected constellations`_);
``startup``
    frames may have been lost just before the epoch's first MSM, and no epoch
    has yet been seen whole, so the expected set cannot rule out a lost
    leading MSM.

Frames other than MSMs, and MSMs whose header cannot be parsed, pass at once
and are never held.  An MSM of the epoch that was just released or dropped is
dropped (``late``): it would reach the receiver as a separate partial epoch.

Holding delays every MSM but the last by the rest of its epoch's time on air,
typically a few hundred milliseconds; the end mark itself passes without delay.
Receivers compute the correction age from the epoch time, so the age they
report includes the hold.  The source time of a held frame is the robot's
receive time minus the ``source_age_ms`` of the fragment that completed it
(the fragment's own airtime is not included, as before).

Message IDs
-----------

The base numbers every downlink message it transmits, RTCM frames and commands
alike, from one counter per sender session.  A frame lost on air, or abandoned
by the base after it was numbered, leaves a hole in the IDs the robot
receives.  A hole between the epoch's first MSM and its end mark means part of
the epoch may be missing, whichever message it was: that needs no history.  A
hole just before the first MSM is ambiguous (the lost frame may have been the
epoch's first MSM, or a 1005 or a frame of an earlier epoch); the expected set
decides.  Frames the base drops before numbering them, from a stale or full
queue, leave no hole; the expected set covers those as well.

Expected constellations
-----------------------

- A constellation joins the expected set as soon as an MSM with satellites
  arrives for it, whatever happens to that MSM's epoch.  Empty MSMs, such as
  the base filter's end mark, do not count.  This bootstraps the set from the
  first frames, and a constellation the base adds is expected at once.
- A constellation leaves the set after it is absent from
  ``REMOVE_AFTER_EPOCHS`` consecutive *gap-free* epochs: end mark received, and
  no hole in the IDs from the frame before the epoch through its end mark.
  Loss on air cannot produce such an epoch without the constellation, so
  random link loss, at any rate, never removes one.  The epoch that reaches
  the count is the first released without it: when the base stops sending a
  constellation, four epochs are dropped (4 s at 1 Hz, 20 s at a 5 s
  interval), well within the receivers' correction timeouts (60 s on the
  ZED-F9P, 120 s in the Universal GNSS Unicore profile).
- Frames the base drops before numbering them are invisible to the IDs.  If
  they hit one constellation independently with probability 0.3, five misses
  in a row occur in 0.3^5, about 0.24 %, of gap-free epochs; the constellation
  is expected again from the next MSM that carries it.
- Until the first gap-free epoch, only gap-free epochs are released.

Trade-offs: a constellation that the base sends in some epochs only makes the
gate drop the epochs without it, until five gap-free epochs in a row lack it.
While link loss is heavy, gap-free epochs are rarer, so a removal takes more
epochs.
"""

from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass, field

from tools.lora_usb.application import RTCM_TRANSPORT_TTL_MS

from .metrics import Metrics
from .rtcm import gps_time_of_day_ms, msm_constellation_level, parse_msm_header

#: The link's freshness limit; no held frame is released at or beyond it.
TTL_S = RTCM_TRANSPORT_TTL_MS / 1000
#: Consecutive gap-free epochs without a constellation before it is no longer
#: expected (see the module docstring).
REMOVE_AFTER_EPOCHS = 5
#: Consecutive dropped epochs that raise the ``rtcm_epoch_gate_blocking``
#: warning.  With four constellations and 30 % frame loss on air about one
#: epoch in four arrives whole, and twenty drops in a row happen by chance in
#: fewer than 0.5 % of streaks.
BLOCKING_AFTER_EPOCHS = 20
#: How many received message IDs to remember for gap checks, and the longest
#: span of IDs one epoch may cover.
ID_WINDOW = 256
MAX_EPOCH_SPAN = 64


def _following(message_id: int) -> int:
    """The base's next message ID; it skips 0 when the counter wraps."""
    return 1 if message_id == 0xFFFFFFFF else message_id + 1


def _preceding(message_id: int) -> int:
    return 0xFFFFFFFF if message_id <= 1 else message_id - 1


@dataclass
class _Held:
    raw: bytes
    arrived_at: float
    source_at: float
    #: ``None`` for an MSM without satellites.
    constellation: str | None


@dataclass
class _Epoch:
    key: tuple[int, int]
    session: int
    first_id: int
    frames: list[_Held] = field(default_factory=list)

    @property
    def oldest_source_at(self) -> float:
        return min(frame.source_at for frame in self.frames)


class EpochGate:
    """Hold each epoch's MSMs and release only complete epochs.

    ``push`` takes every reassembled RTCM frame and returns the frames to
    output now; ``note_frame`` takes the IDs of other downlink frames; ``poll``
    drops an epoch whose end mark can no longer arrive in time.
    """

    def __init__(self, metrics: Metrics) -> None:
        self.metrics = metrics
        self.expected: set[str] = set()
        #: True once a gap-free epoch has been seen.
        self.established = False
        self._misses: dict[str, int] = {}
        self._session: int | None = None
        self._ids: set[int] = set()
        self._id_order: deque[int] = deque()
        self._open: _Epoch | None = None
        self._finished: tuple[int, int] | None = None
        self._hold_max_ms = 0
        self._dropped_run = 0
        self._run_reasons: Counter[str] = Counter()
        self._publish()

    # -- inputs -------------------------------------------------------------

    def note_frame(self, session: int, message_id: int) -> None:
        """Record a decoded downlink frame that is not RTCM (a command)."""
        self._record(session, message_id)

    def push(
        self,
        raw: bytes,
        now: float,
        *,
        source_age_ms: int,
        session: int,
        message_id: int,
    ) -> list[bytes]:
        """Take one reassembled RTCM frame; return the frames to output now."""
        self._record(session, message_id)
        header = parse_msm_header(raw)
        if header is None:
            if msm_constellation_level(int.from_bytes(raw[3:5], "big") >> 4):
                self.metrics.add("rtcm_epoch_gate_frames_unparsed")
            return [raw]
        constellation = header.constellation if header.satellites else None
        if constellation is not None:
            self._present(constellation)
        key = (header.station_id, gps_time_of_day_ms(header))
        epoch = self._open
        if epoch is not None and epoch.key != key:
            self._drop(epoch, "next_epoch")
            epoch = None
        if epoch is None:
            if key == self._finished:
                self.metrics.add("rtcm_epoch_gate_frames_late")
                self.metrics.add("rtcm_epoch_gate_frames_dropped")
                self._publish()
                return []
            epoch = self._open = _Epoch(key, session, message_id)
        epoch.frames.append(_Held(raw, now, now - source_age_ms / 1000, constellation))
        released = (
            [] if header.multiple_message else self._close(epoch, now, message_id)
        )
        self._publish()
        return released

    def poll(self, now: float) -> None:
        epoch = self._open
        if epoch is not None and now - epoch.oldest_source_at >= TTL_S:
            self._drop(epoch, "timeout")
        self._publish()

    # -- message IDs ----------------------------------------------------------

    def _record(self, session: int, message_id: int) -> None:
        if session != self._session:
            # A new base session numbers from 1 again.
            self._session = session
            self._ids.clear()
            self._id_order.clear()
        if message_id not in self._ids:
            self._ids.add(message_id)
            self._id_order.append(message_id)
            if len(self._id_order) > ID_WINDOW:
                self._ids.discard(self._id_order.popleft())

    def _gaps(self, epoch: _Epoch, closing_id: int) -> tuple[bool, bool]:
        """``(before, inside)``: holes in the IDs around and within ``epoch``.

        Called at the end mark.  A command the base sends between two
        fragments of an RTCM frame is received before that frame completes,
        so every ID up to the end mark that will arrive has arrived.
        """
        if epoch.session != self._session:
            return True, True
        before = _preceding(epoch.first_id) not in self._ids
        message_id = epoch.first_id
        for _ in range(MAX_EPOCH_SPAN):
            if message_id not in self._ids:
                return before, True
            if message_id == closing_id:
                return before, False
            message_id = _following(message_id)
        return before, True

    # -- expected constellations ----------------------------------------------

    def _present(self, constellation: str) -> None:
        self._misses[constellation] = 0
        if constellation not in self.expected:
            self.expected.add(constellation)
            self.metrics.add("rtcm_epoch_gate_constellations_added")

    def _absent_from_whole_epoch(self, present: set[str]) -> None:
        for constellation in sorted(self.expected - present):
            misses = self._misses.get(constellation, 0) + 1
            self._misses[constellation] = misses
            if misses >= REMOVE_AFTER_EPOCHS:
                self.expected.discard(constellation)
                del self._misses[constellation]
                self.metrics.add("rtcm_epoch_gate_constellations_removed")

    # -- decisions --------------------------------------------------------------

    def _close(self, epoch: _Epoch, now: float, closing_id: int) -> list[bytes]:
        gap_before, gap_inside = self._gaps(epoch, closing_id)
        present = {f.constellation for f in epoch.frames if f.constellation}
        if not (gap_before or gap_inside):
            self.established = True
            self._absent_from_whole_epoch(present)
        if gap_inside:
            reason = "gap"
        elif self.expected - present:
            reason = "missing_constellation"
        elif gap_before and not self.established:
            reason = "startup"
        elif now - epoch.oldest_source_at >= TTL_S:
            reason = "stale"
        else:
            return self._release(epoch, now)
        self._drop(epoch, reason)
        return []

    def _release(self, epoch: _Epoch, now: float) -> list[bytes]:
        self._open, self._finished = None, epoch.key
        hold_ms = round(1000 * (now - epoch.frames[0].arrived_at))
        self._hold_max_ms = max(self._hold_max_ms, hold_ms)
        self.metrics.add("rtcm_epoch_gate_epochs_released")
        self.metrics.add("rtcm_epoch_gate_frames_released", len(epoch.frames))
        self.metrics.add("rtcm_epoch_gate_hold_ms_total", hold_ms)
        self.metrics.set("rtcm_epoch_gate_hold_last_ms", hold_ms)
        self.metrics.set("rtcm_epoch_gate_hold_max_ms", self._hold_max_ms)
        self._dropped_run = 0
        self._run_reasons.clear()
        return [frame.raw for frame in epoch.frames]

    def _drop(self, epoch: _Epoch, reason: str) -> None:
        self._open, self._finished = None, epoch.key
        self.metrics.add("rtcm_epoch_gate_epochs_dropped")
        self.metrics.add(f"rtcm_epoch_gate_epochs_dropped_{reason}")
        self.metrics.add("rtcm_epoch_gate_frames_dropped", len(epoch.frames))
        self._dropped_run += 1
        self._run_reasons[reason] += 1

    def _publish(self) -> None:
        held = 0 if self._open is None else len(self._open.frames)
        self.metrics.set("rtcm_epoch_gate_held_frames", held)
        self.metrics.set("rtcm_epoch_gate_expected_constellations", len(self.expected))
        self.metrics.set_detail(
            "rtcm_epoch_gate",
            {
                "expected_constellations": sorted(self.expected),
                "established": self.established,
            },
        )
        if self._dropped_run >= BLOCKING_AFTER_EPOCHS:
            reasons = ", ".join(
                f"{reason} {count}" for reason, count in self._run_reasons.most_common()
            )
            self.metrics.set_warning(
                "rtcm_epoch_gate_blocking",
                f"the last {self._dropped_run} MSM epochs were all dropped as "
                f"incomplete ({reasons}); no corrections reach the receiver. "
                "Check the link loss and that the base stream marks the last "
                "MSM of each epoch (multiple-message bit clear)",
            )
        else:
            self.metrics.set_warning("rtcm_epoch_gate_blocking", None)
