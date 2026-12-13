# SPDX-License-Identifier: GPL-3.0-only
"""A FIT activity file for one saved session: what intervals.icu and Strava receive.

Made from the session's summary (sessions.build_record) and its strokes
(sessions.read_strokes), with fit-tool (https://bitbucket.org/stagescycling/python_fit_tool,
BSD). Contents:

- one record per stroke: time, distance, speed, power, stroke rate (cadence and cadence256),
  stroke count, heart rate (when the bridge had a strap) and metres per stroke; and, as the
  Rowing Data Standard's developer fields (RECORD_FIELDS), the handle's travel (drive length),
  drive and recovery times as the coach times them (seat sensor; else a SmartRow handle's
  stroke time or the pulley's calibrated drive flag), the
  stroke's work, its average and peak force, where the peak lands and the force curve;
- laps: each interval the coach found, and the steady rowing between them, so the
  efforts show up as laps (intervals) in intervals.icu and Strava;
- the session: indoor rowing, with totals (calories by Concept2's formula, activity.calories) and averages.
"""

from __future__ import annotations

import time
import uuid

from fit_tool.base_type import BaseType
from fit_tool.developer_field import DeveloperField
from fit_tool.fit_file_builder import FitFileBuilder
from fit_tool.profile.messages.activity_message import ActivityMessage
from fit_tool.profile.messages.developer_data_id_message import DeveloperDataIdMessage
from fit_tool.profile.messages.device_info_message import DeviceInfoMessage
from fit_tool.profile.messages.event_message import EventMessage
from fit_tool.profile.messages.field_description_message import FieldDescriptionMessage
from fit_tool.profile.messages.file_id_message import FileIdMessage
from fit_tool.profile.messages.lap_message import LapMessage
from fit_tool.profile.messages.record_message import RecordMessage
from fit_tool.profile.messages.session_message import SessionMessage
from fit_tool.profile.profile_type import (
    Activity, Event, EventType, FileType, Intensity, LapTrigger, Manufacturer, SessionTrigger, Sport, SubSport,
)

from .activity import calories, lap_strokes, laps, stroke_work_j  # noqa: E402,F401 (laps: also used by tests)
from .coach import drive_end, peak_position  # noqa: E402
from .rhythm import stroke_rhythm  # noqa: E402

# Per-stroke rowing data as developer fields, as the Rowing Data Standard lays them out (Rowing Industry
# Trade Association, github.com/Rowing-Industry-Trade-Association/rowing-data-standard, v1.0-RC; the work of
# Concept2, CrewNerd, Nielsen-Kellerman, MoveLab, Rowsandall and Open Rowing Monitor): its application id,
# protocol version and field ids, so a reader that knows the standard (intervals.icu among them) gets the
# rowing detail. Field number, name, base type, scale, units, array size; stored as value x scale.
# The SmartRow samples force at fixed distances along the handle's travel, so the curve's abscissa is
# handle distance (type 2), its spacing the drive length over the samples between catch and finish.
FORCE_POINTS = 24
RECORD_FIELDS = [
    (0, "DriveLength", BaseType.UINT16, 1, "mm", 1),
    (1, "StrokeDriveTime", BaseType.UINT16, 1, "ms", 1),
    (3, "StrokeRecoveryTime", BaseType.UINT16, 1, "ms", 1),
    (6, "AverageDriveForce", BaseType.UINT16, 10, "N", 1),
    (7, "PeakDriveForce", BaseType.UINT16, 10, "N", 1),
    (17, "PeakForcePositionNorm", BaseType.UINT16, 1, "", 1),  # 0-10000: ten-thousandths of the drive
    (19, "StrokeWork", BaseType.UINT16, 1, "J", 1),  # the whole stroke cycle
    (90, "InstrokeAbscissaType", BaseType.UINT8, 1, "", 1),
    (91, "InstrokeSampleInterval", BaseType.UINT16, 1, "mm", 1),
    (92, "InstrokePointCount", BaseType.UINT8, 1, "", 1),
    (60, "HandleForceCurve", BaseType.UINT16, 10, "N", FORCE_POINTS),
]
SESSION_FIELDS = [(10, "RecordingStrategy", BaseType.UINT8, 1, "", 1)]  # 1: one record per stroke
STROKE_BOUNDARY = 1
ABSCISSA_HANDLE_DISTANCE = 2
STANDARD_APPLICATION_ID = uuid.UUID("89e86158-6d47-5c98-9d46-7d29437f27b9")  # uuid5(DNS, "rowingdata")
STANDARD_PROTOCOL_VERSION = 1

PRODUCT = 0x5352  # "SR": SmartRowBridge, under the "development" manufacturer id
SOFTWARE_VERSION = 1.0
FIT_EPOCH = 631065600  # 1989-12-31T00:00:00Z


def _ms(epoch_s: float) -> int:
    return round(epoch_s * 1000)


def _stats(strokes: list[dict]) -> dict:
    powers = [s["power_w"] for s in strokes]
    hrs = [s["heart_rate"] for s in strokes if s.get("heart_rate")]
    rates = [s["spm"] for s in strokes]
    return {
        "avg_power": round(sum(powers) / len(powers)) if powers else None,
        "max_power": round(max(powers)) if powers else None,
        "avg_hr": round(sum(hrs) / len(hrs)) if hrs else None,
        "max_hr": max(hrs) if hrs else None,
        "avg_rate": round(sum(rates) / len(rates)) if rates else None,
        "max_rate": round(max(rates)) if rates else None,
    }


def build(record: dict, strokes: list[dict]) -> bytes:
    """The FIT file for a saved session with its strokes."""
    if not strokes:
        raise ValueError("no strokes saved for this session")
    from .sessions import distance_offset
    t0 = float(record["started_at"])  # wall time of the first stroke
    t_end = t0 + strokes[-1]["t"]
    offset = distance_offset([s["distance_m"] for s in strokes])  # the session starts at 0 m
    b = FitFileBuilder(auto_define=True, min_string_size=50)

    fid = FileIdMessage()
    fid.type = FileType.ACTIVITY
    fid.manufacturer = Manufacturer.DEVELOPMENT.value
    fid.product = PRODUCT
    fid.serial_number = int(t0) & 0xFFFFFFFF
    fid.time_created = _ms(t0)
    b.add(fid)

    dev = DeviceInfoMessage()
    dev.timestamp = _ms(t0)
    dev.manufacturer = Manufacturer.DEVELOPMENT.value
    dev.product = PRODUCT
    dev.software_version = SOFTWARE_VERSION
    dev.product_name = "SmartRowBridge"
    b.add(dev)

    with_curves = any(s.get("force_n") for s in strokes)
    dd = DeveloperDataIdMessage()
    dd.developer_data_index = 0
    dd.application_id = list(STANDARD_APPLICATION_ID.bytes)
    dd.application_version = STANDARD_PROTOCOL_VERSION
    b.add(dd)
    for num, name, base_type, scale, units, size in RECORD_FIELDS + SESSION_FIELDS:
        fd = FieldDescriptionMessage()
        fd.developer_data_index = 0
        fd.field_definition_number = num
        fd.fit_base_type_id = base_type.value
        fd.field_name = name
        fd.scale = scale
        fd.units = units
        if size > 1:
            fd.array = size
        b.add(fd)

    start = EventMessage()
    start.timestamp = _ms(t0)
    start.event = Event.TIMER
    start.event_type = EventType.START
    b.add(start)

    prev_t, prev_d = None, None
    for n, s in enumerate(strokes):
        r = RecordMessage()
        t = t0 + s["t"]
        r.timestamp = _ms(t)
        r.distance = float(max(0, s["distance_m"] - offset))
        if s["power_w"] > 0:  # the pulley's own pace, as power (Concept2: W = 2.8 / (s/m)^3)
            r.speed = (s["power_w"] / 2.8) ** (1 / 3)
        elif prev_t is not None and t > prev_t:
            r.speed = max(0.0, (s["distance_m"] - prev_d) / (t - prev_t))
        r.power = round(s["power_w"])
        r.cadence = round(s["spm"])
        r.cadence256 = s["spm"]  # the rate to a fraction (the standard: always with cadence)
        r.total_cycles = n + 1
        if s.get("heart_rate"):
            r.heart_rate = int(s["heart_rate"])
        if prev_d is not None and s["distance_m"] > prev_d:
            r.cycle_length16 = s["distance_m"] - prev_d  # metres per stroke (the handle's travel: DriveLength)
        fields = _stroke_fields(s, with_curves, strokes[n - 1] if n else None)
        if fields:
            r.developer_fields = fields
        b.add(r)
        prev_t, prev_d = t, s["distance_m"]

    lap_list = laps(record, strokes)
    per_lap = lap_strokes(lap_list, strokes)
    prev_end_d = 0.0
    for n, (lap, inside) in enumerate(zip(lap_list, per_lap)):
        st = _stats(inside)
        m = LapMessage()
        m.message_index = n
        m.timestamp = _ms(t0 + lap["end"])
        m.start_time = _ms(t0 + lap["start"])
        m.event = Event.LAP
        m.event_type = EventType.STOP
        m.lap_trigger = LapTrigger.SESSION_END if n == len(lap_list) - 1 else LapTrigger.MANUAL
        m.sport = Sport.ROWING
        m.sub_sport = SubSport.INDOOR_ROWING
        # Efforts (Moderate and above): interval; the rowing before the first: warm-up; after the
        # last: cool-down; in between: recovery. Work intervals stand out, as in a workout file.
        m.intensity = (Intensity.INTERVAL if lap["interval"] else
                       Intensity.WARMUP if n == 0 else
                       Intensity.COOLDOWN if n == len(lap_list) - 1 else Intensity.RECOVERY)
        m.total_elapsed_time = lap["end"] - lap["start"]
        m.total_timer_time = lap["end"] - lap["start"]
        end_d = float(max(0, inside[-1]["distance_m"] - offset)) if inside else prev_end_d
        m.total_distance = end_d - prev_end_d  # laps add up to the session's distance
        prev_end_d = end_d
        m.total_cycles = len(inside)
        m.total_calories = calories(stroke_work_j(inside), lap["end"] - lap["start"])
        _set_averages(m, st)
        b.add(m)

    stop = EventMessage()
    stop.timestamp = _ms(t_end)
    stop.event = Event.TIMER
    stop.event_type = EventType.STOP_ALL
    b.add(stop)

    st = _stats(strokes)
    sess = SessionMessage()
    sess.message_index = 0
    sess.timestamp = _ms(t_end)
    sess.start_time = _ms(t0)
    sess.event = Event.SESSION
    sess.event_type = EventType.STOP
    sess.trigger = SessionTrigger.ACTIVITY_END
    sess.sport = Sport.ROWING
    sess.sub_sport = SubSport.INDOOR_ROWING
    sess.total_elapsed_time = t_end - t0
    sess.total_timer_time = t_end - t0
    sess.total_distance = float(max(0, strokes[-1]["distance_m"] - offset))
    sess.total_cycles = len(strokes)
    sess.total_calories = calories(stroke_work_j(strokes), t_end - t0)
    sess.first_lap_index = 0
    sess.num_laps = len(lap_list)
    sess.developer_fields = [_field(*SESSION_FIELDS[0], STROKE_BOUNDARY)]
    _set_averages(sess, st)
    b.add(sess)

    act = ActivityMessage()
    act.timestamp = _ms(t_end)
    act.total_timer_time = t_end - t0
    act.num_sessions = 1
    # Local time of day, in FIT's seconds since 1989-12-31 (fit-tool doesn't convert this field).
    act.local_timestamp = round(t_end + time.localtime(t_end).tm_gmtoff - FIT_EPOCH)
    act.type = Activity.MANUAL
    act.event = Event.ACTIVITY
    act.event_type = EventType.STOP
    b.add(act)
    return b.build().to_bytes()


# A saved stroke as a coach stroke-log row (rhythm.stroke_rhythm / phases.durations read it by position).
ROW_KEYS = ("t", "distance_m", "power_w", "spm", "heart_rate", "length_cm", "force_n", "drive_s",
            "flag_drive_s", "flag_recovery_s", "flag_on_t", "flag_off_t", "catch_t", "legs_flat_t", "knees_t")


def _row(stroke: dict | None) -> tuple | None:
    return None if stroke is None else tuple(stroke.get(k) or 0 for k in ROW_KEYS)


def stroke_times(stroke: dict, prev: dict | None = None) -> tuple[float | None, float | None]:
    """(drive s, recovery s) of a stroke, timed as the coach and the stroke parts card time it
    (rhythm.stroke_rhythm): the seat sensor's (catch to finish; the recovery from the previous
    finish to this catch) when the seat saw the stroke, else a SmartRow handle's drive time with
    the rest of the stroke time as recovery, else the pulley's drive flag with its calibrated catch
    lag. Not the raw flag: it comes on only once the handle is loaded, so it leaves out the start
    of the drive (about 0.35 s at 17 spm). (None, None) when not known."""
    got = stroke_rhythm(_row(stroke), _row(prev))
    return (got[0], got[1]) if got else (None, None)


def _field(num: int, name: str, base_type, scale: int, units: str, size: int, value) -> DeveloperField:
    field = DeveloperField(field_id=num, name=name, base_type=base_type, scale=scale, offset=0, units=units,
                           developer_data_index=0, size=base_type.size * size, growable=size > 1)
    top = (2 ** (8 * base_type.size) - 2) / scale  # the type's invalid value means "no data": never written
    for i, v in enumerate(value if isinstance(value, list) else [value]):
        field.set_value(i, max(0.0, min(float(v), top)))
    return field


def _stroke_fields(stroke: dict, with_curves: bool, prev: dict | None = None) -> list[DeveloperField]:
    """The stroke's rowing detail as the standard's developer fields (RECORD_FIELDS); a value not measured
    is left out (the standard: omit, never a placeholder)."""
    values = {}
    length_mm = (stroke.get("length_cm") or 0) * 10
    if length_mm:
        values[0] = length_mm
    drive, recovery = stroke_times(stroke, prev)
    if drive is not None:
        values[1], values[3] = round(drive * 1000), round(recovery * 1000)
    if stroke.get("power_w") and stroke.get("spm"):
        values[19] = stroke["power_w"] * min(60.0 / stroke["spm"], 10.0)
    if with_curves and stroke.get("force_n"):
        force = list(stroke["force_n"])[:FORCE_POINTS]
        force += [0] * (FORCE_POINTS - len(force))
        count = drive_end(force) + 1
        curve = force[:count]
        values.update({
            6: sum(curve) / count if count else 0,
            7: max(curve) if curve else 0,
            17: peak_position(force) * 100,
        })
        # The curve only with its axis (the standard: always together): the handle positions, catch to
        # finish evenly spaced, need the stroke's length, which some SmartRow devices don't record.
        if length_mm and count > 1:
            values.update({90: ABSCISSA_HANDLE_DISTANCE, 91: length_mm / (count - 1), 92: count,
                           60: curve + [0] * (FORCE_POINTS - count)})  # InstrokePointCount: how many are the curve
    out = []
    for num, name, base_type, scale, units, size in RECORD_FIELDS:
        if num in values:
            value = values[num]
            out.append(_field(num, name, base_type, scale, units, size, value))
    return out


def _set_averages(m, st: dict) -> None:
    if st["avg_power"] is not None:
        m.avg_power = st["avg_power"]
        m.max_power = st["max_power"]
    if st["avg_hr"] is not None:
        m.avg_heart_rate = st["avg_hr"]
        m.max_heart_rate = st["max_hr"]
    if st["avg_rate"] is not None:
        m.avg_cadence = st["avg_rate"]
        m.max_cadence = st["max_rate"]
