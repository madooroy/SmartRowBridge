"""Bluetooth Fitness Machine Service (FTMS 1.0) encoding for a rower."""

from __future__ import annotations

import dataclasses
import time
import struct

from .protocol import RowingMetrics

FTMS_SERVICE_UUID_16 = 0x1826
FEATURE_UUID_16 = 0x2ACC
ROWER_DATA_UUID_16 = 0x2AD1
TRAINING_STATUS_UUID_16 = 0x2AD3
CONTROL_POINT_UUID_16 = 0x2AD9
MACHINE_STATUS_UUID_16 = 0x2ADA

# Rower Data flags. Bit 0 ("More Data") cleared means Stroke Rate + Stroke Count are present.
_TOTAL_DISTANCE = 1 << 2
_INSTANT_PACE = 1 << 3
_AVERAGE_PACE = 1 << 4
_INSTANT_POWER = 1 << 5
_AVERAGE_POWER = 1 << 6
_HEART_RATE = 1 << 9
_ELAPSED_TIME = 1 << 11
ROWER_DATA_FLAGS = (
    _TOTAL_DISTANCE | _INSTANT_PACE | _AVERAGE_PACE | _INSTANT_POWER | _AVERAGE_POWER | _ELAPSED_TIME
)

# Fitness Machine Feature bits.
_FEAT_CADENCE = 1 << 1
_FEAT_TOTAL_DISTANCE = 1 << 2
_FEAT_PACE = 1 << 5
_FEAT_HEART_RATE = 1 << 10
_FEAT_ELAPSED_TIME = 1 << 12
_FEAT_POWER = 1 << 14
MACHINE_FEATURES = _FEAT_CADENCE | _FEAT_TOTAL_DISTANCE | _FEAT_PACE | _FEAT_ELAPSED_TIME | _FEAT_POWER

_MACHINE_TYPE_ROWER = 1 << 4

# Control point.
_CP_RESPONSE = 0x80
_CP_SUCCESS = 0x01
_CP_NOT_SUPPORTED = 0x02
CP_REQUEST_CONTROL, CP_RESET, CP_START, CP_STOP = 0x00, 0x01, 0x07, 0x08
_CP_ACCEPTED = frozenset({CP_REQUEST_CONTROL, CP_RESET, CP_START, CP_STOP})

# Fitness Machine Status (0x2ADA) op codes, sent when the control point changes something.
MS_RESET = 0x01
MS_STOPPED_OR_PAUSED = 0x02  # parameter: 0x01 stopped, 0x02 paused
MS_STARTED = 0x04

TRAINING_STATUS_IDLE = bytes([0x00, 0x01])


def _clamp(value: float, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(round(value))))


def encode_rower_data(m: RowingMetrics, heart_rate: bool = False) -> bytes:
    """Rower Data (0x2AD1). With heart_rate and a reading, the heart rate field is included."""
    with_hr = heart_rate and m.heart_rate_bpm > 0
    flags = ROWER_DATA_FLAGS | (_HEART_RATE if with_hr else 0)
    return (
        struct.pack(
            "<HBH",
            flags,
            _clamp(m.stroke_rate_spm * 2, 0, 0xFF),  # 0.5 stroke/min resolution
            _clamp(m.stroke_count, 0, 0xFFFF),
        )
        + _clamp(m.distance_m, 0, 0xFFFFFF).to_bytes(3, "little")
        # Fields follow flag-bit order: inst pace, avg pace, inst power, avg power, [heart rate], elapsed.
        + struct.pack(
            "<HHhh",
            _clamp(m.pace_s_per_500m, 0, 0xFFFF),
            _clamp(m.avg_pace_s_per_500m, 0, 0xFFFF),
            _clamp(m.power_w, -0x8000, 0x7FFF),
            _clamp(m.avg_power_w, -0x8000, 0x7FFF),
        )
        + (bytes([_clamp(m.heart_rate_bpm, 0, 0xFF)]) if with_hr else b"")
        + struct.pack("<H", _clamp(m.elapsed_s, 0, 0xFFFF))
    )


def encode_features(heart_rate: bool = False) -> bytes:
    return struct.pack("<II", MACHINE_FEATURES | (_FEAT_HEART_RATE if heart_rate else 0), 0)


def advertising_service_data() -> bytes:
    """FTMS service data: flags (machine available) + machine type (rower)."""
    return bytes([0x01]) + struct.pack("<H", _MACHINE_TYPE_ROWER)


def control_point_response(request: bytes) -> bytes | None:
    if not request:
        return None
    op = request[0]
    result = _CP_SUCCESS if op in _CP_ACCEPTED else _CP_NOT_SUPPORTED
    return bytes([_CP_RESPONSE, op, result])


def machine_status(request: bytes) -> bytes | None:
    """The Fitness Machine Status to notify after an accepted control point request, or None."""
    if not request:
        return None
    op = request[0]
    if op == CP_RESET:
        return bytes([MS_RESET])
    if op == CP_START:
        return bytes([MS_STARTED])
    if op == CP_STOP:
        return bytes([MS_STOPPED_OR_PAUSED, request[1] if len(request) > 1 and request[1] in (1, 2) else 0x01])
    return None


LEAVE_GRACE_S = 30.0  # a fitness app gone this long: its Reset and carried totals end


class Totals:
    """What a fitness app is sent: the pulley's totals (distance, strokes, elapsed time and their
    averages), adjusted two ways, only in the FTMS output (the coach, the sessions and the SmartRow
    app are not affected):

    - after an app's Reset (FTMS control point 0x01) they count from the moment it asked;
    - when the pulley's own totals start over while a fitness app is still following (the pulley was
      let go of while idle and woke up again, or the SmartRow app began a new workout), they carry on
      from where they were instead of jumping back to 0. With no fitness app subscribed, the pulley's
      totals pass through as they are.
    """

    FIELDS = ("distance_m", "stroke_count", "elapsed_s")

    def __init__(self) -> None:
        self.active = False  # adjusting (after a reset or a carried-over restart)
        self.base = dict.fromkeys(self.FIELDS, 0)  # subtracted: the pulley's totals at the reset (0 after a restart)
        self.carry = dict.fromkeys(self.FIELDS, 0)  # added: what was already sent before the pulley started over
        self._prev: RowingMetrics | None = None  # the pulley's totals last time
        self._last_sent = dict.fromkeys(self.FIELDS, 0)
        self._left_at: float | None = None  # when the last fitness app stopped following
        self._power_sum = 0.0
        self._power_n = 0
        self._last_count = 0

    def _clear(self) -> None:
        self.active = False
        self.base, self.carry = dict.fromkeys(self.FIELDS, 0), dict.fromkeys(self.FIELDS, 0)
        self._power_sum, self._power_n = 0.0, 0

    def reset(self, m: RowingMetrics) -> None:
        self.active = True
        self.base = {f: getattr(m, f) for f in self.FIELDS}
        self.carry = dict.fromkeys(self.FIELDS, 0)
        self._power_sum, self._power_n, self._last_count = 0.0, 0, m.stroke_count

    def view(self, m: RowingMetrics, carry_over: bool = False) -> RowingMetrics:
        """carry_over: a fitness app is following now. When none has been for LEAVE_GRACE_S, a Reset
        is over too, so the next app gets the pulley's own totals (an app that drops and comes back
        within that keeps its own)."""
        prev, self._prev = self._prev, dataclasses.replace(m)
        now = time.monotonic()
        if carry_over:
            self._left_at = None
        elif self.active and prev is not None:
            if self._left_at is None:
                self._left_at = now
            elif now - self._left_at >= LEAVE_GRACE_S:
                self._clear()
        # The fields don't start over together (distance comes with every record, elapsed with 'a',
        # the stroke count with 'd'), so each is carried on its own, as it drops.
        for f in self.FIELDS:
            if prev is None or getattr(m, f) >= getattr(prev, f):
                continue
            if not carry_over:
                self._clear()
                break
            if not self.active:  # carrying from here: the average so far, and no stroke counted twice
                self._last_count = prev.stroke_count
                if not self._power_n and prev.avg_power_w and prev.stroke_count:
                    self._power_sum, self._power_n = float(prev.avg_power_w) * prev.stroke_count, prev.stroke_count
            self.carry[f], self.base[f], self.active = self._last_sent[f], 0, True
            if f == "stroke_count":
                self._last_count = 0  # strokes since the pulley started over
        if not self.active:
            self._last_sent = {f: getattr(m, f) for f in self.FIELDS}
            return m
        if m.stroke_count != self._last_count:  # one power reading per stroke
            self._last_count = m.stroke_count
            self._power_sum += m.power_w
            self._power_n += 1
        sent = self._sent(m)
        self._last_sent = {f: getattr(sent, f) for f in self.FIELDS}
        return sent

    def _sent(self, m: RowingMetrics) -> RowingMetrics:
        b, c = self.base, self.carry
        total = {f: c[f] + max(0, getattr(m, f) - b[f]) for f in self.FIELDS}
        distance, elapsed = total["distance_m"], total["elapsed_s"]
        return dataclasses.replace(
            m, distance_m=distance, stroke_count=total["stroke_count"], elapsed_s=elapsed,
            avg_pace_s_per_500m=(elapsed * 500.0 / distance) if distance > 0 else 0,
            avg_power_w=(self._power_sum / self._power_n) if self._power_n else 0)
