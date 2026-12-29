#!/usr/bin/env python3
"""Pages of the Peloton class library for GitHub: skylines and tables GitHub draws, private, on any device.

    python3 tools/library_pages.py CLASSES_JSON OUT_DIR [--updated "11 Dec 2026, 06:17"]

Writes into OUT_DIR (tools/publish_library.sh runs it on the copy of the private repository):
    README.md              lengths, with counts and links
    <m>-min.md             each class length, newest first
    <m>-min-hardest.md     the same, highest intensity (IF) first
    <m>-min-easiest.md     the same, lowest intensity (IF) first (classes without an IF last)
    taken.md               the classes you've taken, most recent first
    sky/<id>.svg           one skyline per class, drawn like the Pi's Classes page (violet = drill)
Skylines are only rewritten when they change, so a daily copy stays small. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

# Same colours and heights as the Pi's Classes page (smartrow_bridge/web/index.html, LEVELS, LEVEL_HEIGHT).
LEVELS = {-1: ("Recovery", "#878787"), 0: ("Easy", "#5aa5f0"), 1: ("Moderate", "#46cd5f"),
          2: ("Challenging", "#f5af2d"), 3: ("Max", "#eb4b41")}
HEIGHT = {-1: 0.28, 0: 0.42, 1: 0.62, 2: 0.82, 3: 1.0}
DRILL = "#b48cf0"
GAP = "#c8c8c8"
H = 40
PELOTON = "https://members.onepeloton.com/classes/rowing?modal=classDetailsModal&classId={}"


def skyline(c: dict) -> str:
    """The class plan as an SVG step graph over its rowing window."""
    w0, w1 = c.get("w") or [0, c["len"]]
    total = max(1, w1 - w0)
    parts = [f'<rect width="{total}" height="{H}" fill="#f6f8fa"/>']
    for a, b in c.get("dr") or []:  # drill stretches: no target, so a violet band shows what they are
        parts.append(f'<rect x="{a - w0}" y="{H * 0.3:g}" width="{b}" height="{H * 0.7:g}" fill="{DRILL}" fill-opacity="0.75"/>')
    at = w0
    for a, b, lv, _rate in [*c.get("p", []), [w1, 0, None, None]]:
        if a > at:
            parts.append(f'<rect x="{at - w0}" y="{H - 2}" width="{a - at}" height="2" fill="{GAP}"/>')
        if lv is not None and lv in LEVELS:
            h = H * HEIGHT[lv]
            parts.append(f'<rect x="{a - w0}" y="{H - h:g}" width="{b}" height="{h:g}" fill="{LEVELS[lv][1]}"/>')
        at = max(at, a + b)
    ref = H * (1 - HEIGHT[2])
    parts.append(f'<line x1="0" x2="{total}" y1="{ref:g}" y2="{ref:g}" stroke="#878787" stroke-width="0.6" '
                 f'stroke-dasharray="6 6" vector-effect="non-scaling-stroke"/>')
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {H}" width="220" height="34" '
            f'preserveAspectRatio="none">{"".join(parts)}</svg>\n')


def clock(s: int) -> str:
    return f"{s // 60}:{s % 60:02d}"


def day(t: float) -> str:
    return time.strftime("%-d %b %Y", time.localtime(t))


def harder(c: dict) -> str:
    totals = {int(k): v for k, v in (c.get("s") or {}).items()}
    out = [f"{LEVELS[k][0]} {clock(totals[k])}" for k in (1, 2, 3) if totals.get(k)]
    return " · ".join(out) or "—"


def you(c: dict) -> str:
    taken = c.get("taken") or []
    if not taken:
        return ""
    last = max(t for t, _ in taken)
    return f"✓ {len(taken)}×, last {time.strftime('%-d %b', time.localtime(last))}"


def row(c: dict) -> str:
    cell = lambda s: str(s).replace("|", "\\|")
    star = "★ " if c.get("fav") else ""
    title = f"[{star}{cell(c['t'])}]({PELOTON.format(c['id'])})<br><sub>{cell(c.get('i') or '')} · {day(c['d'])}</sub>"
    sky = f'<img src="sky/{c["id"]}.svg" width="220" height="34" alt="skyline">'
    rating = f"{c['r']:.1f}" if c.get("r") else "—"
    return f"| {sky} | {title} | {c.get('if') or 0:.2f} | {harder(c)} | {rating} | {you(c)} |"


HEAD = "| Skyline | Class | IF | Moderate and harder | Difficulty | You |\n|---|---|--:|---|--:|---|"


def key() -> str:
    return ("Colours: grey Recovery · blue Easy · green Moderate · amber Challenging · red Max · "
            "violet drill (no target). Dashed line: Challenging.")


def nav(lengths: list[int], here: str) -> str:
    links = " ".join(f"**{m}**" if here == f"{m}-min" else f"[{m}]({m}-min.md)" for m in lengths)
    return f"[← All lengths](README.md) · Lengths (min): {links} · [Taken](taken.md)"


def write_if_changed(path: Path, text: str) -> None:
    if not path.exists() or path.read_text(encoding="utf-8") != text:
        path.write_text(text, encoding="utf-8")


def build(classes_json: Path, out: Path, updated: str) -> dict:
    data = json.loads(classes_json.read_text(encoding="utf-8"))
    classes = [c for c in data.get("classes", []) if c.get("p") and c.get("id")]
    (out / "sky").mkdir(parents=True, exist_ok=True)
    keep = set()
    for c in classes:
        name = f"{c['id']}.svg"
        keep.add(name)
        write_if_changed(out / "sky" / name, skyline(c))
    for old in (out / "sky").glob("*.svg"):
        if old.name not in keep:
            old.unlink()

    by_len: dict[int, list] = {}
    for c in classes:
        by_len.setdefault(int(c.get("m") or round(c["len"] / 60)), []).append(c)
    lengths = sorted(by_len)
    stamp = f"Updated by the Pi: {updated}." if updated else ""

    for m, group in by_len.items():
        newest = sorted(group, key=lambda c: -c["d"])
        hardest = sorted(group, key=lambda c: (-(c.get("if") or 0), -c["d"]))
        easiest = sorted(group, key=lambda c: (c.get("if") is None, c.get("if") or 0, -c["d"]))
        orders = ((f"{m}-min", newest, "newest first"), (f"{m}-min-hardest", hardest, "highest intensity (IF) first"),
                  (f"{m}-min-easiest", easiest, "lowest intensity (IF) first"))
        labels = {f"{m}-min": "newest first", f"{m}-min-hardest": "hardest first", f"{m}-min-easiest": "easiest first"}
        for name, rows, order in orders:
            other = " · ".join(f"[{labels[n]}]({n}.md)" for n, _, _ in orders if n != name)
            text = (f"# {m}-minute row classes\n\n{nav(lengths, f'{m}-min')}\n\n"
                    f"{len(rows)} classes, {order} ({other}). Each title opens the class in Peloton.\n\n"
                    f"{key()}\n\n{HEAD}\n" + "\n".join(row(c) for c in rows) + "\n")
            write_if_changed(out / f"{name}.md", text)

    taken = sorted((c for c in classes if c.get("taken")), key=lambda c: -max(t for t, _ in c["taken"]))
    write_if_changed(out / "taken.md",
                     f"# Classes you've taken\n\n{nav(lengths, 'taken')}\n\n{len(taken)} classes, most recently "
                     f"taken first.\n\n{key()}\n\n{HEAD}\n" + "\n".join(row(c) for c in taken) + "\n")

    lines = [f"| [{m} minutes]({m}-min.md) | {len(by_len[m])} | [hardest first]({m}-min-hardest.md) · "
             f"[easiest first]({m}-min-easiest.md) |" for m in lengths]
    write_if_changed(out / "README.md",
                     f"# Peloton row classes\n\n{len(classes)} classes with a plan. {stamp}\n\n"
                     f"| Length | Classes | |\n|---|--:|---|\n" + "\n".join(lines) +
                     f"\n\n[Classes you've taken ({len(taken)})](taken.md)\n\n{key()}\n")
    return {"classes": len(classes), "lengths": lengths, "taken": len(taken)}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("classes_json")
    ap.add_argument("out_dir")
    ap.add_argument("--updated", default=time.strftime("%-d %b %Y, %H:%M"))
    args = ap.parse_args()
    r = build(Path(args.classes_json), Path(args.out_dir), args.updated)
    print(f"Class pages: {r['classes']} classes, lengths {r['lengths']}, {r['taken']} taken")


if __name__ == "__main__":
    main()
