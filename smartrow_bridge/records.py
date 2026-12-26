# SPDX-License-Identifier: GPL-3.0-only
"""Every raw pulley record of a session, saved beside its strokes as <id>.records.csv.

For working out the fields that are still unexplained (README, "SmartRow protocol notes"): one line
per notification from the pulley, as it arrived, before anything is decoded:

    t     seconds from the session's first stroke (the strokes file's t), on the same clock
    hex   the record's bytes in hex, exactly as received (the V3 drive-flag bit and all)

About 10 records a second, so about 1.5 MB for 45 minutes. Records from a few seconds before the
first stroke are kept too (t negative). This only listens: the bytes forwarded to the SmartRow app
are never touched (bridge._on_notify forwards first, then hands a copy here). It is passive and can be
turned off with SRB_RECORD_LOG=0. The newest RECORDS_KEEP files are kept.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from pathlib import Path

log = logging.getLogger(__name__)

BUFFER_RECORDS = 15_000  # ~25 min at ~10 a second: covers a session's first strokes before it is saved
LEAD_S = 5.0  # records kept from before a session's first stroke
RECORDS_KEEP = 60  # newest records files kept (~1.5 MB per 45 min each)


class RecordLog:
    """The pulley's latest records, numbered and timed on arrival (time.monotonic())."""

    def __init__(self, size: int = BUFFER_RECORDS) -> None:
        self.records: deque[tuple[int, float, bytes]] = deque(maxlen=size)
        self._seq = 0
        self._lock = threading.Lock()

    def add(self, data: bytes, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        with self._lock:
            self._seq += 1
            self.records.append((self._seq, now, bytes(data)))

    def since(self, seq: int, mono_from: float = float("-inf")) -> list[tuple[int, float, bytes]]:
        """Records after seq (and not before mono_from), oldest first."""
        out = []
        with self._lock:
            for r in reversed(self.records):
                if r[0] <= seq or r[1] < mono_from:
                    break
                out.append(r)
        out.reverse()
        return out


class RecordWriter:
    """Saves the session's records to <session dir>/<id>.records.csv, adding what came in since the
    last call (the bridge calls update() once a second, as for the seat readings)."""

    HEADER = "t,hex\n"

    def __init__(self, directory: str, records: RecordLog) -> None:
        self.directory = Path(directory)
        self.records = records
        self._id: str | None = None
        self._t0 = 0.0
        self._seq = 0
        self._done: dict[str, int] = {}
        self._failed = False

    def path(self, session: str) -> Path:
        return self.directory / f"{session}.records.csv"

    def update(self, current: tuple[str, float] | None) -> int:
        """current: (session id, monotonic time of its first stroke), or None. Returns lines written."""
        if current is None:
            if self._id is not None:
                self._done[self._id] = self._seq
            self._id = None
            return 0
        session, t0 = current
        if session != self._id:
            if self._id is not None:
                self._done[self._id] = self._seq
            self._id, self._t0, self._seq = session, t0, self._done.get(session, 0)
            if not self._seq:
                self._prune()
        rows = self.records.since(self._seq, self._t0 - LEAD_S)
        if not rows:
            return 0
        path = self.path(session)
        try:
            new = not path.exists()
            with open(path, "a", encoding="ascii") as f:
                if new:
                    f.write(self.HEADER)
                f.writelines(f"{mono - self._t0:.3f},{data.hex()}\n" for _, mono, data in rows)
            if new:
                os.chmod(path, 0o644)
        except OSError as exc:
            if not self._failed:
                log.warning("Could not save pulley records to %s: %s", path, exc)
            self._failed = True
            return 0
        self._failed = False
        self._seq = rows[-1][0]
        return len(rows)

    def _prune(self) -> None:
        for old in sorted(self.directory.glob("*.records.csv"))[:-RECORDS_KEEP]:
            old.unlink(missing_ok=True)
