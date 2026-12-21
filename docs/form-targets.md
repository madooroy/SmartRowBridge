# Form targets

The single reference for the form aims the coach, the reviews and Claude give Marc.
**Rule:** a form number (angle, ratio, timing) is only given as an aim if it is in this table,
with its source. A number that isn't here is looked up in a cited source and added first, or
said plainly to be unverified. Averages of good rowers are guides, not personal prescriptions;
a rowing coach's review of Marc's own video overrides them.

| Measure | Aim | Source (checked) | Marc now | How we measure it |
|---|---|---|---|---|
| Trunk lean at the catch | about **22°** forward (world-best average 22.5°; Kleshnev suggests about ±25° as optimal) | Kleshnev, *Rowing Styles: Analysis and Optimisation*, row2k ([link](https://www.row2k.com/features/5531/rowing-styles-analysis-and-optimisation-by-dr-valery-kleshnev/)); 7 Nov 2026 | 18–19° (7 Nov); 22° early on 1 Nov | `tools/pose_video.py` `catch_lean`: hip–shoulder line from vertical, side-on video |
| Layback at the finish | about **25°** back (world-best average 25°); "11 o'clock", leaning back slightly | Kleshnev (as above); RowPerfect, *How much layback is needed at the finish on ergs* ([link](https://rowperfect.co.uk/how-much-layback-is-needed-finish-position-on-ergs)); 7 Nov 2026 | 37–40° (7 Nov) | `finish_lean` (negative = behind vertical) |
| Drive : recovery | about **1:2** at low rates (nearer 1:1 only at high rates) | Ready All Row, *Ratio* ([link](https://readyallrow.org/tag/ratio/)); 7 Nov 2026 | 1:1.2–1.3 at ~20 spm (7 Nov) | coach rhythm: from 10 Nov 2026 seat sensor + pulley flag edges (measured, `phases.py`), before that the pulley flag (calibrated estimate); pose `drive`/`recovery` |
| Drive order | legs, then body, then arms, the body **starting to open as the legs are nearly straight** (a small overlap, not waiting until the knees are locked); arms last, once the back has swung through vertical. No number: the sources give the order and the moment, not a time | British Rowing, *British Rowing Technique* ("Once the legs are nearly straight, start to lean back a little", [link](https://www.britishrowing.org/indoor-rowing/go-row-indoor/how-to-indoor-row/british-rowing-technique/)); Concept2, *Indoor Rowing Technique* ("swing the back through the vertical position before finally adding the arm pull", [link](https://www.concept2.com/technique)); RowingChat podcast (activate the back before the legs are fully straight). Some guides say "once your legs are straight" (Peloton form guide) and one British Rowing page opens the hips at half leg extension; the overlap above is the common ground; 21 Dec 2026 | Marc thinks he waits a bit too long to open the swing (21 Dec). 21 Dec row: effort strokes stalled just after the peak (about 75 cm in) 14–25 %, rising with the push (2 % of strokes at 480–550 N peak, 33 % at 620–700 N), not with rate or recovery time; Easy 0–2 % | coach `stall_span` (a shoulder in the force curve just after the peak: the handover); pose `swing_vs_legs` (swing start minus legs done; negative = the body opens before the legs finish), `arms_vs_legs` |
| Recovery order | arms away, body over, then knees ("hands past the knees before the knees bend") | Standard sequence in the technique guides Marc shared (31 Oct); RowPerfect (as above) | knees lift with the body still ~5° back (7 Nov) | pose `lean_at_knees_up`; lidar seat parked after the finish |

Not set yet (needs a source before it becomes an aim): seat speed in the recovery, leg-drive time,
handle-minus-seat travel as a layback gauge (calibration only, 7 Nov: r = −0.37 within one row).

Changes to this file: say what changed, why and the source, in HANDOFF.md.
