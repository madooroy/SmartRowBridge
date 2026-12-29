#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Write the calibration row as a FIT workout file for the Pi to follow (workout.py).

    python3 tools/calibration_workout.py [OUT.fit] [--rounds 10] [--minutes 1] [--drill pause]

30 minutes: 5 min WARM-UP, then ROUNDS x (LEGS FIRST, USUAL) of MINUTES each, then 5 min
COOL-DOWN. Every step at Easy (50-65 % of your FTP, which the Pi turns into watts when the workout
starts) and 19-21 strokes a minute, so the two kinds of stroke differ only in their order. The step
names show on the screens (LEGS FIRST in a band as each step begins, and in the countdown), and are
kept with the session, so tools/sequence_check.py can compare the two kinds without a video.

--drill pause: the pause-drill row instead: PAUSE (a short pause at legs flat, arms long and body
still forward, then swing and pull) against USUAL, at 17-19 strokes a minute, to see whether the
sensors see the drive order change.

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
DRILLS = {  # --drill: (workout name, the drill step's name, stroke rate)
    "legs": ("Calibration row", "LEGS FIRST", RATE_SPM),
    "pause": ("Pause drill row", "PAUSE", (17, 19)),
}
WARMUP_S, COOLDOWN_S = 300, 300


def steps(rounds: int, minutes: float, drill: str = "legs", practice: float = 0) -> list[tuple[str, float, int]]:
    """(name, seconds, FIT intensity) for each step."""
    out = [("WARM-UP", WARMUP_S, 2)]
    for _ in range(rounds):
        out += [(DRILLS[drill][1], 60 * minutes, 0), ("USUAL", 60 * minutes, 0)]
    if practice:  # one unbroken block after the drills: does the new form carry over?
        out.append(("PRACTICE", 60 * practice, 0))
    return out + [("COOL-DOWN", COOLDOWN_S, 3)]


def write(path: str, rounds: int = 10, minutes: float = 1.0, drill: str = "legs", practice: float = 0) -> None:
    from fit_tool.fit_file_builder import FitFileBuilder
    from fit_tool.profile.messages.file_id_message import FileIdMessage
    from fit_tool.profile.messages.workout_message import WorkoutMessage
    from fit_tool.profile.messages.workout_step_message import WorkoutStepMessage
    from fit_tool.profile.profile_type import FileType, Manufacturer

    plan = steps(rounds, minutes, drill, practice)
    title, _, rate = DRILLS[drill]
    if practice:
        title += f" + {practice:g} min practice"
    b = FitFileBuilder(auto_define=True, min_string_size=50)
    fid = FileIdMessage()
    fid.type = FileType.WORKOUT
    fid.manufacturer = Manufacturer.DEVELOPMENT.value
    fid.product = 1
    b.add(fid)
    w = WorkoutMessage()
    w.workout_name = title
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
        m.secondary_custom_target_cadence_low = rate[0]
        m.secondary_custom_target_cadence_high = rate[1]
        b.add(m)
    b.build().to_file(path)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("out", nargs="?", help="default: calibration-row.fit (pause-drill-row.fit with --drill pause)")
    ap.add_argument("--rounds", type=int, default=10)
    ap.add_argument("--minutes", type=float, default=1.0)
    ap.add_argument("--drill", choices=sorted(DRILLS), default="legs")
    ap.add_argument("--practice", type=float, default=0,
                    help="minutes of PRACTICE (best form, no drill) after the drills, before the cool-down")
    args = ap.parse_args()
    if args.rounds < 1 or args.minutes <= 0:
        ap.error("--rounds must be at least 1 and --minutes above 0")
    args.out = args.out or ("pause-drill-row.fit" if args.drill == "pause" else "calibration-row.fit")
    write(args.out, args.rounds, args.minutes, args.drill, args.practice)
    total = WARMUP_S + COOLDOWN_S + args.rounds * 2 * 60 * args.minutes + 60 * args.practice
    print(f"{args.out}: {DRILLS[args.drill][0]}{f' + {args.practice:g} min practice' if args.practice else ''}, {2 + 2 * args.rounds + bool(args.practice)} steps, {total / 60:.0f} min")


if __name__ == "__main__":
    main()
