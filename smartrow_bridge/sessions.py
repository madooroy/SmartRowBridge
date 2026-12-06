# SPDX-License-Identifier: GPL-3.0-only
"""Saved session summaries: one small JSON file per rowing session, for the web page's summary.

The bridge calls SessionRecorder.update() once a second (from its status loop). It
writes the coach's session summary (coach.IntervalCoach.session_summary) plus the
pulley's own totals to <directory>/<id>.json:

- when an interval ends, so nothing is lost if the Pi is switched off mid-session;
- every few minutes while rowing, to keep the totals current;
- once the session is over (no stroke for END_AFTER_S), marked "complete".

The id is the session's start time, e.g. 2026-10-27T0702. Beside it, <id>.strokes.json
holds every stroke (time, distance, power, rate, heart rate, length), from which the
session's activity file is made for uploads (fitfile.py). With the optional seat sensor,
<id>.seat.csv holds the seat's position about 100 times a second (seat.py). Only the newest
KEEP sessions are kept. The files are world-readable, so the web page (a separate, unprivileged
service) can read them; nothing else about the bridge depends on them.

If the bridge is stopped (shutdown, restart), the session is saved as complete there and
then (SessionRecorder.close). If the Pi loses power instead, the file keeps what the last
write had; uploads.py treats it as finished once it has gone untouched long enough.
"""

from __future__ import annotations

import json
import logging
import os
import re
import statistics
import time
from datetime import datetime, timedelta
from pathlib import Path

from .coach import IntervalCoach, peak_position
from .protocol import RowingMetrics

log = logging.getLogger(__name__)

DEFAULT_DIR = "/var/lib/smartrow-bridge/sessions"
VERSION = 1
MIN_STROKES = 30  # fewer is a few pulls on the handle, not a session
END_AFTER_S = 120.0  # no stroke for this long: the session is over (it reopens if rowing resumes)
REFRESH_S = 300.0  # while rowing, rewrite the file this often
KEEP = 500  # newest session files kept (~10 kB each): a year or two of rowing, for the progress view
ID_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{4,6}$")


def session_id(started_at: float) -> str:
    return datetime.fromtimestamp(started_at).strftime("%Y-%m-%dT%H%M")


class SessionRecorder:
    def __init__(self, directory: str, coach: IntervalCoach) -> None:
        self.directory = Path(directory)
        self.coach = coach
        self._session: int | None = None  # coach.session being recorded
        self._id: str | None = None
        self._started_at = 0.0
        self._ended_at = 0.0
        self._written: tuple | None = None  # what the last write contained (intervals, complete, drill)
        self.drill = False  # this session is drills (B held on the screen)
        self._drill_next = False  # marked before the session was saved: for the session about to start
        self._written_at = 0.0
        self._failed = False

    def update(self, metrics: RowingMetrics, mono_now: float | None = None,
               wall_now: float | None = None) -> Path | None:
        """Save the current session's summary if something worth saving changed. Returns the file written."""
        mono_now = time.monotonic() if mono_now is None else mono_now
        wall_now = time.time() if wall_now is None else wall_now
        c = self.coach
        if c.first_time is None or c.strokes_total < MIN_STROKES:
            return None
        if c.session != self._session:  # a new session: name it after its first stroke
            self._session = c.session
            self._id = session_id(wall_now - (mono_now - c.first_time))
            self._written = None
            self.drill, self._drill_next = self._drill_next, False
        # Wall times from the steady clock at every write, so a clock set mid-session (the Pi has
        # no clock of its own; the network sets it) puts the session at its real time.
        self._started_at = wall_now - (mono_now - c.first_time)
        self._ended_at = wall_now - (mono_now - (c.last_time or c.first_time))
        complete = mono_now - (c.last_time or mono_now) > END_AFTER_S
        if complete and c.effort is not None:
            c.state(mono_now)  # closes an effort that was still open when rowing stopped
        key = (len(c.intervals), complete, self.drill)
        if key == self._written and (complete or wall_now - self._written_at < REFRESH_S):
            return None
        path = self._write(metrics, complete, wall_now)
        if path is not None:
            self._written, self._written_at = key, wall_now
        return path

    def close(self, metrics: RowingMetrics) -> Path | None:
        """The bridge is stopping (shutdown, restart): save the session as it is, finished."""
        c = self.coach
        if self._id is None or c.session != self._session or c.strokes_total < MIN_STROKES:
            return None
        if self._written is not None and self._written[1]:
            return None  # already saved as complete
        if c.effort is not None and c.last_time is not None:
            c.state(c.last_time + END_AFTER_S + 1)  # closes an effort still open
        path = self._write(metrics, True, time.time())
        if path is not None:
            self._written = (len(c.intervals), True, self.drill)
        return path

    def finish(self, metrics: RowingMetrics) -> str | None:
        """You said you're done (Y on the screen): save the session as complete and finished,
        so it is uploaded straight away. Returns its id, or None when there is no session."""
        c = self.coach
        if self._id is None or c.session != self._session or c.strokes_total < MIN_STROKES:
            return None
        self.close(metrics)
        try:
            mark_finished(str(self.directory), self._id)
        except OSError as exc:
            log.warning("Could not mark session %s finished: %s", self._id, exc)
            return None
        return self._id

    def current(self) -> tuple[str, float] | None:
        """The session being recorded: (id, monotonic time of its first stroke, the strokes file's t = 0),
        or None before it is saved (fewer than MIN_STROKES strokes) or after it is discarded."""
        c = self.coach
        if self._id is None or c.session != self._session or not c.stroke_log:
            return None
        return self._id, c.stroke_log[0][0]

    def drill_on(self) -> bool:
        """Whether the session being rowed (or about to start) is marked as drills."""
        c = self.coach
        return self.drill if self._id is not None and c.session == self._session else self._drill_next

    def set_drill(self, on: bool) -> bool:
        """Mark the session being rowed as drills, or not (B held on the screen). Before it is saved
        (fewer than MIN_STROKES strokes, or not started) it applies to the session about to start.
        Takes effect at the next save, so before the session's uploads."""
        c = self.coach
        if self._id is not None and c.session == self._session:
            self.drill = on
            self._written = None  # save again now, with or without the analysis
        else:
            self._drill_next = on
        return on

    def discard(self) -> tuple[str | None, list[str]]:
        """You don't want this session (X held on the screen): delete its files, so it is neither
        kept nor uploaded. Returns its id (None if it was too short to be saved) and the
        destinations it had already been uploaded to (those copies stay there)."""
        c = self.coach
        if self._id is None or c.session != self._session:
            return None, []
        session, self._id, self._session, self._written = self._id, None, None, None
        record = read_session(str(self.directory), session) or {}
        sent = [d for d, mark in (record.get("uploads") or {}).items() if mark and not mark.get("failed")]
        delete(str(self.directory), session)
        return session, sent

    def _write(self, metrics: RowingMetrics, complete: bool, wall_now: float) -> Path | None:
        rows = stroke_rows(self.coach)
        distance = metrics.distance_m - distance_offset([r[1] for r in rows])
        record = build_record(self.coach, self._started_at, wall_now, complete, max(0, distance),
                              metrics.elapsed_s, session=self._id, ended_at=self._ended_at, drill=self.drill)
        previous = read_session(str(self.directory), self._id)
        if previous and previous.get("uploads"):
            record["uploads"] = previous["uploads"]  # what was already sent stays sent
        try:
            path = save(self.directory, record, rows)
        except OSError as exc:
            if not self._failed:
                log.warning("Could not save the session summary in %s: %s", self.directory, exc)
            self._failed = True
            return None
        self._failed = False
        if complete:
            log.info("Session summary saved: %s (%d intervals)", path.name, len(record["intervals"]))
        return path


DRILL_TEXT = "Worked on drills today. No force-curve analysis performed."
# A drill session keeps only these: what was rowed, not what the coach made of it (no efforts, no
# findings, no fresh Easy stroke for the next session, nothing for the learned targets or Progress).
DRILL_KEEPS = ("strokes", "rowing_s", "avg_power_w", "avg_length_cm", "heart_rate", "ftp", "power_bands",
               "hr_zones", "settings")


RECORD_KEEPS = ("version", "id", "source", "started_at", "ended_at", "saved_at", "complete", "finished",
                "distance_m", "elapsed_s", "uploads")


def as_drill(record: dict) -> dict:
    """The record (or summary) of a drills session: what was rowed, without the coach's analysis."""
    out = {k: record[k] for k in (*RECORD_KEEPS, *DRILL_KEEPS) if k in record}
    out.update(drill=True, intervals=[], findings=[DRILL_TEXT])
    return out


def build_record(coach: IntervalCoach, started_at: float, saved_at: float, complete: bool,
                 distance_m: int, elapsed_s: int, source: str = "bridge", session: str | None = None,
                 ended_at: float | None = None, drill: bool = False) -> dict:
    """What a session file holds: when, the pulley's totals and the coach's session summary.

    source: "bridge" (rowed live) or "replay" (from a CSV export; never uploaded by itself).
    ended_at: wall time of the last stroke (default: started_at plus the time rowed).
    """
    summary = coach.session_summary()
    if ended_at is None:
        ended_at = started_at + summary.get("rowing_s", 0)
    if drill:  # drills (B held on the screen): uploaded, but not analysed
        summary = as_drill(summary)
    return {
        "version": VERSION,
        "id": session or session_id(started_at),
        "source": source,
        "started_at": round(started_at),
        "ended_at": round(ended_at),
        "saved_at": round(saved_at),
        "complete": complete,
        "distance_m": distance_m,
        "elapsed_s": elapsed_s,
        **summary,
    }


def distance_offset(distances: list[int]) -> int:
    """What to subtract from the pulley's distance so the session starts at 0.

    The pulley's counter starts at 0 when it is connected; a session that starts later on the
    same connection (after a long pause) starts part-way. The first stroke's own distance is
    taken to be like the second's.
    """
    if not distances or distances[0] < 50:
        return 0
    first = distances[1] - distances[0] if len(distances) > 1 else 0
    return max(0, distances[0] - max(0, first))


# force_n: the stroke's force curve as the pulley sends it (24 samples, N, about every 5.8 cm of
# handle travel from the catch; see coach.py). drive_s: drive time measured by a SmartRow handle
# (CSV replays only). flag_drive_s / flag_recovery_s: the pulley's drive flag, raw (see
# protocol.FLAG_BIT; rhythm.py turns it into drive time). flag_on_t / flag_off_t: the first pulley
# record with the flag on / off, s from the first stroke like t (and the seat file's t), from
# 10 Nov 2026; flag_on_prev_t / flag_off_prev_t: the record just before each (the change lies
# between). catch_t / legs_flat_t: the seat leaving the front and reaching the back; knees_t: the
# seat starting forward in the recovery before this catch (phases.py; with the seat sensor).
# null = not measured. Files saved before a column was added lack it.
STROKE_COLUMNS = ["t", "distance_m", "power_w", "spm", "heart_rate", "length_cm", "force_n",
                  "drive_s", "flag_drive_s", "flag_recovery_s", "flag_on_t", "flag_off_t",
                  "catch_t", "legs_flat_t", "knees_t", "flag_on_prev_t", "flag_off_prev_t"]


def stroke_rows(coach: IntervalCoach) -> list[list]:
    """The session's strokes, time in seconds from its first stroke (columns STROKE_COLUMNS)."""
    if not coach.stroke_log:
        return []
    t0 = coach.stroke_log[0][0]
    def secs(row: tuple, i: int) -> float | None:
        return round(row[i], 3) if len(row) > i and row[i] else None

    def at(row: tuple, i: int) -> float | None:  # a clock time, as seconds from the first stroke
        return round(row[i] - t0, 3) if len(row) > i and row[i] else None

    return [[round(r[0] - t0, 2), r[1], round(r[2], 1), round(r[3], 1), r[4], r[5], list(r[6]),
             secs(r, 7), secs(r, 8), secs(r, 9), *(at(r, i) for i in range(10, 17))]
            for r in coach.stroke_log]


def _write(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")  # the bridge and the command line may both write
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def save(directory: Path | str, record: dict, strokes: list[list] | None = None) -> Path:
    """Write one session file (and its strokes) in one step, world-readable; keep the newest KEEP."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o755)
    path = directory / f"{record['id']}.json"
    if strokes is not None:
        _write(directory / f"{record['id']}.strokes.json",
               {"version": VERSION, "id": record["id"], "started_at": record["started_at"],
                "columns": STROKE_COLUMNS, "rows": strokes})
    _write(path, record)
    files = sorted(p for p in directory.glob("*.json") if ID_PATTERN.match(p.stem))
    for old in files[:-KEEP]:
        old.unlink(missing_ok=True)
        (directory / f"{old.stem}.strokes.json").unlink(missing_ok=True)
        (directory / f"{old.stem}.seat.csv").unlink(missing_ok=True)
    return path


def delete(directory: str, session: str) -> None:
    """Remove a saved session and its strokes."""
    if not ID_PATTERN.match(session):
        return
    for name in (f"{session}.json", f"{session}.strokes.json", f"{session}.seat.csv"):
        (Path(directory) / name).unlink(missing_ok=True)


def mark_finished(directory: str, session: str) -> None:
    """Note that the rower ended this session (uploads then go at once, not FINAL_AFTER_S later)."""
    record = read_session(directory, session)
    if record is not None and not record.get("finished"):
        record["finished"] = True
        save(directory, record)


def read_strokes(directory: str, session: str) -> list[dict] | None:
    """A saved session's strokes as dicts (STROKE_COLUMNS), or None if there are none."""
    if not ID_PATTERN.match(session):
        return None
    try:
        data = json.loads((Path(directory) / f"{session}.strokes.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    cols = data.get("columns", STROKE_COLUMNS)
    return [dict(zip(cols, row)) for row in data.get("rows", [])] or None


def list_sessions(directory: str) -> list[dict]:
    """Newest first: the headline of every saved session (for the web page's history)."""
    out = []
    for path in sorted(Path(directory).glob("*.json"), reverse=True):
        if not ID_PATTERN.match(path.stem):
            continue
        record = read_session(directory, path.stem)
        if record is None:
            continue
        intervals = record.get("intervals") or []
        out.append({
            "id": record.get("id", path.stem),
            "started_at": record.get("started_at"),
            "complete": record.get("complete", False),
            "rowing_s": record.get("rowing_s", 0),
            "distance_m": record.get("distance_m", 0),
            "avg_power_w": record.get("avg_power_w", 0),
            "intervals": len(intervals),
            "short": sum(1 for i in intervals if i.get("rating") == "short"),
            "drill": bool(record.get("drill")),
        })
    return out


def latest_fresh_easy(directory: str, now: float | None = None, max_age_days: float = 30) -> dict | None:
    """The fresh Easy stroke of the most recent saved session that has one, if it is no older than
    max_age_days (coach.FRESH_MAX_AGE_DAYS): what the next session's Easy rowing is judged against."""
    now = time.time() if now is None else now
    for path in sorted(Path(directory).glob("*.json"), reverse=True):
        if not ID_PATTERN.match(path.stem):
            continue
        record = read_session(directory, path.stem)
        if not record:
            continue
        if now - record.get("started_at", 0) > max_age_days * 86400:
            return None  # newest first: the rest are older still
        fresh = record.get("fresh_easy")
        if fresh and fresh.get("curve"):
            return {**fresh, "session": record.get("id", path.stem), "expect": learned_finish(directory, now),
                    "stall_usual": usual_stall(directory, now), "rhythm_last": last_rhythm(directory, now)}
    return None


def last_rhythm(directory: str, now: float | None = None, days: float = 30) -> dict | None:
    """The Easy rhythm of the most recent session timed with the seat sensor (rhythm.session_rhythm,
    source "seat"), with its id: what the next session's stroke parts are compared with."""
    now = time.time() if now is None else now
    for path in sorted(Path(directory).glob("*.json"), reverse=True):
        if not ID_PATTERN.match(path.stem):
            continue
        record = read_session(directory, path.stem)
        if not record:
            continue
        if now - record.get("started_at", 0) > days * 86400:
            return None
        easy = (record.get("rhythm") or {}).get("easy")
        if easy and easy.get("source") == "seat" and easy.get("phases") and not record.get("drill"):
            return {**easy, "session": record.get("id", path.stem)}
    return None


def learned_finish(directory: str, now: float | None = None, days: float = 60, last: int = 20) -> dict:
    """Your usual finish at each intensity, as a share of your Easy one: the median of your last
    `last` efforts at it (within `days`), once there are coach.EXPECT_MIN. Empty without enough.
    Only efforts judged against the Easy rowing just before them count ("reference": "local"); older
    ones were judged against the fresh Easy stroke, a different yardstick."""
    from .coach import EXPECT_MIN, EXPECT_RANGE
    now = time.time() if now is None else now
    seen: dict[str, list[float]] = {}
    for path in sorted(Path(directory).glob("*.json"), reverse=True):
        if not ID_PATTERN.match(path.stem):
            continue
        record = read_session(directory, path.stem)
        if not record:
            continue
        if now - record.get("started_at", 0) > days * 86400:
            break
        for i in reversed(record.get("intervals") or []):
            k, r = i.get("intensity"), i.get("easy_finish_ratio")
            if k and r and i.get("reference") == "local" and len(seen.setdefault(k, [])) < last:
                seen[k].append(r)
    lo, hi = EXPECT_RANGE
    return {k: round(min(hi, max(lo, statistics.median(v))), 3) for k, v in seen.items() if len(v) >= EXPECT_MIN}


USUAL_STALL_MIN = 5  # efforts needed before "your usual" stall range is given


def usual_stall(directory: str, now: float | None = None, days: float = 60, last: int = 30) -> list[int] | None:
    """Your usual stall after the peak in efforts: the middle half (25th to 75th percentile) of the
    stall % of your last `last` efforts of 20 strokes or more within `days`. None with too few."""
    now = time.time() if now is None else now
    pcts: list[float] = []
    for path in sorted(Path(directory).glob("*.json"), reverse=True):
        if not ID_PATTERN.match(path.stem):
            continue
        record = read_session(directory, path.stem)
        if not record:
            continue
        if now - record.get("started_at", 0) > days * 86400:
            break
        for i in reversed(record.get("intervals") or []):
            if i.get("strokes", 0) >= 20 and i.get("stall_pct") is not None and len(pcts) < last:
                pcts.append(i["stall_pct"])
    if len(pcts) < USUAL_STALL_MIN:
        return None
    q = statistics.quantiles(pcts, n=4)
    return [max(0, round(q[0])), round(q[2])]


def read_session(directory: str, session: str) -> dict | None:
    """One saved session, or None. The id is checked, so it can't reach outside the directory."""
    if not ID_PATTERN.match(session):
        return None
    try:
        return json.loads((Path(directory) / f"{session}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------- progress over weeks

LONG_EFFORT_S = 90.0  # efforts at least this long are "longer" (where shape slipped first)


def _mean(values: list[float]) -> float | None:
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


def _weighted_finish(intervals: list[dict]) -> float | None:
    total = sum(i["duration_s"] for i in intervals)
    return sum(i["finish_pct"] * i["duration_s"] for i in intervals) / total if total else None


def session_point(record: dict) -> dict:
    """One session's numbers for the progress charts."""
    iv = record.get("intervals") or []
    long = [i for i in iv if i["duration_s"] >= LONG_EFFORT_S]
    short = [i for i in iv if i["duration_s"] < LONG_EFFORT_S]
    hr = record.get("heart_rate") or {}
    recoveries = [i.get("hr_recovery") for i in iv if i.get("hr_recovery") is not None]
    fresh = record.get("fresh_easy") or {}
    return {
        "id": record.get("id"),
        "drill": bool(record.get("drill")),
        "started_at": record.get("started_at"),
        "rowing_s": record.get("rowing_s", 0),
        "distance_m": record.get("distance_m", 0),
        "avg_power_w": record.get("avg_power_w"),
        "steady_power_w": record.get("steady_power_w"),
        "steady_length_cm": record.get("steady_length_cm"),
        "intervals": len(iv),
        "good": sum(1 for i in iv if i["rating"] == "good" and not i.get("legs_late")),
        "short": sum(1 for i in iv if i["rating"] == "short"),
        "interval_power_w": round(_mean([i["power_w"] for i in iv])) if iv else None,
        "finish_long": round(_weighted_finish(long)) if long else None,
        "finish_short": round(_weighted_finish(short)) if short else None,
        "hr_avg": hr.get("avg"),
        "watts_per_beat": hr.get("watts_per_beat"),
        "drift_pct": hr.get("drift_pct"),
        "hr_recovery": round(_mean(recoveries)) if recoveries else None,
        # The fresh Easy stroke (Easy rowing 2-8 minutes in): how your own stroke changes over weeks.
        # Each row is judged against the last one's, so a slow drift never sets off a cue; this shows it.
        "easy_length_cm": round(fresh.get("measured_length_cm", fresh.get("length_cm")), 1)
        if fresh.get("length_cm") else None,
        "easy_back_pct": round(fresh["back_share"] * 100, 1) if fresh.get("back_share") else None,
        "easy_peak_pct": round(peak_position(fresh["curve"])) if fresh.get("curve") else None,
        **_rhythm_point(record),
        **_trend_flags(record, iv),
    }


BRIEF_ROW_S = 480  # rows under 8 minutes (tests, warm-ups): kept in the list and totals, drawn faint, left out of trends
STEADY_KEYS = ("steady_power_w", "watts_per_beat")  # both come from the row's steady stretch


def _trend_flags(record: dict, intervals: list[dict]) -> dict:
    """Why a row should be left out of the trend lines, if it should. `brief`: under 8 minutes.
    `steady_odd`: its steady power came out above its own efforts, so the steady stretch was mis-read
    (seen on the first row, 29 Oct); its steady power and watts per beat are left out."""
    flags = {}
    if record.get("rowing_s", 0) < BRIEF_ROW_S:
        flags["brief"] = True
    steady = record.get("steady_power_w")
    if steady and intervals and steady > _mean([i["power_w"] for i in intervals]):
        flags["steady_odd"] = True
    return flags


def in_trend(point: dict, key: str) -> bool:
    """Whether this row's `key` counts in the trend lines and the findings."""
    return not point.get("brief") and not (key in STEADY_KEYS and point.get("steady_odd"))


def _rhythm_point(record: dict) -> dict:
    """The Easy rhythm timed with the seat sensor (rhythm.py, source "seat"): ratio and the parts that
    matter for form; empty for sessions without it (their drive was only estimated)."""
    easy = (record.get("rhythm") or {}).get("easy") or {}
    ph = easy.get("phases") or {}
    if easy.get("source") != "seat" or not ph:
        return {}
    return {"rhythm_ratio": easy.get("ratio"), "rhythm_drive_s": ph.get("drive"), "rhythm_parked_s": ph.get("parked"),
            "rhythm_slide_s": ph.get("slide"), "rhythm_load_s": ph.get("load"), "rhythm_body_s": ph.get("body")}


def _trend(points: list[dict], key: str) -> tuple[float, float] | None:
    """Average of the first and of the last third of the sessions that have `key` (oldest first)."""
    values = [p[key] for p in points if p.get(key) is not None and in_trend(p, key)]
    if len(values) < 2:
        return None
    third = max(1, len(values) // 3)
    return sum(values[:third]) / third, sum(values[-third:]) / third


def _day(epoch: float) -> str:
    d = datetime.fromtimestamp(epoch)
    return f"{d.day} {d.strftime('%b')}"


def _signed_pct(value: float) -> str:
    """+11%, −15% (a real minus sign, as elsewhere)."""
    return f"{value:+.0f}%".replace("-", "\u2212")


def progress_findings(points: list[dict], weeks: int | None, now: float | None = None) -> list[str]:
    if not points:
        return ["No saved sessions in this period yet."]
    out = []
    km = sum(p["distance_m"] for p in points) / 1000
    span = f"in the last {weeks} weeks" if weeks else "in all"
    # Sessions a week since the first one in the period (not over weeks before you started).
    now = time.time() if now is None else now
    active_weeks = max(1.0, (now - points[0]["started_at"]) / (7 * 86400))
    if weeks:
        active_weeks = min(active_weeks, weeks)
    rate = f" ({len(points) / active_weeks:.1f} a week)"
    out.append(f"{len(points)} session{'s' if len(points) > 1 else ''} and {km:.0f} km {span}{rate}.")
    if len(points) < 2:
        return out

    t = _trend(points, "steady_power_w")
    if t:
        a, b = t
        change = (b - a) / a * 100 if a else 0
        out.append(f"Steady power went from about {a:.0f} W to {b:.0f} W ({_signed_pct(change)})." if abs(change) >= 3
                   else f"Steady power held at about {b:.0f} W.")
    t = _trend(points, "watts_per_beat")
    if t:
        a, b = t
        change = (b - a) / a * 100 if a else 0
        if change >= 3:
            out.append(f"Watts per heartbeat at steady pace rose from {a:.2f} to {b:.2f} ({_signed_pct(change)}): "
                       f"more power for the same heart rate, a sign of growing aerobic fitness.")
        elif change <= -3:
            out.append(f"Watts per heartbeat at steady pace fell from {a:.2f} to {b:.2f} ({_signed_pct(change)}): "
                       f"more heart rate for the same power, which often means fatigue, heat or a hard week.")
        else:
            out.append(f"Watts per heartbeat at steady pace held at about {b:.2f}.")
    long = [p for p in points if p.get("finish_long") is not None and in_trend(p, "finish_long")]
    if len(long) == 1:
        p = long[0]
        out.append(f"Longer efforts (1:30 or more) so far: finish {_signed_pct(p['finish_long'])} on "
                   f"{_day(p['started_at'])}; the aim is within 5% of Easy.")
    elif long:
        a, b = _trend(points, "finish_long")
        if b - a >= 3:
            out.append(f"Finish in longer efforts improved from {_signed_pct(a)} to {_signed_pct(b)}.")
        elif a - b >= 3:
            out.append(f"Finish in longer efforts slipped from {_signed_pct(a)} to {_signed_pct(b)}.")
        else:
            out.append(f"Finish in longer efforts is steady at about {_signed_pct(b)}"
                       + ("." if b >= -5 else ": still the thing to work on."))
    t = _trend(points, "interval_power_w")
    if t and t[0] and abs(t[1] - t[0]) / t[0] >= 0.03:
        out.append(f"Interval power went from about {t[0]:.0f} W to {t[1]:.0f} W.")
    length, back = _trend(points, "easy_length_cm"), _trend(points, "easy_back_pct")
    if length and back:
        parts = []
        if abs(length[1] - length[0]) >= 2:
            parts.append(f"strokes {length[0]:.0f} to {length[1]:.0f} cm")
        if abs(back[1] - back[0]) >= 1:
            parts.append(f"force in the back half of the drive {back[0]:.1f}% to {back[1]:.1f}%")
        out.append("Your Easy stroke: " + " and ".join(parts) + "." if parts
                   else f"Your Easy stroke held its length (about {length[1]:.0f} cm) and shape.")
    peak = _trend(points, "easy_peak_pct")
    if peak:  # where the Easy stroke's force peaks: earlier = the legs drive sooner
        out.append(f"Your Easy stroke's peak force came {'earlier' if peak[1] < peak[0] else 'later'} in the drive: "
                   f"{peak[0]:.0f}% to {peak[1]:.0f}% of the way through." if abs(peak[1] - peak[0]) >= 3
                   else f"Your Easy stroke's peak force held at about {peak[1]:.0f}% of the way through the drive.")
    rec = _trend(points, "hr_recovery")
    if rec:  # heart rate's fall in the minute after an effort: faster = fitter
        out.append(f"In the minute after efforts, heart rate fell about {rec[0]:.0f} bpm early in the period and "
                   f"{rec[1]:.0f} bpm lately" + (": faster recovery." if rec[1] - rec[0] >= 3 else
                                                  ": slower recovery." if rec[0] - rec[1] >= 3 else "."))
    ratio, parked, drive = (_trend(points, k) for k in ("rhythm_ratio", "rhythm_parked_s", "rhythm_drive_s"))
    if ratio and drive and parked:  # rows timed with the seat sensor
        r0, r1 = f"1:{ratio[0]:.1f}", f"1:{ratio[1]:.1f}"
        out.append(f"Rhythm in Easy rowing (seat sensor): " + (f"{r0} to {r1}" if r0 != r1 else f"held at {r1}") + f"; drive {drive[0]:.2f} to "
                   f"{drive[1]:.2f} s; parked after the finish {parked[0]:.2f} to {parked[1]:.2f} s.")
    return out


def progress(directory: str, weeks: int | None = None, now: float | None = None) -> dict:
    """Trends over the saved sessions: per session, per week, and a few plain sentences."""
    now = time.time() if now is None else now
    oldest = now - weeks * 7 * 86400 if weeks else 0
    points = []
    for entry in reversed(list_sessions(directory)):  # oldest first
        if not entry["complete"] or (entry.get("started_at") or 0) < oldest:
            continue
        record = read_session(directory, entry["id"])
        if record is not None and record.get("rowing_s", 0) >= 300:
            points.append(session_point(record))
    rowed = points
    points = [p for p in points if not p.get("drill")]  # drills count as rowing done, not in the trends
    by_week: dict[str, dict] = {}
    for p in rowed:
        day = datetime.fromtimestamp(p["started_at"])
        monday = (day - timedelta(days=day.weekday())).strftime("%Y-%m-%d")
        w = by_week.setdefault(monday, {"week": monday, "sessions": 0, "distance_m": 0, "rowing_s": 0})
        w["sessions"] += 1
        w["distance_m"] += p["distance_m"]
        w["rowing_s"] += p["rowing_s"]
    if by_week:  # weeks with no rows show as zero, from the first week rowed to this one
        day = datetime.strptime(min(by_week), "%Y-%m-%d")
        this_week = datetime.fromtimestamp(now)
        this_week = (this_week - timedelta(days=this_week.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        while day <= this_week:
            monday = day.strftime("%Y-%m-%d")
            by_week.setdefault(monday, {"week": monday, "sessions": 0, "distance_m": 0, "rowing_s": 0})
            day += timedelta(days=7)
    return {"weeks": weeks, "sessions": points, "by_week": sorted(by_week.values(), key=lambda w: w["week"]),
            "findings": progress_findings(points, weeks, now)}
