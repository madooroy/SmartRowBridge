#!/usr/bin/env python3
"""Record what a WaterRower S4 monitor sends over USB, for working out its data (read only).

    python3 tools/s4_log.py [--port /dev/ttyACM0] [--out FILE] [--minutes 60]

Opens the S4's USB serial port (a USB CDC device, ID 04d8:000a), sends the S4's "USB" hello and
writes every line it sends to FILE, one per line: wall-clock time, seconds since start, the line.
The S4 answers the hello with "_WR_" and then reports on its own: "P<hex>" pulse counts from the
paddle's sensor, "SS"/"SE" at a stroke's start and end, and so on. Nothing is sent but the hello
(repeated if the S4 says nothing for 5 s), so it can't change the S4's settings or memory.
Stops after --minutes or Ctrl-C. Standard library only; doesn't touch the bridge.
"""

from __future__ import annotations

import argparse
import os
import select
import termios
import time


def open_port(path: str) -> int:
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    attrs = termios.tcgetattr(fd)
    attrs[0] = 0  # iflag: raw
    attrs[1] = 0  # oflag
    attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL  # cflag
    attrs[3] = 0  # lflag: no echo, not canonical
    attrs[4] = attrs[5] = termios.B19200  # (ignored by a CDC device; what the S4 documents)
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    termios.tcflush(fd, termios.TCIOFLUSH)
    return fd


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", default="/dev/ttyACM0")
    ap.add_argument("--out", default=time.strftime("s4-%Y-%m-%dT%H%M.log"))
    ap.add_argument("--minutes", type=float, default=60)
    args = ap.parse_args()

    fd = open_port(args.port)
    start = time.monotonic()
    end = start + 60 * args.minutes
    last_heard = last_hello = 0.0
    buf = b""
    lines = 0
    with open(args.out, "w", encoding="utf-8", buffering=1) as out:
        out.write(f"# S4 log from {args.port}, started {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        try:
            while time.monotonic() < end:
                now = time.monotonic()
                if now - max(last_heard, last_hello) > 5:
                    os.write(fd, b"USB\r\n")
                    last_hello = now
                    out.write(f"{time.time():.3f}\t{now - start:.3f}\t> USB\n")
                ready, _, _ = select.select([fd], [], [], 0.5)
                if not ready:
                    continue
                try:
                    chunk = os.read(fd, 4096)
                except BlockingIOError:
                    continue
                if not chunk:
                    continue
                last_heard = time.monotonic()
                buf += chunk
                *done, buf = buf.replace(b"\r", b"\n").split(b"\n")
                for raw in done:
                    if raw:
                        out.write(f"{time.time():.3f}\t{last_heard - start:.3f}\t{raw.decode('ascii', 'replace')}\n")
                        lines += 1
        except KeyboardInterrupt:
            pass
        finally:
            os.close(fd)
    print(f"{args.out}: {lines} lines in {time.monotonic() - start:.0f} s")


if __name__ == "__main__":
    main()
