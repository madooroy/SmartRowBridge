"""Wires the pulley central (hci0) to the dual peripheral (hci1)."""

from __future__ import annotations

import asyncio
import importlib
import logging
import os
import time
import urllib.error
from typing import IO, TYPE_CHECKING

from . import adapters, addresses, coach, protocol, sessions, status
from .central import PulleyLink
from .config import Config

if TYPE_CHECKING:  # imported for real in run(), in the background (see _load_peripheral_module)
    from .peripheral import BridgePeripheral

log = logging.getLogger(__name__)

SAVED_SHOW_S = 300.0  # after a row is saved and uploaded, the page offers Drills and Discard this long
SAVED_MAX_S = 1800.0  # ... and never longer than this after it was saved (uploads stuck: offline)
SETUP_CHECK_S = 10.0  # how often the Set up checklist looks whether an intervals.icu key or Strava sign-in is saved
KEY_CHECK_S = 30.0  # how often the FTP loop looks whether the intervals.icu key file changed
READ_AHEAD_CHECK_S = 30.0  # between rows, how often the saved sessions are checked for changes


def _load_peripheral_module():
    """Import the Bumble side (~1 s on a Pi 4). Runs in a thread while the pulley scan runs."""
    started = time.monotonic()
    module = importlib.import_module(".peripheral", __package__)
    log.info("Peripheral stack loaded in %.1f s (in the background)", time.monotonic() - started)
    return module

POLL_INTERVAL_S = 2.0
FTMS_INTERVAL_S = 1.0
HR_SENSOR_INTERVAL_S = 1.0
STATS_INTERVAL_S = 60.0
STATUS_INTERVAL_S = 1.0


FTP_RETRY_S = 30  # until the first answer from intervals.icu (the network may come up after the bridge)
FTP_REFUSED_RETRY_S = 3600  # ... but a key intervals.icu refuses (revoked) is retried only hourly


def w_prime_joules(text: str) -> float | None:
    """SRB_COACH_W_PRIME: W' in J (or kJ, under 1000); empty or off: none set here."""
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value * 1000 if 0 < value < 1000 else value if value > 0 else None


def _fixed_ftp(setting: str) -> float | None:
    """SRB_COACH_FTP: watts, or empty / "auto" (from intervals.icu, later) / "off": none for now."""
    try:
        ftp = float(setting.strip())
    except ValueError:
        return None
    return ftp if ftp > 0 else None


class Bridge:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.parser = protocol.SmartRowParser()
        self.parser.on_flag = self._film_flag
        self.coach: coach.IntervalCoach | None = None
        if cfg.coach and cfg.status_file.lower() != "off":
            try:  # before the coach is made: its settings and every label read the bands
                coach.set_bounds(coach.parse_bounds(getattr(cfg, "coach_bands", "")))
            except ValueError as exc:
                coach.set_bounds(None)
                log.warning("SRB_COACH_BANDS %r ignored (%s): using Peloton's bands", cfg.coach_bands, exc)
            if coach.FTP_BOUNDS_PCT != coach.PELOTON_BOUNDS_PCT:
                log.info("Coach bands: Easy, Moderate, Challenging and Max from %s %% of FTP",
                         "/".join(f"{b:g}" for b in coach.FTP_BOUNDS_PCT))
            saved = cfg.session_dir.lower() != "off"
            # The last session's fresh Easy stroke for each new coach session: read ahead between rows
            # (sessions.ReferenceCache), so starting a session doesn't read every saved one on the loop.
            self.reference = sessions.ReferenceCache(cfg.session_dir, coach.FRESH_MAX_AGE_DAYS) if saved else None
            self.coach = coach.IntervalCoach(coach.CoachSettings(
                start_pct=cfg.coach_start_pct, max_effort_s=cfg.coach_max_min * 60,
                sensitivity=cfg.coach_sensitivity), ftp=_fixed_ftp(cfg.coach_ftp),
                reference=self.reference.get if saved else None)
            self.coach.w_prime = w_prime_joules(cfg.coach_w_prime)
            self.parser.on_stroke = self._stroke
            self.parser.on_curve = self._curve
        self._status_now: asyncio.Event | None = None  # set after each stroke: write the status now
        self.hr_link = None  # heartrate.HeartRateLink, created once the pulley's adapter is known
        self.recorder: sessions.SessionRecorder | None = None
        if self.coach and cfg.session_dir.lower() != "off":
            self.recorder = sessions.SessionRecorder(cfg.session_dir, self.coach)
        # Seat sensor (seat.py): only with sessions saved, which is where its readings go.
        self.seat = self.seat_writer = None
        if self.recorder is not None and cfg.seat_sensor.lower() not in ("off", "0", "no"):
            from .seat import SeatSensor, SeatWriter
            self.seat = SeatSensor(cfg.seat_sensor)
            self.seat_writer = SeatWriter(cfg.session_dir, self.seat)
            if self.coach is not None:
                self.coach.seat_window = self._seat_window
        # Raw pulley records (records.py): only with sessions saved, beside the strokes; passive.
        self.records = self.record_writer = None
        if self.recorder is not None and cfg.record_log:
            from .records import RecordLog, RecordWriter
            self.records = RecordLog()
            self.record_writer = RecordWriter(cfg.session_dir, self.records)
        # Planned workouts (workout.py): a FIT workout file in this folder is followed from the next stroke.
        self.workouts = None
        if self.coach is not None and cfg.workout_dir.lower() not in ("off", "0", "no"):
            from .workout import Folder
            self.workouts = Folder(cfg.workout_dir)
        self._seat_logged = 0  # seat readings counted in the last stats line
        self._hr_logged = 0  # relayed heart-rate updates counted in the last stats line
        self.uploader = None
        self._finish_result: dict | None = None  # the last "Done" (button Y) handled, for the screen
        self.web_request_file = status.WEB_REQUEST_PATH  # the web page's Done, Drills, Discard
        if self.recorder is not None:
            from .uploads import Settings, Uploader
            self.uploader = Uploader(Settings(cfg.session_dir, cfg.intervals_key_file, cfg.intervals_upload,
                                              cfg.strava_file, cfg.strava_sport_type))
        self.peripheral: BridgePeripheral | None = None
        self.link: PulleyLink | None = None
        self._driver_initialized = False
        self._challenge_requested = False
        self._pulley_ready = False
        self._pulley_packets = 0
        self._sniff: IO[str] | None = None
        self._stage = status.STARTING
        self._last_rowing = 0.0  # monotonic: last time the pulley showed rowing (pulley rest)
        self._pulley_connected_at = 0.0
        self._pulley_label: str | None = None
        self._clone_name: str | None = None

    # The pulley only streams after the "$\rV@\r" init, periodic "$" polls and,
    # on V3 hardware, a KEYLOCK answer. The SmartRow app does all of that through
    # the clone; the bridge only takes over while the app is not connected.
    def _film_flag(self, on: bool, now: float) -> None:
        """Film mode (status.film_path exists): pass each drive-flag change to the screen, whose LED
        shows it within a few milliseconds, so a video lines up with the pulley's records."""
        path = self.cfg.status_file
        if path.lower() == "off" or not os.path.exists(status.film_path(path)):
            return
        try:
            with open(status.flag_path(path), "w", encoding="ascii") as f:
                f.write("1" if on else "0")
        except OSError:
            pass

    def _seat_window(self, start: float, end: float) -> list[tuple[float, float]]:
        """The seat sensor's good readings from start to end (monotonic), as (time, cm), for the coach."""
        from .seat import good
        if self.seat is None:
            return []
        return [(r[1], float(r[2])) for r in self.seat.since(0, start) if r[1] <= end and good(r[2], r[3])]

    @property
    def _bridge_drives_pulley(self) -> bool:
        return self.cfg.drive_without_tablet and not (self.peripheral and self.peripheral.tablet_connected)

    def _on_notify(self, uuid: str, handle: int, data: bytes) -> None:
        # 1. Locked bypass: forward the untouched bytes first.
        if self.peripheral is not None:
            self.peripheral.forward_notification(handle, data)

        if uuid != protocol.NOTIFY_CHAR_UUID:
            return
        self._pulley_packets += 1
        if self.records is not None:
            try:
                self.records.add(data)  # a copy, timed on arrival
            except Exception:  # noqa: BLE001 - the record log must never get in the way
                log.exception("Pulley record log failed")
        if self._sniff is not None:
            self._sniff.write(f"{data.hex(' ')}  {data!r}\n")
            self._sniff.flush()

        # 2. Translation path works on its own copy.
        if self._bridge_drives_pulley:
            if protocol.is_v3_version_reply(data) and not self._challenge_requested:
                log.info("V3 pulley (%s); requesting KEYLOCK challenge", data.decode("ascii", "replace").strip())
                self._challenge_requested = True
                self.link.write_uuid(protocol.WRITE_CHAR_UUID, protocol.CHALLENGE_REQUEST, bytewise=True)
            if b"KEYLOCK" in data:
                log.info("Answering V3 KEYLOCK challenge")
                self.link.write_uuid(protocol.WRITE_CHAR_UUID, protocol.keylock_response(data), bytewise=True)
        self.parser.feed(data)

    def _on_heart_rate(self, bpm: int) -> None:
        self.parser.metrics.heart_rate_bpm = bpm

    def _idle_s(self) -> float:
        """Seconds since the last rowing (or since the pulley connected, if later)."""
        now = time.monotonic()
        snap = self.parser.snapshot()
        if snap.stroke_rate_spm > 0 or snap.power_w > 0:
            self._last_rowing = now
        last_stroke = self.coach.last_time if self.coach is not None and self.coach.last_time else 0.0
        return now - max(self._last_rowing, self._pulley_connected_at, last_stroke)

    def _on_pulley_connected(self) -> None:
        """Called once notifications are subscribed, so replies to our commands are seen."""
        self._driver_initialized = False
        self._challenge_requested = False
        self._pulley_ready = True
        self._pulley_connected_at = time.monotonic()

    async def _driver_loop(self) -> None:
        while True:
            if not self.link.connected:
                self._pulley_ready = False
            elif self._pulley_ready:
                if not self._bridge_drives_pulley:
                    self._driver_initialized = True  # the SmartRow app has it in hand
                elif not self._driver_initialized:
                    log.info("No SmartRow app attached; initialising pulley from the bridge")
                    self.link.write_uuid(protocol.WRITE_CHAR_UUID, protocol.INIT_COMMAND, bytewise=True)
                    self._driver_initialized = True
                else:
                    self.link.write_uuid(protocol.WRITE_CHAR_UUID, protocol.POLL_COMMAND)
            await asyncio.sleep(POLL_INTERVAL_S)

    async def _ftms_loop(self) -> None:
        while True:
            await asyncio.sleep(FTMS_INTERVAL_S)
            snap = self.parser.snapshot()
            try:
                await self.peripheral.publish_rower_data(snap)
            except Exception as exc:  # noqa: BLE001
                log.warning("FTMS notify failed: %s", exc)
            log.debug("FTMS %d W, %.1f spm, %d m, %d s/500m", snap.power_w, snap.stroke_rate_spm,
                      snap.distance_m, snap.pace_s_per_500m)

    async def _hr_sensor_loop(self) -> None:
        """Once a second, the strap's latest fresh reading to the relayed heart-rate sensor
        (nothing while the strap is off or out of range)."""
        while True:
            await asyncio.sleep(HR_SENSOR_INTERVAL_S)
            bpm = self.parser.metrics.heart_rate_bpm
            if not bpm or not self.hr_link.fresh():
                continue
            try:
                await self.peripheral.publish_heart_rate(bpm)
            except Exception as exc:  # noqa: BLE001
                log.warning("Heart-rate notify failed: %s", exc)

    async def _stats_loop(self) -> None:
        """Once a minute, while anything is flowing, log proof that data reaches both apps."""
        last = (0, 0, 0)
        while True:
            await asyncio.sleep(STATS_INTERVAL_S)
            p = self.peripheral
            now = (self._pulley_packets, p.forwarded_to_smartrow, p.ftms_updates_sent)
            pulley, smartrow, ftms_sent = (n - o for n, o in zip(now, last))
            last = now
            hr_sent = p.hr_updates_sent - self._hr_logged
            self._hr_logged = p.hr_updates_sent
            if pulley or smartrow or ftms_sent:
                m = self.parser.metrics
                hr_note = f", {hr_sent} heart-rate updates" if p.hr_sensor is not None else ""
                log.info(
                    "Data flow, last %d s: %d pulley packets in, %d forwarded to SmartRow app, "
                    "%d FTMS updates to fitness app%s | %d m, %d strokes",
                    STATS_INTERVAL_S, pulley, smartrow, ftms_sent, hr_note, m.distance_m, m.stroke_count,
                )
            seat = self.seat
            if seat is not None and seat.connected and (pulley or smartrow or ftms_sent):
                taken = seat.since(self._seat_logged)
                cms = [r[2] for r in taken]
                if cms:
                    log.info("Seat sensor, last %d s: %d readings, %d-%d cm", STATS_INTERVAL_S, len(cms),
                             min(cms), max(cms))
            if seat is not None:
                self._seat_logged = seat.seq
            if self.parser.bad_checksums:
                log.warning("%d pulley packets had bad checksums", self.parser.bad_checksums)
                self.parser.bad_checksums = 0

    def _status(self) -> dict:
        stage = self._stage
        if stage == status.CONNECTED and not (self.link and self.link.connected):
            stage = status.RESTING if self.link.resting else status.RECONNECTING
        p = self.peripheral
        snap = self.parser.snapshot()
        return status.build(
            stage=stage,
            pulley=self._pulley_label,
            smartrow_app=bool(p and p.tablet_connected),
            fitness_app=bool(p and p.fitness_connected),
            clone_name=self._clone_name,
            fitness_name=self.cfg.fitness_name,
            metrics=snap,
            rowing=snap.stroke_rate_spm > 0 or snap.power_w > 0,
            coach=self.coach.state(time.monotonic()) if self.coach else None,
            heart_rate=({"name": self.hr_link.name, "connected": self.hr_link.connected}
                        if self.hr_link else None),
            uploads=self.uploader.snapshot() if self.uploader else None,
            finish=self._finish_result,
            drill=self.recorder.drill_on() if self.recorder else False,
            saved=self._saved_status(),
            setup=self._setup_status(),
        )

    def _setup_status(self) -> dict:
        """What the web page's Set up checklist shows: what is on and working. Whether a key is saved
        is looked at every SETUP_CHECK_S (the file, never its contents leave the bridge)."""
        now = time.monotonic()
        cache = getattr(self, "_setup_cache", None)
        if cache is None or now - cache[0] > SETUP_CHECK_S:
            from . import intervals, strava
            try:
                files = {"intervals": bool(intervals.read_key(self.cfg.intervals_key_file)),
                         "strava": strava.StravaAccount(self.cfg.strava_file).configured}
            except (AttributeError, OSError):
                files = {"intervals": False, "strava": False}
            self._setup_cache = cache = (now, files)
        seat = None
        if self.seat is not None:
            latest = self.seat.latest()
            seat = {"connected": self.seat.connected,
                    "cm": latest[2] if latest and now - latest[1] < 5 else None}
        c = self.coach
        return {"coach": c is not None, "ftp": round(c.ftp) if c and c.ftp else None,
                "ftp_from": ("setting" if str(getattr(self.cfg, "coach_ftp", "") or "").strip() else "intervals.icu") if c and c.ftp else None,
                "bands_pct": list(coach.FTP_BOUNDS_PCT), "peloton_bands": coach.FTP_BOUNDS_PCT == coach.PELOTON_BOUNDS_PCT,
                "seat": seat, "uploads_on": self.uploader is not None,
                "intervals_upload": getattr(self.cfg, "intervals_upload", None), **cache[1]}

    # ------------------------------------------------------------------ the row just saved
    # Once a row is saved as complete (Done, or no stroke for sessions.END_AFTER_S), the page says so, with
    # its uploads, until rowing starts again; it offers Drills and Discard for that row until SAVED_SHOW_S
    # after its uploads went, and Upload now while they wait. Those are their own requests ("saved_drill",
    # "saved_discard", with the session's id), sent only by the page's box: the Pi's buttons keep acting on
    # the live session, or the one about to start, as before.

    def _note_saved(self, session: str, how: str) -> None:
        seen = self.__dict__.setdefault("_saved_seen", set())
        if session in seen and how == "auto":
            return  # noted once; cleared since (rowing again): not again
        seen.add(session)
        record = sessions.read_session(self.cfg.session_dir, session) or {}
        c, before = self.coach, getattr(self, "_saved", None)
        same = before is not None and before["session"] == session  # (Y after it saved by itself)
        self._saved = {"session": session, "how": how, "elapsed_s": record.get("elapsed_s"),
                       "distance_m": record.get("distance_m"), "drill": bool(record.get("drill")),
                       "late_drill": bool(same and before.get("late_drill")),
                       "coach_session": c.session if c else None, "strokes": c.strokes_total if c else 0,
                       "uploaded_at": before["uploaded_at"] if same else None,
                       "noted_at": before["noted_at"] if same else time.time()}

    def _saved_now(self) -> dict | None:
        """The row just saved, until rowing starts again."""
        rec, c = self.recorder, self.coach
        if rec is not None and (sid := rec.saved_id()):
            if getattr(self, "_saved", None) is None or self._saved["session"] != sid:
                self._note_saved(sid, "auto")
        saved = getattr(self, "_saved", None)
        if saved is None:
            return None
        if c is not None and (c.strokes_total > saved["strokes"] if c.session == saved["coach_session"]
                              else c.strokes_total > 0):
            if rec is not None and rec._id == saved["session"] and rec.current() is not None:
                # the same row, resumed (not a new one after Done): noted again when it stops
                self.__dict__.setdefault("_saved_seen", set()).discard(saved["session"])
            self._saved = None  # rowing again: that row is behind you
            return None
        if rec is not None and rec._id == saved["session"] and not saved["late_drill"]:
            saved["drill"] = rec.drill  # marked or unmarked live (Pi's B, the page's live buttons)
        snap = (self.uploader.snapshot() if self.uploader else None) or {}
        latest = snap.get("latest") or {}
        states = set((latest.get("dests") or {}).values()) if latest.get("id") == saved["session"] else set()
        saved["states"] = states
        if saved["uploaded_at"] is None:
            if states and states <= {"sent", "failed"}:
                saved["uploaded_at"] = time.time()
            elif not snap.get("configured") or (not states and time.time() - saved["noted_at"] > 30):
                saved["uploaded_at"] = time.time()  # nothing to upload to (or not this row)
            elif time.time() - saved["noted_at"] > SAVED_MAX_S - SAVED_SHOW_S:
                saved["uploaded_at"] = time.time()  # uploads still waiting (offline?): the last 5 minutes
        return saved

    def _saved_status(self) -> dict | None:
        saved = self._saved_now()
        if saved is None:
            return None
        left = (None if saved["uploaded_at"] is None
                else max(0, round(SAVED_SHOW_S - (time.time() - saved["uploaded_at"]))))
        states = saved.get("states") or set()
        live = (self.recorder is not None and self.recorder.current() is not None
                and self.recorder._id == saved["session"])
        return {k: saved[k] for k in ("session", "how", "elapsed_s", "distance_m", "drill")} | {
            "left_s": left, "waiting": "later" in states,
            # the coach hasn't started over and nothing has gone yet: a live drills mark can still be undone
            "undrill": bool(saved["drill"] and not saved["late_drill"] and live and not (states & {"sent", "failed"})),
            "uploaded": bool(states) and states <= {"sent"}, "failed": "failed" in states}

    def _saved_target(self, request: dict) -> dict | None:
        """The saved row a page request names, while the page may still act on it."""
        saved = self._saved_now()
        if saved is None or request.get("session") != saved["session"]:
            return None
        if saved["uploaded_at"] is not None and time.time() - saved["uploaded_at"] > SAVED_SHOW_S:
            return None
        return saved

    def _late_drill(self, session: str) -> None:
        """Mark a saved row as drills, and rewrite what it was uploaded as (in a thread)."""
        from . import uploads
        with sessions.RECORD_LOCK:  # read and write in one step: the uploader writes its marks too
            record = sessions.read_session(self.cfg.session_dir, session)
            if record is None:
                return
            sessions.save(self.cfg.session_dir, sessions.as_drill(record))
        if self.uploader is None:
            log.info("Session %s marked as drills after it was saved", session)
            return
        time.sleep(1)
        for _ in range(120):  # an upload of it in flight (or about to go) was built before: wait, then rewrite
            if self.uploader.sending_session()[0] != session and not getattr(self.uploader, "_busy", False):
                break
            time.sleep(1)
        record = sessions.read_session(self.cfg.session_dir, session) or {}
        if not any(uploads._mark(record, d) for d in uploads.ACTIVITIES):
            log.info("Session %s marked as drills after it was saved (not uploaded yet: it goes as drills)", session)
            return
        code = uploads._update(self.uploader.settings, session, None, None)
        log.info("Session %s marked as drills after it was saved; its uploads %s", session,
                 "rewritten" if code == 0 else "NOT rewritten (see above); uploads --update ID retries")

    def _spawn_thread(self, fn, *args) -> None:
        """fn(*args) in a thread, its task kept until done; a failure is logged."""
        async def run():
            try:
                await asyncio.to_thread(fn, *args)
            except Exception:  # noqa: BLE001
                log.exception("%s failed", getattr(fn, "__name__", fn))
        task = asyncio.get_running_loop().create_task(run())
        self._threads = getattr(self, "_threads", set())
        self._threads.add(task)
        task.add_done_callback(self._threads.discard)

    def _read_ahead(self) -> None:
        """Refresh the reference cache in a thread (kept until done)."""
        ref = getattr(self, "reference", None)
        if ref is None or getattr(self, "_read_ahead_task", None) is not None and not self._read_ahead_task.done():
            return

        async def run():
            try:
                await asyncio.to_thread(ref.refresh)
            except Exception:  # noqa: BLE001 - the coach reads it itself at the next session if need be
                log.exception("Reading the saved sessions ahead failed")

        self._read_ahead_task = asyncio.get_running_loop().create_task(run())

    def _handle_request(self) -> None:
        """Requests from the screen (status.send_request): "finish" = button Y, you're done."""
        request = status.take_request(self.cfg.status_file) or status.take_file(
            getattr(self, "web_request_file", status.WEB_REQUEST_PATH))
        if not request:
            return
        if request.get("action") in ("saved_drill", "saved_discard"):
            self._handle_saved(request)
            return
        if request.get("action") == "discard":
            session, sent = self.recorder.discard() if self.recorder else (None, [])
            if self.uploader and session:  # an upload in flight finishes anyway: say where that copy is
                in_flight, dest = self.uploader.sending_session()
                if in_flight == session and dest and dest not in sent:
                    sent = [*sent, dest]
            if self.coach and self.coach.strokes_total:
                self.coach.reset()  # rowing again is a new session
            if session and getattr(self, "_saved", None) and self._saved["session"] == session:
                self._saved = None
            if session:
                log.info("Session discarded: %s (from the screen)%s", session,
                         f"; already uploaded to {', '.join(sent)}" if sent else "")
            if self.uploader:
                self.uploader.check_now(request.get("token"))
            self._finish_result = {"token": request.get("token"), "session": session, "action": "discard",
                                   "uploaded": sent}
            return
        if request.get("action") == "drill":  # B held: this session is drills (uploaded, not analysed)
            on = bool(request.get("on"))
            if self.recorder:
                self.recorder.set_drill(on)
            log.info("Session marked as %s (from the screen)", "drills" if on else "not drills")
            self._finish_result = {"token": request.get("token"), "action": "drill", "drill": on}
            return
        if request.get("action") != "finish":
            return
        session = self.recorder.finish(self.parser.metrics) if self.recorder else None
        if session:
            self.coach.reset()  # rowing again is a new session
            log.info("Session finished: %s (from the screen)", session)
            self._note_saved(session, "done")
        elif self.uploader and self.uploader.latest_waiting():
            # Already saved as complete, its uploads waiting for the session to be over for good.
            session = self.uploader.latest_waiting()
            sessions.mark_finished(self.cfg.session_dir, session)
            log.info("Session finished: %s (from the screen)", session)
        if self.uploader:
            self.uploader.check_now(request.get("token"))
        self._finish_result = {"token": request.get("token"), "session": session}

    def _handle_saved(self, request: dict) -> None:
        """Drills or Discard from the page's box for the row just saved (its id in the request)."""
        token, action = request.get("token"), request["action"]
        saved = self._saved_target(request)
        if saved is None:
            self._finish_result = {"token": token, "action": action[6:], "session": None, "after": True}
            return
        session, rec = saved["session"], self.recorder
        if action == "saved_discard":
            if self.uploader:  # an upload in flight finishes anyway: say where that copy is
                in_flight, dest = self.uploader.sending_session()
            else:
                in_flight, dest = None, None
            record = sessions.read_session(self.cfg.session_dir, session) or {}
            sent = [d for d, mark in (record.get("uploads") or {}).items() if mark and not mark.get("failed")]
            if in_flight == session and dest and dest not in sent:
                sent.append(dest)
            sessions.discard_files(self.cfg.session_dir, session)
            if rec is not None:
                rec.forget(session)
            if self.coach and self.coach.session == saved["coach_session"] and self.coach.strokes_total:
                self.coach.reset()  # rowing on is a new session, not this one again
            self._saved = None
            if self.uploader:
                self.uploader.check_now(token)
            log.info("Session discarded: %s (from the page, after it was saved)%s", session,
                     f"; already uploaded to {', '.join(sent)}" if sent else "")
            self._finish_result = {"token": token, "action": "discard", "session": session, "uploaded": sent,
                                   "after": True}
            return
        if not saved["drill"]:  # saved_drill: drills from now on (no way back from here)
            saved["drill"] = saved["late_drill"] = True
            if rec is not None:
                rec.mark_saved_drill(session)
            self._spawn_thread(self._late_drill, session)
        self._finish_result = {"token": token, "action": "drill", "drill": True, "session": session, "after": True}

    def _curve(self, curve: list[int], now: float) -> None:
        """A stroke's force curve, before the stroke itself: on the screens at once."""
        self.coach.show_curve(curve)
        if self._status_now is not None:
            self._status_now.set()

    def _stroke(self, stroke) -> None:
        """A finished stroke: to the coach, then the status file straight away (not at the next second),
        so the screen, the page and the floating window show its curve as soon as they can."""
        self.coach.add(stroke)
        if self._status_now is not None:
            self._status_now.set()

    async def _status_loop(self) -> None:
        """Keep the status file (read by the optional screen) up to date: once a second, and at once
        after each stroke."""
        path = self.cfg.status_file
        failed = False
        self._status_now = asyncio.Event()
        last_check = 0.0
        if self.recorder is not None:  # discarded sessions past their days, even if none is discarded again
            self._spawn_thread(sessions.prune_discarded, self.cfg.session_dir)
        while True:
            try:
                self._handle_request()
            except Exception:  # noqa: BLE001 - nor may a request from the screen
                log.exception("Request from the screen failed")
            if self.hr_link is not None and not self.hr_link.fresh():
                self.parser.metrics.heart_rate_bpm = 0  # strap off or out of range: no reading
            try:
                status.write(path, self._status())
                failed = False
            except Exception as exc:  # noqa: BLE001 - the status file must never stop the bridge
                if not failed:
                    log.warning("Could not write status file %s: %s", path, exc)
                failed = True
            if self.recorder is not None:
                try:
                    if self.recorder.update(self.parser.metrics) is not None and self.recorder.completed():
                        self._read_ahead()  # rowing has stopped: the next session's reference, in a thread
                except Exception:  # noqa: BLE001 - nor may the session summary
                    log.exception("Session summary failed")
            now = time.monotonic()
            if getattr(self, "reference", None) is not None and now - last_check >= READ_AHEAD_CHECK_S:
                last_check = now  # saved sessions changed (an upload mark, Done, a tool): read ahead again
                idle = self.recorder is None or self.recorder.current() is None or self.recorder.completed()
                try:
                    if idle and self.reference.stale():
                        self._read_ahead()
                except Exception:  # noqa: BLE001
                    log.exception("Checking the saved sessions failed")
            if self.seat_writer is not None:
                try:
                    self.seat_writer.update(self.recorder.current())
                except Exception:  # noqa: BLE001 - nor the seat readings
                    log.exception("Saving seat readings failed")
            if self.record_writer is not None:
                try:
                    self.record_writer.update(self.recorder.current())
                except Exception:  # noqa: BLE001 - nor the pulley records
                    log.exception("Saving pulley records failed")
            if self.workouts is not None:
                try:
                    self.workouts.tick(self.coach, time.monotonic())
                except Exception:  # noqa: BLE001 - nor a workout file
                    log.exception("Planned workout failed")
            if self.uploader is not None:
                try:
                    self.uploader.tick()
                except Exception:  # noqa: BLE001 - nor the uploads
                    log.exception("Uploads failed")
            try:
                await asyncio.wait_for(self._status_now.wait(), STATUS_INTERVAL_S)
            except asyncio.TimeoutError:
                pass
            self._status_now.clear()

    async def _ftp_loop(self, read_ftp: bool = True) -> None:
        """Read the rowing sport settings from intervals.icu (when set up): the FTP (unless
        SRB_COACH_FTP is set) and the heart-rate zones (for the photo cards' shading). Once at start,
        and again whenever the key file changes (Set up on the web page, or tools/setup_intervals.sh),
        looked at every KEY_CHECK_S: no restart needed. A new FTP waits for the next session if a row
        is under way (coach.set_ftp)."""
        from . import intervals
        seen = None
        while True:
            try:
                mtime = os.stat(self.cfg.intervals_key_file).st_mtime
            except OSError:
                mtime = None
            key = intervals.read_key(self.cfg.intervals_key_file) if mtime is not None else None
            if key and mtime != seen:
                seen = mtime
                await self._read_settings(key, read_ftp)
                continue  # at once: the key may have changed while it was being read
            if not key:
                seen = None
            await asyncio.sleep(KEY_CHECK_S)

    async def _read_settings(self, key: str, read_ftp: bool) -> None:
        """One read of the rowing settings; until the network is up (or intervals.icu answers) it
        tries again every few minutes, or hourly if the key is refused. If the key is changed or
        removed meanwhile it gives up on this one at once (the loop then reads the new one)."""
        from . import intervals
        warned = False
        while True:
            try:
                settings = await asyncio.to_thread(intervals.rowing_settings, key)
                ftp = settings["ftp"] if read_ftp else None
            except Exception as exc:  # noqa: BLE001 - offline: the coach carries on without one for now
                refused = isinstance(exc, urllib.error.HTTPError) and 400 <= exc.code < 500
                wait = FTP_REFUSED_RETRY_S if refused else FTP_RETRY_S
                if not warned:
                    log.warning("Could not read the rowing FTP from intervals.icu (trying again every %d s): %s",
                                wait, intervals.describe_error(exc))
                    warned = True
                waited = 0.0
                while waited < wait:  # waiting, but not on a key that has since been replaced
                    step = min(KEY_CHECK_S, wait - waited)
                    await asyncio.sleep(step)
                    waited += step
                    if intervals.read_key(self.cfg.intervals_key_file) != key:
                        return
                continue
            if settings.get("w_prime") and self.cfg.coach_w_prime.strip() == "":
                now = self.coach.set_ftp(None, settings["w_prime"])
                log.info("Rowing W' from intervals.icu: %.1f kJ%s", settings["w_prime"] / 1000,
                         "" if now else " (from the next session: a row is under way)")
            if settings.get("hr_zones"):
                self.coach.hr_zones = {**settings["hr_zones"], "max_hr": settings.get("max_hr")}
                log.info("Heart-rate zones from intervals.icu: %s bpm", "/".join(map(str, settings["hr_zones"]["tops"])))
            if not read_ftp:
                return
            if ftp:
                now = self.coach.set_ftp(ftp)
                log.info("Rowing FTP from intervals.icu: %.0f W (efforts from %.0f W)%s", ftp,
                         ftp * self.coach.settings.ftp_floor_pct / 100,
                         "" if now else "; used from the next session, as a row is under way")
            else:
                log.info("No rowing FTP set on intervals.icu: the coach works without one")
            return

    async def run(self) -> None:
        status_task = None
        if self.cfg.status_file.lower() != "off":
            status_task = asyncio.create_task(self._status_loop())
        ftp_task = None
        if self.coach:  # the FTP only when not set here; the heart-rate zones either way
            ftp_task = asyncio.create_task(self._ftp_loop(self.cfg.coach_ftp.strip().lower() in ("", "auto")))
        if self.seat is not None:
            self.seat.start()
        try:
            await self._run()
        finally:
            if self.seat is not None:
                self.seat.stop()
            if status_task is not None:
                status_task.cancel()
            if ftp_task is not None:
                ftp_task.cancel()
            if self.recorder is not None:
                try:
                    self.recorder.close(self.parser.metrics)  # stopping: save the session as it is
                except Exception:  # noqa: BLE001
                    log.exception("Session summary failed")
                if self.seat_writer is not None:
                    try:
                        self.seat_writer.update(self.recorder.current())  # the last second of readings
                    except Exception:  # noqa: BLE001
                        log.exception("Saving seat readings failed")
                if self.record_writer is not None:
                    try:
                        self.record_writer.update(self.recorder.current())  # and of records
                    except Exception:  # noqa: BLE001
                        log.exception("Saving pulley records failed")

    async def _run(self) -> None:
        # Bumble is only needed once the pulley is connected, so load it in a thread
        # while the radios are prepared and the pulley scan runs.
        peripheral_module = asyncio.create_task(asyncio.to_thread(_load_peripheral_module))

        central_hci, peripheral_hci = adapters.resolve(
            self.cfg.central_adapter, self.cfg.peripheral_adapter, self.cfg.central_mac, self.cfg.peripheral_mac
        )
        await adapters.wait_until_ready([central_hci, peripheral_hci])
        await adapters.prepare_central(central_hci)
        adapters.release_from_bluez(peripheral_hci)
        transport = self.cfg.peripheral_transport or f"hci-socket:{adapters.index_of(peripheral_hci)}"

        # The virtual devices keep the same addresses on every boot (so the apps recognise
        # them) but differ from one Pi to the next.
        dongle_mac = adapters.read_mac(adapters.index_of(peripheral_hci))
        clone_address = addresses.resolve(self.cfg.clone_address, dongle_mac, "clone")
        fitness_address = addresses.resolve(self.cfg.fitness_address, dongle_mac, "fitness")
        hr_address = addresses.resolve(None, dongle_mac, "heart_rate")

        if self.cfg.sniff_log:
            self._sniff = open(self.cfg.sniff_log, "a", encoding="utf-8")

        self.link = PulleyLink(
            adapter=central_hci,
            address=self.cfg.pulley_address,
            name_filter=self.cfg.pulley_name,
            exclude_addresses=(clone_address, fitness_address, hr_address),
            on_notify=self._on_notify,
        )
        self.link.on_connected = self._on_pulley_connected
        self.link.rest_after_s = self.cfg.pulley_rest_s
        self.link.idle_s = self._idle_s
        self.link.keep_awake = lambda: bool(self.peripheral and self.peripheral.tablet_connected)
        if self.cfg.heart_rate.lower() not in ("", "off", "0", "no"):
            from .heartrate import HeartRateLink
            self.hr_link = HeartRateLink(central_hci, self.cfg.heart_rate, self.link.scan_lock,
                                         on_reading=self._on_heart_rate,
                                         exclude_addresses=(clone_address, fitness_address, hr_address))
        elif self.cfg.heart_rate_sensor:
            log.warning("SRB_HEART_RATE_SENSOR=1 needs the strap read by the bridge (SRB_HEART_RATE); "
                        "no heart-rate sensor offered")
        self._stage = status.SEARCHING
        snapshot = await self.link.connect_first()
        self._pulley_label = status.pulley_label(snapshot.name, snapshot.manufacturer_data)
        self._clone_name = self.cfg.clone_name or snapshot.name
        BridgePeripheral = (await peripheral_module).BridgePeripheral

        try:
            async with BridgePeripheral(
                transport=transport,
                clone_address=clone_address,
                clone_name=self.cfg.clone_name or snapshot.name,
                fitness_address=fitness_address,
                fitness_name=self.cfg.fitness_name,
                pulley=snapshot,
                advertise_pulley_id=self.cfg.advertise_pulley_id,
                on_clone_write=self.link.write,
                heart_rate=self.hr_link is not None and self.cfg.heart_rate_to_fitness,
                hr_sensor=(hr_address, self.cfg.heart_rate_sensor_name)
                if self.hr_link is not None and self.cfg.heart_rate_sensor else None,
            ) as peripheral:
                self.peripheral = peripheral
                self._stage = status.CONNECTED
                tasks = [self.link.run(), self._driver_loop(), self._ftms_loop(), self._stats_loop()]
                if peripheral.hr_sensor is not None:
                    tasks.append(self._hr_sensor_loop())
                if self.hr_link is not None:
                    tasks.append(self.hr_link.run())  # only now: the pulley is connected first
                await asyncio.gather(*tasks)
        finally:
            if self._sniff is not None:
                self._sniff.close()
