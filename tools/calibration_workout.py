#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Write the calibration row as a FIT workout file for the Pi to follow (workout.py).

    python3 tools/calibration_workout.py [OUT.fit] [--rounds 10] [--minutes 1]

About 28 minutes: 5 min WARM-UP, then ROUNDS x (LEGS FIRST, USUAL) of MINUTES each, then 3 min
COOL-DOWN. Every step at Easy (50-65 % of your FTP, which the Pi turns into watts when the workout
starts) and 19-21 strokes a minute, so the two kinds of stroke differ only in their order. The step
names show on the screens (LEGS FIRST in a band as each step begins, and in the countdown), and are
kept with the session, so tools/sequence_check.py can compare the two kinds without a video.

Copy it to the Pi's workouts folder; it starts with your next stroke:
    scp calibration-row.fit pi@192.168.100.106:/var/lib/smartrow-bridge/workouts/
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from smartrow_bridge import workout  # noqa: E402

EASY_PCT = (50, 65)  # % of FTP: inside Easy (coach.FTP_BOUNDS_PCT: 44-72 %)
RATE_SPM = (19, 21)
WARMUP_S, COOLDOWN_S = 300, 180


def steps(rounds: int, minutes: float) -> list[tuple[str, float, int]]:
    """(name, seconds, FIT intensity) for each step."""
    out = [("WARM-UP", WARMUP_S, 2)]
    for _ in range(rounds):
        out += [("LEGS FIRST", 60 * minutes, 0), ("USUAL", 60 * minutes, 0)]
    return out + [("COOL-DOWN", COOLDOWN_S, 3)]


def write(path: str, rounds: int = 10, minutes: float = 1.0) -> None:
    from fit_tool.fit_file_builder import FitFileBuilder
    from fit_tool.profile.messages.file_id_message import FileIdMessage
    from fit_tool.profile.messages.workout_message import WorkoutMessage
    from fit_tool.profile.messages.workout_step_message import WorkoutStepMessage
    from fit_tool.profile.profile_type import FileType, Manufacturer

    plan = steps(rounds, minutes)
    b = FitFileBuilder(auto_define=True, min_string_size=50)
    fid = FileIdMessage()
    fid.type = FileType.WORKOUT
    fid.manufacturer = Manufacturer.DEVELOPMENT.value
    fid.product = 1
    b.add(fid)
    w = WorkoutMessage()
    w.workout_name = "Calibration row"
    w.sport = 15  # rowing
    w.sub_sport = 14  # indoor rowing
    w.num_valid_steps = len(plan)
    b.add(w)
    for i, (name, seconds, intensity) in enumerate(plan):
        m = WorkoutStepMessage()
        m.message_index = i
        m.workout_step_name = name
        m.duration_type = workout.DUR_TIME
        m.duration_time = float(seconds)
        m.intensity = intensity
        m.target_type = 10  # power (lap): % of FTP, as intervals.icu writes it
        m.custom_target_power_low = EASY_PCT[0]
        m.custom_target_power_high = EASY_PCT[1]
        m.secondary_target_type = workout.CADENCE_TARGET
        m.secondary_custom_target_cadence_low = RATE_SPM[0]
        m.secondary_custom_target_cadence_high = RATE_SPM[1]
        b.add(m)
    b.build().to_file(path)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("out", nargs="?", default="calibration-row.fit")
    ap.add_argument("--rounds", type=int, default=10)
    ap.add_argument("--minutes", type=float, default=1.0)
    args = ap.parse_args()
    if args.rounds < 1 or args.minutes <= 0:
        ap.error("--rounds must be at least 1 and --minutes above 0")
    write(args.out, args.rounds, args.minutes)
    total = WARMUP_S + COOLDOWN_S + args.rounds * 2 * 60 * args.minutes
    print(f"{args.out}: Calibration row, {2 + 2 * args.rounds} steps, {total / 60:.0f} min")


if __name__ == "__main__":
    main()
