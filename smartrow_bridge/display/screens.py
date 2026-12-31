"""Draws the screens for the 320 x 240 Display HAT Mini. Pure Pillow: no hardware needed.

Every function returns a PIL image; the hardware module only copies it to the LCD,
and `python -m smartrow_bridge.display --preview DIR` saves them as PNG files.

Button hints are small tabs in the corners next to the buttons (A top left,
B bottom left, X top right, Y bottom right): a power symbol on A, and on B the
screen it switches to.
"""

from __future__ import annotations

import math

from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

FORCE_HALF = 12  # samples in the first half of the drive (smartrow_bridge.coach.back_share)

WIDTH, HEIGHT = 320, 240

BG = (0, 0, 0)
FG = (240, 240, 240)
DIM = (135, 135, 135)
FAINT = (70, 70, 70)
TILE = (26, 26, 26)
GREEN = (70, 205, 95)
AMBER = (245, 175, 45)
BLUE = (90, 165, 240)  # the force curve during steady rowing (no cue: steady is the reference)
RED = (235, 75, 65)
GAP = (215, 215, 215)  # force missing in the finish, against the steady shape

STALE_AFTER_S = 5.0  # status file older than this: the bridge is not running
BOOT_GRACE_S = 90.0  # before this much uptime, a missing bridge is still "starting"

_FONT_DIRS = (
    "/usr/share/fonts/truetype/dejavu",
    "/usr/share/fonts/dejavu",
)


@lru_cache(maxsize=None)
def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    for directory in _FONT_DIRS:
        path = Path(directory) / name
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default(size)  # Pillow >= 10.1: a scalable built-in font


def _fit(draw: ImageDraw.ImageDraw, text: str, size: int, max_width: int, bold: bool = False):
    """The largest font up to `size` in which text fits max_width."""
    while size > 10:
        f = font(size, bold)
        if draw.textlength(text, font=f) <= max_width:
            return f
        size -= 2
    return font(size, bold)


def _canvas() -> tuple[Image.Image, ImageDraw.ImageDraw]:
    image = Image.new("RGB", (WIDTH, HEIGHT), BG)
    return image, ImageDraw.Draw(image)


def _icon_power(draw: ImageDraw.ImageDraw, cx: int, cy: int, r: int, colour) -> None:
    """The standard power symbol: a circle open at the top, a line through the gap."""
    draw.arc((cx - r, cy - r, cx + r, cy + r), start=-50, end=230, fill=colour, width=2)
    draw.line((cx, cy - r - 1, cx, cy), fill=colour, width=2)


def _icon_rowing(draw: ImageDraw.ImageDraw, cx: int, cy: int, r: int, colour) -> None:
    """Rowing figures: three bars of a bar chart."""
    for i, h in enumerate((0.5, 1.0, 0.75)):
        x = cx - r + 1 + i * (2 * r // 3 + 1)
        draw.rectangle((x, cy + r - int(2 * r * h), x + 3, cy + r), fill=colour)


def _icon_status(draw: ImageDraw.ImageDraw, cx: int, cy: int, r: int, colour) -> None:
    """Status list: three dots with lines, like the status screen's rows."""
    for i in range(3):
        y = cy - r + 2 + i * (r - 1)
        draw.ellipse((cx - r, y - 2, cx - r + 4, y + 2), fill=colour)
        draw.line((cx - r + 7, y, cx + r, y), fill=colour, width=2)


def _icon_curve(draw: ImageDraw.ImageDraw, cx: int, cy: int, r: int, colour) -> None:
    """Force curve: a single hump."""
    draw.arc((cx - r, cy - r + 2, cx + r, cy + r + 8), start=200, end=340, fill=colour, width=2)
    draw.line((cx - r, cy + r, cx + r, cy + r), fill=colour, width=1)


def _icon_check(draw: ImageDraw.ImageDraw, cx: int, cy: int, r: int, colour) -> None:
    """Done: a tick."""
    draw.line((cx - r, cy, cx - r // 3, cy + r - 1, cx + r, cy - r + 1), fill=colour, width=3, joint="curve")


def _icon_close(draw: ImageDraw.ImageDraw, cx: int, cy: int, r: int, colour) -> None:
    """Cancel: a cross."""
    d = r - 2
    draw.line((cx - d, cy - d, cx + d, cy + d), fill=colour, width=2)
    draw.line((cx - d, cy + d, cx + d, cy - d), fill=colour, width=2)


_ICONS = {"power": _icon_power, "rowing": _icon_rowing, "status": _icon_status, "curve": _icon_curve,
          "check": _icon_check, "close": _icon_close}


def add_tab(image: Image.Image, corner: str, icon: str, label: str) -> Image.Image:
    """Put a button tab on a finished screen (used for Y: Done, when there is a session to finish)."""
    _button(ImageDraw.Draw(image), corner, icon, label)
    return image


def _button(draw: ImageDraw.ImageDraw, corner: str, icon: str, label: str, colour=None) -> None:
    """A small tab in the screen corner next to a button: icon + word."""
    f = font(13)
    tab_h, r = 22, 7
    width = 8 + 2 * r + 6 + int(draw.textlength(label, font=f)) + 8
    left = corner in ("A", "B")
    top = corner in ("A", "X")
    x0 = 0 if left else WIDTH - width
    y0 = 0 if top else HEIGHT - tab_h
    draw.rounded_rectangle((x0 - 8 if left else x0, y0 - 8 if top else y0,
                            x0 + width if left else WIDTH + 8, y0 + tab_h if top else HEIGHT + 8),
                           radius=8, fill=TILE)
    _ICONS[icon](draw, x0 + 8 + r, y0 + tab_h // 2, r, FG)
    draw.text((x0 + 8 + 2 * r + 6, y0 + tab_h // 2), label, font=f, fill=colour or FG, anchor="lm")


def _hints(draw: ImageDraw.ImageDraw, view: str, x_label: str | None = None, drill: bool = False) -> None:
    """A: hold to switch off. B: go to the other screen; held: drills on/off. X (optional): the last interval."""
    _button(draw, "A", "power", "Hold: off")
    if view == "status":  # short: the web page's address sits beside it (the hold works here too)
        _button(draw, "B", "rowing", "Drills on" if drill else "Rowing", AMBER if drill else FG)
    else:
        _button(draw, "B", "status", "Status \u00b7 " + ("DRILLS ON" if drill else "Hold: drills"),
                AMBER if drill else FG)
    if x_label:
        _button(draw, "X", "curve", x_label)


def _centered(draw: ImageDraw.ImageDraw, lines: list[tuple[str, int, bool, tuple]], centre_y: int = HEIGHT // 2):
    """Lines of (text, size, bold, colour), centred as a block."""
    gap = 10
    fonts = [_fit(draw, text, size, WIDTH - 24, bold) for text, size, bold, _ in lines]
    heights = [f.size for f in fonts]
    y = centre_y - (sum(heights) + gap * (len(lines) - 1)) // 2
    for (text, _, _, colour), f, h in zip(lines, fonts, heights):
        draw.text((WIDTH // 2, y + h // 2), text, font=f, fill=colour, anchor="mm")
        y += h + gap


def bridge_state(status: dict | None, now: float, uptime: float) -> str:
    """'ok' when the status file is fresh, else 'starting' (early in boot) or 'down'."""
    if status and now - float(status.get("time", 0)) <= STALE_AFTER_S:
        return "ok"
    return "starting" if uptime < BOOT_GRACE_S else "down"


def format_pace(seconds: int) -> str:
    return f"{seconds // 60}:{seconds % 60:02d}" if seconds > 0 else "–"


def format_time(seconds: int) -> str:
    hours, rest = divmod(max(0, int(seconds)), 3600)
    return f"{hours}:{rest // 60:02d}:{rest % 60:02d}" if hours else f"{rest // 60}:{rest % 60:02d}"


# ---------------------------------------------------------------- planned workout

TARGET_COLOURS = {"on": GREEN, "under": AMBER, "over": AMBER}


def _workout(status: dict | None) -> dict | None:
    """The planned workout being followed (coach state "workout"), when it is running."""
    w = ((status or {}).get("coach") or {}).get("workout")
    return w if w and w.get("state") == "running" else None


def workout_left(w: dict) -> str:
    """Time or metres left in the step."""
    return format_time(w["left"]) if w.get("kind") == "time" else f"{w['left']} m"


def workout_target(w: dict) -> str:
    if w.get("target_w") is None:
        return "free"
    if w.get("low_w") is not None and w.get("high_w") is not None and w["low_w"] != w["high_w"]:
        return f"{w['low_w']}\u2013{w['high_w']}"
    return str(w["target_w"])


def workout_rate(w: dict | None) -> str | None:
    """The step's stroke-rate range (a FIT workout's second target), or None without one."""
    if not w or w.get("spm_low") is None:
        return None
    return str(w["spm_low"]) if w["spm_low"] == w.get("spm_high") else f"{w['spm_low']}\u2013{w['spm_high']}"


# Heart-rate zones, coloured as on the session cards (grey, blue, green, amber, red, then purple).
HR_COLOURS = [DIM, BLUE, GREEN, AMBER, RED, (216, 96, 168), (216, 96, 168)]


def hr_now(status: dict | None) -> tuple[str, tuple] | None:
    """Heart rate and its zone ("\u2665 146 Z3") in the zone's colour, from your intervals.icu zones."""
    bpm = ((status or {}).get("metrics") or {}).get("heart_rate_bpm")
    if not bpm:
        return None
    tops = ((((status or {}).get("coach") or {}).get("hr_zones") or {}).get("tops")) or []
    if not tops:
        return f"\u2665 {bpm}", FG
    zone = next((i for i, top in enumerate(tops) if bpm <= top), len(tops) - 1)
    return f"\u2665 {bpm} Z{zone + 1}", HR_COLOURS[min(zone, len(HR_COLOURS) - 1)]


def hr_bands(tops: list) -> list[tuple[float, float, tuple]]:
    """The zones as (low, high, colour) in bpm; zone 1 starts as far below its top as zone 2 is wide."""
    floor = tops[0] - (tops[1] - tops[0]) if len(tops) > 1 else tops[0] - 20
    return [(tops[k - 1] if k else floor, top, HR_COLOURS[min(k, len(HR_COLOURS) - 1)]) for k, top in enumerate(tops)]


def _hr_top(draw: ImageDraw.ImageDraw, status: dict | None, right: int = WIDTH - 8) -> bool:
    """Heart rate in the top line, between the hint tab and `right`: the number, then the zone bar (each
    zone as wide as its bpm range, the current one at full colour) with a marker where you are. True when drawn."""
    bpm = ((status or {}).get("metrics") or {}).get("heart_rate_bpm")
    hr = hr_now(status)
    if not hr:
        return False
    tops = ((((status or {}).get("coach") or {}).get("hr_zones") or {}).get("tops")) or []
    x = 94  # clear of the A tab
    draw.text((x, 12), f"\u2665{bpm}", font=font(15, True), fill=hr[1], anchor="lm")
    if not tops:
        return True
    x0 = x + int(draw.textlength(f"\u2665{bpm}", font=font(15, True))) + 6
    bands, (lo, hi) = hr_bands(tops), (hr_bands(tops)[0][0], tops[-1])
    span, zone = hi - lo, next((i for i, top in enumerate(tops) if bpm <= top), len(tops) - 1)
    w = right - x0
    for k, (b_lo, b_hi, colour) in enumerate(bands):
        c = colour if k == zone else _shade(colour, 0.35)
        draw.rectangle((x0 + (b_lo - lo) / span * w + (1 if k else 0), 8, x0 + (b_hi - lo) / span * w, 16), fill=c)
    mx = x0 + max(0.0, min(1.0, (bpm - lo) / span)) * w
    draw.rounded_rectangle((mx - 3, 3, mx + 3, 21), radius=2, fill=FG, outline=BG)
    return True


def power_now(status: dict | None, watts) -> dict | None:
    """Your watts within the intensity bands (Recovery to Max, coloured as the countdown): the bands as
    (low, high, colour) (Recovery from 0, Max as wide as Challenging), which one you're in, its name and
    colour, and `edges`, the bottom of each band in watts (shown at the borders as on Peloton's power
    zone bar). None without bands (no FTP or Easy yet) or watts."""
    bands = (((status or {}).get("coach") or {}).get("power_bands")) or []
    if len(bands) < 3 or watts is None:
        return None
    cuts = [b[1] for b in bands[1:]]
    top = cuts[-1] + (cuts[-1] - cuts[-2])
    out = [(a if a is not None else 0, b if b is not None else top, ZONE_COLOURS.get(name, DIM)) for name, a, b in bands]
    k = next((i for i, (_, b_hi, _) in enumerate(out) if watts < b_hi), len(out) - 1)
    return {"bands": out, "zone": k, "name": bands[k][0], "colour": out[k][2], "value": watts, "edges": [0, *cuts]}


def hr_bar_data(status: dict | None) -> dict | None:
    """Heart rate within your zones, in the shape power_now gives (for _zone_bar), with % of max."""
    bpm = ((status or {}).get("metrics") or {}).get("heart_rate_bpm")
    hz = (((status or {}).get("coach") or {}).get("hr_zones") or {})
    tops = hz.get("tops") or []
    if not bpm or not tops:
        return None
    zone = next((i for i, top in enumerate(tops) if bpm <= top), len(tops) - 1)
    bands = hr_bands(tops)
    return {"bands": bands, "zone": zone, "colour": bands[zone][2], "value": bpm,
            "max_pct": round(bpm * 100 / hz["max_hr"]) if hz.get("max_hr") else None}


BAR_H = 6  # the power and heart-rate bars: the same height and width
ZONE_EMPTY = (46, 46, 46)


def _zone_bar(draw: ImageDraw.ImageDraw, y: int, data: dict, numbers_y: int | None = None) -> None:
    """A zone bar across the screen from y, as on Peloton's screens: one equal segment per zone, those below
    yours filled in their colours, yours as far as you are into it, those above dark. With numbers_y, the
    bottom of each zone (data["edges"]) at its border underneath."""
    x0, x1, gap = 8, WIDTH - 8, 3
    n = len(data["bands"])
    seg = (x1 - x0 - gap * (n - 1)) / n
    for k, (b_lo, b_hi, colour) in enumerate(data["bands"]):
        sx = x0 + k * (seg + gap)
        draw.rounded_rectangle((sx, y, sx + seg, y + BAR_H), radius=BAR_H // 2, fill=ZONE_EMPTY)
        f = 1.0 if k < data["zone"] else 0.0
        if k == data["zone"]:
            f = max(0.06, min(1.0, (data["value"] - b_lo) / (b_hi - b_lo)))
        if f > 0:
            draw.rounded_rectangle((sx, y, sx + max(BAR_H, seg * f), y + BAR_H), radius=BAR_H // 2, fill=colour)
    if numbers_y is not None and data.get("edges"):
        for k, v in enumerate(data["edges"]):
            bx = x0 + k * (seg + gap) - gap / 2 if k else x0 + 3
            here = k == data["zone"]
            draw.text((bx, numbers_y), str(v), font=font(10, here), fill=data["colour"] if here else DIM, anchor="mm")


def rate_text(status: dict) -> str:
    """The live stroke rate to a tenth: the coach's average of the last 3 strokes (the pulley's own rate
    without the coach)."""
    c, m = status.get("coach") or {}, status.get("metrics") or {}
    v = c.get("rate_spm") if c.get("rate_spm") is not None else m.get("stroke_rate_spm", 0)
    return f"{(v or 0):.1f}"


def _is_rate(value: str) -> bool:
    whole, _, tenth = value.partition(".")
    return whole.isdigit() and len(tenth) == 1 and tenth.isdigit()


def _draw_rate(draw: ImageDraw.ImageDraw, cx: float, cy: float, value: str, big, colour, bold: bool = False) -> None:
    """A rate centred at (cx, cy): the whole strokes in `big`, the tenth at 55 % and raised."""
    whole, tenth = value.split(".")
    small = font(max(8, round(big.size * 0.55)), bold)
    ww, tw = draw.textlength(whole, font=big), draw.textlength("." + tenth, font=small)
    x = cx - (ww + tw) / 2
    draw.text((x, cy), whole, font=big, fill=colour, anchor="lm")
    top = cy - big.size * 0.36  # the tenth's top level with the top of the digits
    draw.text((x + ww, top), "." + tenth, font=small, fill=colour, anchor="lt")


def _metrics_top(draw: ImageDraw.ImageDraw, cols: list[tuple[str, str, tuple]], status: dict, watts) -> None:
    """As the SmartRow app (and the floating window): three numbers evenly spaced, each over its label;
    watts in their intensity band's colour; the power zone bar under them with each band's bottom in watts."""
    pw = power_now(status, watts)
    cw = (WIDTH - 8) / 3
    for k, (value, label, colour) in enumerate(cols):
        cx = 4 + cw * (k + 0.5)
        if k == 0 and pw and value != "\u2013":
            colour = pw["colour"]
        if k == 1 and _is_rate(value):  # the rate: its tenth smaller and raised, as SmartRow
            _draw_rate(draw, cx, 37, value, _fit(draw, value.split(".")[0] + "00", 30, int(cw) - 8), colour)
        else:
            draw.text((cx, 37), value, font=_fit(draw, value, 30, int(cw) - 8), fill=colour, anchor="mm")
        off = label.endswith("!")  # a rate target you're outside of: the label in amber
        label = label.rstrip("!")
        draw.text((cx, 57), label, font=_fit(draw, label, 11, int(cw) - 6), fill=AMBER if off else DIM, anchor="mm")
    if pw:
        _zone_bar(draw, 66, pw, 82)


def _hr_bottom(draw: ImageDraw.ImageDraw, status: dict) -> bool:
    """As Peloton's heart-rate box, along the bottom: zone, heart rate and % of max over the zone bar
    (the same bar as the power's). True when drawn."""
    hr = hr_bar_data(status)
    if hr:
        draw.text((8, 197), f"ZONE {hr['zone'] + 1}", font=font(11, True), fill=hr["colour"], anchor="lm")
        draw.text((WIDTH // 2, 196), f"\u2665 {hr['value']}", font=font(14, True), fill=hr["colour"], anchor="mm")
        if hr.get("max_pct"):
            draw.text((WIDTH - 8, 197), f"{hr['max_pct']}% MAX", font=font(11), fill=DIM, anchor="rm")
        _zone_bar(draw, 205, hr)
    return bool(hr)


def workout_next(w: dict) -> str:
    n = w.get("next")
    if not n:
        return "last step"
    return "next " + _step_text(n.get("target_w"), n["kind"], n["length"], n.get("name") or "")


# The countdown to the next step (the web page and floating window draw the same): a heads-up
# band from SOON_S seconds out, then a big 3, 2, 1 in the colour of the next step's effort level,
# then "GO" with the new target for GO_S seconds. Times come from the status file (written once
# a second) and are carried forward to now with its timestamp, so the digits change on time.
SOON_S, COUNT_S, GO_S = 10.0, 3.0, 1.5
NAME_S = 8.0  # a named step (e.g. LEGS FIRST): its name in a band for this long after it begins
ZONE_COLOURS = {"Recovery": (139, 148, 158), "Easy": (46, 160, 67), "Moderate": (227, 192, 42),
                "Challenging": (240, 136, 62), "Max": (229, 83, 75)}  # as the Workout card's blocks
# The HAT's LED (only dim red, green and blue to mix): what each effort level lights at "GO".
ZONE_LEDS = {"Recovery": "blue", "Easy": "green", "Moderate": "yellow", "Challenging": "red", "Max": "magenta"}


def _step_text(target_w, kind: str, length: float, name: str = "") -> str:
    """A step as "180 W · 1:00", or with its name "LEGS FIRST · 1:00" ("LEGS FIRST · 180 W · 1:00")."""
    what = f"{target_w} W" if target_w is not None else ("" if name else "free")
    parts = [p for p in (name.strip().upper(), what) if p]
    return " \u00b7 ".join(parts + [format_time(int(length)) if kind == "time" else f"{int(length)} m"])


def countdown(status: dict | None, now: float) -> dict | None:
    """{"phase": "soon" | "count" | "go" | "name", "left": seconds to the change, "digit", "text", "zone"},
    or None.

    "soon" and "count" are about the next step ("text": its target and length); "go" is the step just
    begun, or about to begin when the bridge hasn't written the change yet; "name": a named step's
    name in a band, after GO, until NAME_S into the step (the first step too)."""
    w = _workout(status)
    if not w:
        return None
    age = max(0.0, now - float((status or {}).get("time", now)))
    nxt = w.get("next")
    if w.get("step", 1) > 1 and w.get("step_elapsed_s") is not None and w["step_elapsed_s"] + age < GO_S:
        return {"phase": "go", "left": 0.0, "digit": None, "zone": w.get("zone"),
                "text": _step_text(w.get("target_w"), w.get("kind", "time"), w.get("length", 0), w.get("step_name") or "")}
    left = w["left_s"] - age if nxt and w.get("left_s") is not None else None
    name = (w.get("step_name") or "").strip()
    if name and w.get("step_elapsed_s") is not None and w["step_elapsed_s"] + age < NAME_S \
            and (left is None or left > SOON_S):
        return {"phase": "name", "left": left, "digit": None, "zone": w.get("zone"), "text": name.upper()}
    if left is None:
        return None
    text = _step_text(nxt.get("target_w"), nxt["kind"], nxt["length"], nxt.get("name") or "")
    if left <= 0:  # the bridge hasn't written the change yet: GO on a time step (exact), wait on a distance
        return ({"phase": "go", "left": 0.0, "digit": None, "zone": nxt.get("zone"), "text": text}
                if w.get("kind", "time") == "time" else None)
    if left <= COUNT_S:
        return {"phase": "count", "left": left, "digit": math.ceil(left), "zone": nxt.get("zone"), "text": text}
    if left <= SOON_S:
        return {"phase": "soon", "left": left, "digit": math.ceil(left), "zone": nxt.get("zone"), "text": text}
    return None


def countdown_led(cd: dict | None) -> str | None:
    """The LED during the countdown: amber (red and green) for the first half of each of 3, 2, 1;
    the next step's colour at GO. None: the LED as it would be anyway."""
    if not cd:
        return None
    if cd["phase"] == "count":
        return "yellow" if cd["left"] - math.floor(cd["left"]) > 0.5 or cd["left"] == math.floor(cd["left"]) else "off"
    if cd["phase"] == "go":
        return ZONE_LEDS.get(cd.get("zone"), "white")
    return None


def film_badge(image: Image.Image) -> Image.Image:
    """Film mode: a small green FILM label in the top-right corner, so it isn't left on by mistake."""
    out = image.copy()
    draw = ImageDraw.Draw(out)
    w = image.size[0]
    draw.rounded_rectangle((w - 58, 4, w - 4, 22), radius=4, fill=GREEN)
    draw.text((w - 31, 13), "FILM", font=font(12, True), fill=BG, anchor="mm")
    return out


def countdown_overlay(image: Image.Image, cd: dict | None) -> Image.Image:
    """The countdown drawn over whatever screen is up (rowing, interval or summary)."""
    if not cd:
        return image
    colour = ZONE_COLOURS.get(cd.get("zone"), FG)
    w, h = image.size
    if cd["phase"] == "name":  # a named step's name along the bottom, in its effort's colour
        out = image.copy()
        draw = ImageDraw.Draw(out)
        band = 40
        draw.rectangle((0, h - band, w, h), fill=colour)
        draw.text((w // 2, h - band // 2), cd["text"], font=_fit(draw, cd["text"], 28, w - 12, True), fill=BG,
                  anchor="mm")
        return out
    if cd["phase"] == "soon":
        out = image.copy()
        draw = ImageDraw.Draw(out)
        band = 34
        draw.rectangle((0, h - band, w, h), fill=colour)
        text = f"NEXT {cd['text']} \u00b7 IN {cd['digit']} s"
        draw.text((w // 2, h - band // 2), text, font=_fit(draw, text, 22, w - 12, True), fill=BG, anchor="mm")
        return out
    if cd["phase"] == "go":
        out = Image.blend(image.convert("RGB"), Image.new("RGB", (w, h), colour), 0.93)
        draw = ImageDraw.Draw(out)
        draw.text((w // 2, int(h * 0.38)), "GO", font=font(int(h * 0.42), True), fill=BG, anchor="mm")
        draw.text((w // 2, int(h * 0.80)), cd["text"], font=_fit(draw, cd["text"], int(h * 0.16), w - 16, True),
                  fill=BG, anchor="mm")
        return out
    # 3, 2, 1: the screen dimmed, the digit over it, the next step along the bottom
    out = Image.blend(image.convert("RGB"), Image.new("RGB", (w, h), BG), 0.6)
    band = int(h * 0.17)
    ImageDraw.Draw(out).rectangle((0, h - band, w, h), fill=BG)
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer)
    size = int((h - band) * 0.95)
    ld.text((w // 2, (h - band) // 2 + 4), str(cd["digit"]), font=font(size, True), fill=(*colour, 220),
            anchor="mm", stroke_width=max(3, size // 30), stroke_fill=(0, 0, 0, 235))
    out = Image.alpha_composite(out.convert("RGBA"), layer).convert("RGB")
    draw = ImageDraw.Draw(out)
    text = f"NEXT {cd['text']}"
    draw.text((w // 2, h - band // 2), text, font=_fit(draw, text, int(band * 0.6), w - 12, True), fill=colour,
              anchor="mm")
    return out


def workout_note(status: dict | None) -> tuple[str, tuple] | None:
    """A line for a workout that is ready (waiting for the first stroke) or just done."""
    w = ((status or {}).get("coach") or {}).get("workout")
    if not w:
        return None
    if w.get("state") == "ready":
        length = f" \u00b7 {round(w['total_s'] / 60)} min" if w.get("total_s") else ""
        return f"READY: {w['name']} \u00b7 {w['steps']} steps{length}", GREEN
    if w.get("state") == "done":
        return f"WORKOUT DONE: {w['name']}", GREEN
    return None


# ---------------------------------------------------------------- screens

def status_screen(status: dict | None, now: float, uptime: float, address: str = "") -> Image.Image:
    image, draw = _canvas()
    state = bridge_state(status, now, uptime)
    _hints(draw, "status", drill=bool((status or {}).get("drill")))
    if address:
        # One line (host and IP) or two (the web page's address by name and by IP), bottom right,
        # clear of the B tab: the first line brightest, so it reads at a glance.
        lines = address.split("\n")
        widest = max(lines, key=len)
        f = _fit(draw, widest, 15 if len(lines) > 1 else 13, WIDTH - 104)
        for i, line in enumerate(reversed(lines)):
            first = i == len(lines) - 1
            draw.text((WIDTH - 4, HEIGHT - 4 - i * (f.size + 3)), line, font=f,
                      fill=FG if first and len(lines) > 1 else DIM, anchor="rd")

    if state != "ok":
        if state == "starting":
            _centered(draw, [("Starting up…", 28, True, FG), ("The bridge is not ready yet", 17, False, DIM)])
        else:
            _centered(draw, [("Bridge not running", 26, True, RED),
                             ("It restarts by itself; if this stays,", 15, False, DIM),
                             ("run tools/health_check.sh", 15, False, DIM)])
        return image

    stage = status.get("stage")
    connected = stage in ("connected", "reconnecting", "resting")  # virtual devices are up
    if stage == "connected":
        pulley = (status.get("pulley") or "Pulley"), "Connected", GREEN
    elif stage == "resting":  # let go of after no rowing, so it can switch itself off
        pulley = (status.get("pulley") or "Pulley"), "Resting - pull the handle", DIM
    elif stage == "reconnecting":
        pulley = (status.get("pulley") or "Pulley"), "Lost - pull the handle", AMBER
    elif stage == "searching":
        pulley = "Pulley", "Waiting - pull the handle", AMBER
    else:
        pulley = "Pulley", "Preparing Bluetooth…", DIM

    def app_row(name: str, attached: bool) -> tuple[str, str, tuple]:
        if not connected:
            return name, "After the pulley connects", FAINT
        return name, ("Connected" if attached else "Not connected"), (GREEN if attached else DIM)

    rows = [
        pulley,
        app_row("SmartRow app", bool(status.get("smartrow_app"))),
        app_row(f"{status.get('fitness_name') or 'PiRower'} (fitness app)", bool(status.get("fitness_app"))),
    ]
    hr = status.get("heart_rate")  # only when the bridge reads a strap (SRB_HEART_RATE)
    if hr is not None:
        bpm = (status.get("metrics") or {}).get("heart_rate_bpm")
        label = hr.get("name") or "Heart rate strap"  # its own name once found, like the pulley's
        if not connected:
            rows.append((label, "After the pulley connects", FAINT))
        elif hr.get("connected"):
            rows.append((label, f"Connected \u00b7 \u2665 {bpm} bpm" if bpm else "Connected \u00b7 \u2665", GREEN))
        else:
            rows.append((label, "Looking - put it on", AMBER))
    two_line_address = "\n" in address
    if len(rows) > 3:  # four rows: a little smaller, so they fit above the web page's address
        y, step, big, small, gap, dot = (22, 43, 18, 15, 21, 16) if two_line_address else (24, 48, 19, 16, 23, 16)
    else:
        y, step, big, small, gap, dot = (26, 55, 21, 18, 28, 18) if two_line_address else (30, 60, 21, 18, 28, 18)
    for label, text, colour in rows:
        top = y + (big - dot) // 2 + 2
        draw.ellipse((14, top, 14 + dot, top + dot), fill=colour if colour != FAINT else None,
                     outline=colour, width=2)
        draw.text((44, y), label, font=_fit(draw, label, big, WIDTH - 54, bold=True), fill=FG)
        draw.text((44, y + gap), text, font=_fit(draw, text, small, WIDTH - 54), fill=colour)
        y += step
    return image


def rowing_screen(status: dict | None, now: float, uptime: float) -> Image.Image:
    image, draw = _canvas()
    coach = (status or {}).get("coach") or {}
    _hints(draw, "rowing", "Last" if coach.get("last") else None, bool((status or {}).get("drill")))
    if bridge_state(status, now, uptime) != "ok":
        _centered(draw, [("No data", 28, True, DIM), ("B shows the status", 16, False, DIM)])
        return image

    m = status.get("metrics") or {}
    rowing = bool(status.get("rowing"))
    live = (lambda v: v) if rowing else (lambda v: "\u2013")
    footer = f"{format_time(m.get('elapsed_s', 0))}  \u00b7  {m.get('distance_m', 0)} m"
    if m.get("heart_rate_bpm"):
        footer += f"  \u00b7  \u2665 {m['heart_rate_bpm']}"
    if not rowing:
        footer += "  \u00b7  paused"

    if coach.get("stroke_curve"):
        # Easy rowing with the coach: three numbers, each stroke's force curve over your early Easy
        # strokes, and the cue (none while the coach is still learning them). In a Recovery stretch, the
        # same view with nothing judged: RECOVERY in place of the cue (as the floating window).
        recovering = coach.get("intensity") == "Recovery"
        wk = _workout(status)
        watts = wk["power_w"] if wk and wk.get("power_w") is not None else m.get("power_w", 0)
        spm = rate_text(status)
        rate_label = f"STR/MIN \u00b7 {workout_rate(wk)}" if wk and workout_rate(wk) else "STR/MIN"
        if wk and workout_rate(wk) and rowing and wk.get("spm_on") not in (None, "on"):
            rate_label += "!"  # outside the rate target: the label in amber
        third = (workout_left(wk), "LEFT IN STEP") if wk else (live(format_pace(int(m.get("pace_s_per_500m", 0)))), "PACE /500m")
        _metrics_top(draw, [(live(str(watts)), "WATTS", FG if rowing else FAINT),
                            (live(spm), rate_label, FG if rowing else FAINT),
                            (third[0], third[1], FG if third[0] != "\u2013" else FAINT)],
                     status, watts if rowing else None)
        hr_shown = _hr_bottom(draw, status)
        steady = coach.get("steady_curve") or []
        cue = None if recovering else coach.get("cue")
        drift = None if recovering else coach.get("drift")  # a slow change over the Easy rowing: a note in place of LOOKS GOOD
        if cue == "good" and drift:
            cue = None
        text, colour = CUES.get(cue, ("", BLUE)) if cue else ("", BLUE)
        curve_colour = CUES["good"][1] if cue == "order" else colour  # the drive order isn't the curve's
        rhythm = coach.get("rhythm") if rowing and not recovering else None
        bottom = 164 if hr_shown else 190  # the curve (and rhythm bar) down to the slim cue banner
        _plot_curves(draw, (4, 92, WIDTH - 4, bottom - 17 if rhythm else bottom), coach["stroke_curve"], steady, curve_colour, "both",
                     grid=force_scale(status))
        if rhythm:
            _rhythm_bar(draw, (4, bottom - 13, WIDTH - 4, bottom), rhythm)
        head = "RECOVERY" if recovering else "EASY"
        if wk:
            head = f"{wk['step']}/{wk['steps']} \u00b7 {workout_target(wk)} W \u00b7 {workout_next(wk)}"
        if m.get("heart_rate_bpm") and not hr_shown:
            head += f"  \u00b7  \u2665 {m['heart_rate_bpm']}"
        _curve_head(draw, m, head, True)
        easy_band = (power_now(status, coach.get("steady_power_w")) or {}).get("colour", GREEN)
        if recovering:
            _banner(draw, bottom, "RECOVERY", BLUE, "nothing judged")
        elif cue:
            steady_w = coach.get("steady_power_w")
            _banner(draw, bottom, "EASY", easy_band, "legs, then back, arms" if cue == "order"
                    else f"your Easy {steady_w} W" if steady_w else "", text, colour)
        elif drift and coach.get("cue"):  # judged (not learning), and nothing more pressing
            note = drift.removeprefix("Easy: ").removesuffix(" than at the start")  # the title says Easy
            _banner(draw, bottom, "EASY", easy_band, note, sub_colour=AMBER, shrink=True)
        else:
            waiting = coach.get("waiting") or ("warming up" if coach.get("warming_up") else "learning your Easy stroke")
            _banner(draw, bottom, "EASY", easy_band, waiting)
        return image

    tiles = [
        ("WATTS", live(str(m.get("power_w", 0))), None),
        ("STROKES / MIN", live(rate_text(status)), None),
        ("PACE / 500 M", live(format_pace(int(m.get("pace_s_per_500m", 0)))), None),
        ("METRES", str(m.get("distance_m", 0)), None),
    ]
    wk = _workout(status)
    if wk:  # following a planned workout (in a Recovery step, or before the coach has your Easy stroke)
        tiles = [
            ("WATTS", live(str(wk["power_w"] if wk.get("power_w") is not None else m.get("power_w", 0))),
             (power_now(status, wk["power_w"] if wk.get("power_w") is not None else m.get("power_w", 0)) or {}).get("colour")
             if rowing else None),
            ("LEFT IN STEP", workout_left(wk), None),
            ((f"STEP {wk['step']}/{wk['steps']}", wk["step_name"].strip().upper(), None)
             if (wk.get("step_name") or "").strip() and wk.get("target_w") is None else
             (f"TARGET  \u00b7  STEP {wk['step']}/{wk['steps']}", workout_target(wk), None)),
            ("NEXT", (workout_next(wk)[5:] if wk.get("next") else "last step"), None),
        ]
    top, tile_w, tile_h, gap = 26, 154, 82, 4
    for i, (label, value, tint) in enumerate(tiles):
        x0 = 4 + (i % 2) * (tile_w + gap)
        y0 = top + (i // 2) * (tile_h + gap)
        draw.rounded_rectangle((x0, y0, x0 + tile_w, y0 + tile_h), radius=8, fill=TILE)
        draw.text((x0 + 10, y0 + 7), label, font=_fit(draw, label, 13, tile_w - 20), fill=DIM)
        colour = tint or (FG if value != "\u2013" else FAINT)
        if label == "STROKES / MIN" and _is_rate(value):  # the tenth smaller and raised, as SmartRow
            _draw_rate(draw, x0 + tile_w // 2, y0 + 53, value,
                       _fit(draw, value.split(".")[0] + "00", 46, tile_w - 16, bold=True), colour, True)
            continue
        draw.text((x0 + tile_w // 2, y0 + 53), value, font=_fit(draw, value, 46, tile_w - 16, bold=True),
                  fill=colour, anchor="mm")

    footer = f"{format_time(m.get('elapsed_s', 0))}   \u00b7   {m.get('stroke_count', 0)} strokes"
    shown = _hr_top(draw, status)
    if m.get("heart_rate_bpm") and not shown:
        footer = f"{format_time(m.get('elapsed_s', 0))}  \u00b7  {m.get('stroke_count', 0)} strokes  \u00b7  \u2665 {m['heart_rate_bpm']}"
    if not rowing:
        footer += "   \u00b7   paused"
    note = workout_note(status)
    recovery = coach.get("intensity") == "Recovery"  # no coaching while you recover: the numbers
    if recovery:
        footer = f"RECOVERY  \u00b7  {format_time(m.get('elapsed_s', 0))}" + (
            f"  \u00b7  \u2665 {m['heart_rate_bpm']}" if m.get("heart_rate_bpm") and not shown else "")
    if note:  # a workout ready to start, or just done
        footer, recovery = note[0], True
    draw.text((WIDTH // 2, top + 2 * tile_h + gap + 14), footer, font=_fit(draw, footer, 16, WIDTH - 16, recovery),
              fill=(note[1] if note else BLUE) if recovery else FG if rowing else DIM, anchor="mm")
    return image


# ---------------------------------------------------------------- interval coach

CUES = {
    # Two words: what to do, and the part of the stroke; never a muscle (see coach.py).
    "finish": ("STRONGER FINISH", AMBER),
    "legs": ("EARLIER PUSH", AMBER),
    "length": ("LONGER STROKES", AMBER),
    "transition": ("BETTER TRANSITION", AMBER),
    "order": ("LEGS FIRST", AMBER),  # drive order (smartrow_bridge/order.py): legs, then back, then arms
    "good": ("LOOKS GOOD", GREEN),
}
RATING_COLOURS = {"good": GREEN, "ok": AMBER, "short": RED}
GOOD_FINISH_PCT, OK_FINISH_PCT = -5, -12  # same bands as smartrow_bridge.coach (GOOD_FINISH, OK_FINISH)
METER_MIN_PCT, METER_MAX_PCT = -30, 15


# The stroke's parts on the rhythm bar (seat sensor, phases.py): the drive in blues, the recovery in greys.
PHASE_COLOURS = {"slack": (40, 82, 130), "legs": BLUE, "body": (160, 210, 250), "parked": (120, 120, 120),
                 "slide": (52, 52, 52), "early": AMBER}


def phase_segments(rhythm: dict) -> list[tuple[str, float]] | None:
    """The bar's segments, as (part, share of the stroke), from catch to catch: the legs (their start in
    a darker blue until the handle takes load, or amber if it was loaded before the seat moved), body
    and arms, parked after the finish, the slide. The parts' medians are scaled to the drive and the
    recovery so the segments add up. None without the seat sensor's parts."""
    ph = rhythm.get("phases") or {}
    drive, recovery = rhythm["drive_s"], rhythm["recovery_s"]
    legs, body, parked, slide, load = (ph.get(k) for k in ("legs", "body", "parked", "slide", "load"))
    if not (legs and body is not None and parked is not None and slide):
        return None
    total = drive + recovery
    body = max(0.0, body)
    k_d = drive / (legs + body) if legs + body > 0 else 1.0
    k_r = recovery / (max(0.0, parked) + slide) if parked + slide > 0 else 1.0
    legs_s, body_s, parked_s, slide_s = legs * k_d, body * k_d, max(0.0, parked) * k_r, slide * k_r
    out = []
    if load is not None and load <= 0.0:  # as rhythm.EARLY_LOAD_S
        early = min(0.15 * legs_s, -load)
        out += [("early", early / total), ("legs", (legs_s - early) / total)]
    elif load and load > 0:
        slack = min(load * k_d, legs_s)
        out += [("slack", slack / total), ("legs", (legs_s - slack) / total)]
    else:
        out.append(("legs", legs_s / total))
    return out + [("body", body_s / total), ("parked", parked_s / total), ("slide", slide_s / total)]


def _rhythm_bar(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], rhythm: dict) -> None:
    """One stroke to scale: the drive (blue) then the recovery (grey), with a tick where the drive
    would end at the aim (1:2). A recovery that grows moves the blue/grey edge toward the tick.
    With the seat sensor the bar shows the stroke's parts (phase_segments)."""
    x0, y0, x1, y1 = box
    drive, recovery = rhythm["drive_s"], rhythm["recovery_s"]
    w = x1 - x0
    edge = x0 + w * drive / (drive + recovery)
    draw.rounded_rectangle(box, radius=4, fill=TILE)
    segments = phase_segments(rhythm)
    if segments:
        x = float(x0)
        for part, share in segments:
            nx = x + w * share
            if nx - x >= 0.5:  # a 1-pixel gap between parts
                draw.rectangle((round(x), y0, max(round(x), round(nx) - 2), y1), fill=PHASE_COLOURS[part])
            x = nx
    else:
        draw.rounded_rectangle((x0, y0, edge, y1), radius=4, fill=BLUE)
    aim = x0 + w / (1 + rhythm.get("aim", 2.0))
    draw.line((aim, y0 - 2, aim, y1 + 2), fill=FG, width=2)
    text = (f"{drive:.1f} s \u00b7 1:{rhythm['ratio']:.1f}" if segments
            else f"drive {drive:.1f} s  \u00b7  1:{rhythm['ratio']:.1f}")
    draw.text((x1 - 6, (y0 + y1) // 2), text, font=font(11), fill=FG if segments else DIM, anchor="rm")


def finish_colour(pct: int | None) -> tuple:
    if pct is None:
        return DIM
    return GREEN if pct >= GOOD_FINISH_PCT else AMBER if pct >= OK_FINISH_PCT else RED


def _shade(colour: tuple, amount: float = 0.35) -> tuple:
    return tuple(int(c * amount) for c in colour)


def force_scale(status: dict) -> dict:
    """The live curves' force scale (the coach's: fixed for the row, from the last session's Easy stroke,
    stepping up by thirds only for a stroke above it)."""
    return (status.get("coach") or {}).get("force_scale") or {"top": 1000, "ceiling": 1000}


def _plot_curves(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], curve: list, steady: list,
                 colour: tuple, gap_half: str = "back", stall: dict | None = None, grid: dict | None = None) -> None:
    """The effort's force curve, filled, over the steady curve as a thin grey line.

    The steady curve is scaled to the same total force, so the picture compares shape
    (where in the drive the force comes), not size: a weak finish shows as the
    coloured curve dropping below the grey line in the back half.
    """
    if curve and steady and sum(steady):
        scale = sum(curve) / sum(steady)
        steady = [v * scale for v in steady]
    x0, y0, x1, y1 = box
    draw.rounded_rectangle(box, radius=8, fill=TILE)
    x0, y0, x1, y1 = x0 + 8, y0 + 8, x1 - 8, y1 - 4
    top = max([*curve, *steady, 1])
    if grid:  # a force scale {top, ceiling}: faint lines at each third of the ceiling, no numbers
        top = max(top, grid["top"])
        third = grid["ceiling"] / 3
        v = third
        while v < top - 1:
            y = round(y1 - (y1 - y0) * v / top)
            draw.line((x0, y, x1, y), fill=(52, 52, 52))
            v += third

    def points(values: list) -> list[tuple[float, float]]:
        values = [0, *values]  # the curve starts at the catch with no force
        step = (x1 - x0) / (len(values) - 1)
        return [(x0 + i * step, y1 - (y1 - y0) * v / top) for i, v in enumerate(values)]

    # Half-way along the steady drive (the samples are spaced by distance; the drive ends at
    # the last sample above 5 % of the peak, as in coach.drive_end), +1 for the leading zero.
    ref = steady or curve or [0]
    top_ref = max(ref) or 1
    end = max((i for i, v in enumerate(ref) if v > 0.05 * top_ref), default=len(ref) - 1)
    half = end / 2 + 1
    mid = x0 + (x1 - x0) * half / (len(curve or steady or [0]) + 1)
    if curve:
        pts = points(curve)
        draw.polygon([(x0, y1), *pts, (x1, y1)], fill=_shade(colour))
    if curve and steady:
        # Fill the force missing against the steady shape in the half that matters:
        # the back half normally, the front half after a late push.
        sp = points(steady)
        cut = math.ceil(half)
        span = (range(cut, len(pts) - 1) if gap_half == "back" else range(0, cut)
                if gap_half == "front" else range(0, len(pts) - 1))
        for i in span:
            a, b, c, d = pts[i], pts[i + 1], sp[i + 1], sp[i]
            if c[1] < b[1] or d[1] < a[1]:  # steady above the effort here (smaller y = higher)
                draw.polygon([a, b, (b[0], min(b[1], c[1])), (a[0], min(a[1], d[1]))], fill=GAP)
    if curve:
        draw.line(pts, fill=colour, width=3, joint="curve")
    if steady:
        draw.line(points(steady), fill=DIM, width=2, joint="curve")
        draw.text((x1, y0), "Easy shape", font=font(12), fill=DIM, anchor="rt")
    if curve:
        for y in range(y0 + 16, y1, 8):  # dashed line half-way along the steady drive
            draw.line((mid, y, mid, y + 3), fill=FAINT, width=1)
    if curve and stall and 0 <= stall.get("sample", -1) < len(curve) - 1:
        # BETTER TRANSITION: the stretch after the peak where the fall stalls, drawn over in white
        # (this stroke's; grey where the recent strokes stalled when this one didn't), labelled.
        k = stall["sample"] + 1  # +1: the leading zero
        until = min(max(stall.get("until", stall["sample"] + 1), stall["sample"] + 1), len(curve) - 1) + 1
        mark = FG if stall.get("now") else DIM
        draw.line(pts[k:until + 1], fill=mark, width=6, joint="curve")
        cx = (pts[k][0] + pts[until][0]) / 2
        cy = min(pts[k][1], pts[until][1])
        draw.text((cx, cy - 8), "stall", font=font(12, True), fill=mark, anchor="mb")


BAR_RANGE = 2.0  # the summary's shape block moves up to +-2 cue thresholds
STEADY_SHARE = 0.5  # the steady block's width, as a share of the meter
SHIFT_PER_UNIT = 0.25  # the force block moves this share of the steady width per cue threshold


def _block(draw: ImageDraw.ImageDraw, x0: float, y0: int, x1: float, y1: int, fill, outline=None) -> None:
    draw.rounded_rectangle((round(x0), y0, round(x1), y1), radius=3, fill=fill, outline=outline)


def _mini_shape(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], balance: float, colour: tuple) -> None:
    """A small version of the force and steady blocks, for the summary's SHAPE tile."""
    x0, y0, x1, y1 = box
    mid, w = (x0 + x1) / 2, (x1 - x0) * STEADY_SHARE
    shift = max(-BAR_RANGE, min(BAR_RANGE, balance)) * SHIFT_PER_UNIT * w
    ym = (y0 + y1) // 2
    _block(draw, mid - w / 2, ym + 1, mid + w / 2, y1, fill=FAINT)  # steady, below
    _block(draw, mid - w / 2 + shift, y0, mid + w / 2 + shift, ym - 1, fill=colour)  # this interval, above


def _mini_meter(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], pct: int,
                colour: tuple | None = None) -> None:
    """A thin version of the finish meter's bar, for the summary's FINISH tile."""
    x0, y0, x1, y1 = box

    def at(p: float) -> float:
        p = max(METER_MIN_PCT, min(METER_MAX_PCT, p))
        return x0 + (x1 - x0) * (p - METER_MIN_PCT) / (METER_MAX_PCT - METER_MIN_PCT)

    draw.rectangle(box, fill=FAINT)
    draw.rectangle((x0, y0, at(pct), y1), fill=colour or finish_colour(pct))
    draw.line((at(0), y0 - 2, at(0), y1 + 2), fill=FG, width=2)


def _curve_head(draw: ImageDraw.ImageDraw, m: dict, rest: str, bold: bool = False) -> None:
    """The curve's heading, the same on every view (and as the floating window and web page): the session
    time and metres rowed first, in white, then what the curve is; kept clear of "Easy shape" at the right."""
    x, room = 12, WIDTH - 120
    parts = ([format_time(m["elapsed_s"])] if m.get("elapsed_s") else []) + \
            ([f"{round(m['distance_m']):,} m"] if m.get("distance_m") else [])
    if parts:
        t = "  ".join(parts)
        f = font(12, True)
        draw.text((x, 96), t, font=f, fill=FG)
        w = draw.textlength(t + "  ", font=f)
        x, room = x + w, room - w
    if rest:
        f = _fit(draw, rest, 12, room, bold)
        while len(rest) > 1 and draw.textlength(rest, font=f) > room:  # still too long: shortened, never overlapping
            rest = rest[:-2].rstrip(" \u00b7") + "\u2026"
        draw.text((x, 96), rest, font=f, fill=DIM)


def _banner(draw: ImageDraw.ImageDraw, bottom: int, title: str, colour: tuple, sub: str | list[str] = "",
            badge: str | None = None, badge_colour: tuple | None = None, sub_colour: tuple = DIM,
            shrink: bool = False) -> None:
    """The banner under the curve (in the cue's place): a title in its colour with a stripe at its left,
    a short line beside it, and the coach's verdict as a badge at the right. After Oarlink's live page
    (David Versteeg). sub: one line, or a list from longest to shortest, the first that fits beside the
    badge shown (none: left out); shrink: one line made smaller to fit (a note that must show)."""
    box = (4, bottom + 2, WIDTH - 4, bottom + 25)
    draw.rounded_rectangle(box, radius=6, fill=TILE)
    draw.rounded_rectangle((4, box[1], 8, box[3]), radius=2, fill=colour)
    mid = (box[1] + box[3]) // 2
    bw = 0
    if badge:
        bf = font(12, True)
        bw = int(draw.textlength(badge, font=bf)) + 14
        draw.rounded_rectangle((box[2] - 3 - bw, box[1] + 3, box[2] - 3, box[3] - 3), radius=5, fill=badge_colour or FAINT)
        draw.text((box[2] - 3 - bw / 2, mid), badge, font=bf, fill=BG if badge_colour else DIM, anchor="mm")
    room = box[2] - 10 - bw - 13
    tf = _fit(draw, title, 13, room, True)
    draw.text((13, mid), title, font=tf, fill=colour, anchor="lm")
    x = 13 + draw.textlength(title, font=tf) + 7
    room = box[2] - 10 - bw - x
    if sub and shrink and isinstance(sub, str):
        draw.text((x, mid), sub, font=_fit(draw, sub, 11, room), fill=sub_colour, anchor="lm")
    elif sub:
        sf = font(11)
        for line in ([sub] if isinstance(sub, str) else sub):
            if draw.textlength(line, font=sf) <= room:  # beside a long cue: a shorter one, or none
                draw.text((x, mid), line, font=sf, fill=sub_colour, anchor="lm")
                break


def interval_screen(status: dict, now: float, uptime: float) -> Image.Image:
    """During an effort: watts, rate and its time, each stroke's curve, the rhythm bar, and the banner:
    the effort, its band and average, and the cue."""
    image, draw = _canvas()
    _hints(draw, "rowing", drill=bool((status or {}).get("drill")))
    live = status["coach"]["live"]
    m = status.get("metrics") or {}
    wk = _workout(status)
    watts = wk["power_w"] if wk and wk.get("power_w") is not None else live["power_w"]
    spm = rate_text(status)
    rate_label = f"STR/MIN \u00b7 {workout_rate(wk)}" if wk and workout_rate(wk) else "STR/MIN"
    if wk and workout_rate(wk) and wk.get("spm_on") not in (None, "on"):
        rate_label += "!"
    clock = workout_left(wk) if wk else format_time(live["elapsed_s"])
    _metrics_top(draw, [(str(watts), "WATTS", FG), (spm, rate_label, FG),
                        (clock, "LEFT IN STEP" if wk else "TIME", FG)], status, watts)
    hr_shown = _hr_bottom(draw, status)
    bottom = 164 if hr_shown else 190
    # The force curve, as in the SmartRow app: each stroke over your steady shape (grey), the force
    # missing against steady filled in light grey. A shorter stroke ends before the steady curve does.
    stroke = live.get("stroke_curve") or live.get("curve") or []
    curve_colour = (CUES.get(live.get("cue"), ("", FG))[1] if live.get("cue") not in (None, "order")
                    else CUES["good"][1] if live.get("cue") == "order" else FG)
    rhythm = (status.get("coach") or {}).get("rhythm") if status.get("rowing") else None
    _plot_curves(draw, (4, 92, WIDTH - 4, bottom - 17 if rhythm else bottom), stroke, live.get("steady_curve") or [],
                 curve_colour, "both", live.get("stall"), grid=force_scale(status))
    if rhythm:
        _rhythm_bar(draw, (4, bottom - 13, WIDTH - 4, bottom), rhythm)
    note = []  # with a workout its step instead of the length note: the heading has room for one
    if not wk and live.get("balance") is not None and live.get("length_delta_cm") is not None:
        note.append(f"length {live['length_delta_cm']:+d} cm".replace("-", "\u2212"))
    if wk:
        note.append(f"{wk['step']}/{wk['steps']} \u00b7 " + (f"{workout_target(wk)} W" if wk.get("target_w") is not None else "free"))
    _curve_head(draw, m, "  \u00b7  ".join(note))

    text, colour = CUES.get(live.get("cue"), ("\u2026", None))
    avg = live.get("avg_power_w", live["power_w"])
    band = (power_now(status, avg) or {}).get("colour", FG)
    title = f"{live['index']} \u00b7 {(live.get('intensity') or 'effort').upper()}"
    pace = f" \u00b7 {format_pace(round(live['avg_pace_s']))}" if live.get("avg_pace_s") else ""
    _banner(draw, bottom, title, band, [f"avg {avg} W{pace}", f"avg {avg} W", f"{avg} W"], text, colour)
    return image


def summary_screen(status: dict, now: float, uptime: float) -> Image.Image:
    """After an effort: its average curve against steady, and three numbers."""
    image, draw = _canvas()
    _hints(draw, "rowing", "Close", bool((status or {}).get("drill")))
    last = status["coach"]["last"]
    legs_late = bool(last.get("legs_late"))
    if last.get("balance") is not None:  # the same rule as the bars: green inside the cue markers
        off = abs(last["balance"]) >= 1 or last.get("length_balance", 0) <= -1
        colour = AMBER if off else GREEN
    else:
        colour = AMBER if legs_late else RATING_COLOURS.get(last.get("rating"), FG)
    title = f"{last['intensity'].upper()}  ·  INTERVAL {last['index']}" if last.get("intensity") else f"INTERVAL {last['index']}"
    draw.text((8, 28), title, font=font(15, True), fill=DIM, anchor="lt")
    headline = f"{format_time(last['duration_s'])}  ·  {last['power_w']} W"
    draw.text((WIDTH // 2, 62), headline, font=_fit(draw, headline, 34, WIDTH - 16, True), fill=FG, anchor="mm")
    _plot_curves(draw, (4, 84, WIDTH - 4, 160), last.get("curve") or [], last.get("steady_curve") or [], colour,
                 "both")

    delta = last.get("length_delta_cm", 0)
    # A late push: where the force peaked says more than the finish figure (which a late
    # push inflates).
    bal = last.get("balance")
    if bal is None:  # saved before the shape bar existed
        first = ("FINISH", f"{last['finish_pct']:+d}%", colour)
    else:
        word = "LATE" if bal >= 1 else "FADED" if bal <= -1 else "GOOD"
        first = ("SHAPE", word, GREEN if abs(bal) < 1 else AMBER)
    tiles = [
        first,
        ("LENGTH", f"{round(last['length_cm'])} cm", FG),
        ("PEAK", f"{last['peak_n']} N", FG),
    ]
    tile_w, gap, y0, y1 = 100, 6, 165, 215
    for i, (label, value, value_colour) in enumerate(tiles):
        x0 = 5 + i * (tile_w + gap)
        draw.rounded_rectangle((x0, y0, x0 + tile_w, y1), radius=8, fill=TILE)
        draw.text((x0 + 8, y0 + 5), label, font=font(12), fill=DIM)
        size, at_y = (20, y0 + 26) if label == "SHAPE" else (24, y0 + 30)
        draw.text((x0 + tile_w // 2, at_y), value, font=_fit(draw, value, size, tile_w - 10, True),
                  fill=value_colour, anchor="mm")
        if label == "SHAPE":
            _mini_shape(draw, (x0 + 10, y1 - 12, x0 + tile_w - 10, y1 - 4), bal, value_colour)
        elif label == "FINISH":
            _mini_meter(draw, (x0 + 8, y1 - 8, x0 + tile_w - 8, y1 - 4), last["finish_pct"],
                        AMBER if legs_late else None)
    if legs_late:
        draw.text((WIDTH - 6, HEIGHT - 4),
                  f"LATE PUSH \u00b7 peak {last.get('peak_at_pct', 0)}%, Easy {last.get('steady_peak_at_pct', 0)}%",
                  font=font(12, True), fill=AMBER, anchor="rd")
    elif bal is not None and bal <= -1:
        draw.text((WIDTH - 6, HEIGHT - 4), f"FINISH {last['finish_pct']:+d}% vs Easy".replace("-", "\u2212"),
                  font=font(12, True), fill=AMBER, anchor="rd")
    else:
        draw.text((WIDTH - 6, HEIGHT - 4), f"{delta:+.0f} cm vs Easy", font=font(12), fill=DIM, anchor="rd")
    return image


def hold_screen(progress: float, title: str = "Keep holding to switch off", colour: tuple | None = None) -> Image.Image:
    image, draw = _canvas()
    _centered(draw, [(title, 22, True, FG), ("Let go to cancel", 16, False, DIM)], centre_y=96)
    x0, y0, x1, y1 = 30, 150, WIDTH - 30, 174
    draw.rounded_rectangle((x0, y0, x1, y1), radius=12, outline=DIM, width=2)
    filled = x0 + int((x1 - x0) * max(0.0, min(1.0, progress)))
    if filled > x0 + 6:
        draw.rounded_rectangle((x0, y0, filled, y1), radius=12, fill=colour or AMBER)
    return image


UPLOAD_WORDS = {  # how each destination stands with the newest session (uploads.Uploader.snapshot)
    "sent": ("sent", GREEN), "failed": ("failed - see --status", RED), "retrying": ("will try again later", AMBER),
    "waiting": ("waiting", DIM), "later": ("waiting", DIM), "rowing": ("waiting", DIM),
}


def _upload_rows(draw: ImageDraw.ImageDraw, status: dict | None, top: int) -> int:
    """One line per destination: sent, sending..., waiting, will try again later, failed."""
    ups = (status or {}).get("uploads") or {}
    states = ((ups.get("latest") or {}).get("dests")) or {}
    y = top
    for label in ups.get("configured") or []:
        state = states.get(label)
        if state is None:
            continue  # not for this session (rowed before it was set up, or from a CSV)
        if ups.get("sending") == label and state != "sent":
            word, colour = "sending\u2026", FG
        else:
            word, colour = UPLOAD_WORDS.get(state, (state, DIM))
        draw.ellipse((16, y + 5, 28, y + 17), fill=colour if colour != DIM else None, outline=colour, width=2)
        name = label.replace(" activity", "").replace(" note", " note")  # "intervals.icu", "Strava"
        draw.text((38, y + 11), name, font=_fit(draw, name, 17, 150, True), fill=FG, anchor="lm")
        draw.text((WIDTH - 12, y + 11), word, font=_fit(draw, word, 15, 128), fill=colour, anchor="rm")
        y += 30
    return y


def finish_screen(status: dict | None, session: str | None, acked: bool) -> Image.Image:
    """After Y (Done): the session saved as finished, and its uploads as they go."""
    image, draw = _canvas()
    _button(draw, "X", "close", "Close")
    if not acked:
        _centered(draw, [("Finishing\u2026", 26, True, FG)], centre_y=110)
        return image
    if session is None:
        _centered(draw, [("No session to finish", 22, True, FG),
                         ("Row at least 30 strokes first", 15, False, DIM)], centre_y=110)
        return image
    draw.text((WIDTH // 2, 48), "Session finished", font=font(24, True), fill=GREEN, anchor="mm")
    y = _upload_rows(draw, status, 80)
    if y == 80:
        _centered(draw, [("Saved on the Pi", 18, True, FG), ("Summary on the web page", 15, False, DIM)],
                  centre_y=130)
    return image


UPLOAD_NAMES = {"intervals_activity": "intervals.icu", "intervals_note": "intervals.icu", "strava": "Strava"}


def discard_screen(status: dict | None, acked: bool) -> Image.Image:
    """After X was held: the session deleted (or there was none), and what that does not undo."""
    image, draw = _canvas()
    if not acked:
        _centered(draw, [("Discarding\u2026", 26, True, FG)], centre_y=110)
        return image
    result = (status or {}).get("finish") or {}
    lines = [("Session discarded", 24, True, AMBER),
             ("Not kept, not uploaded" if result.get("session") else "Nothing was saved yet", 16, False, FG)]
    sent = sorted({UPLOAD_NAMES.get(d, d) for d in result.get("uploaded") or []})
    if sent:
        lines.append((f"Already on {' and '.join(sent)}: delete it there", 15, False, AMBER))
    lines.append(("Start a new workout in the SmartRow app", 14, False, DIM))
    lines.append(("to reset the pulley's metres", 14, False, DIM))
    _centered(draw, lines, centre_y=120)
    return image


def drill_screen(on: bool) -> Image.Image:
    """After B was held: this session is drills (or not any more)."""
    image, draw = _canvas()
    if on:
        lines = [("Drills: on", 26, True, AMBER), ("Kept and uploaded,", 16, False, FG),
                 ("no force-curve analysis", 16, False, FG), ("Hold B again to undo", 14, False, DIM)]
    else:
        lines = [("Drills: off", 26, True, FG), ("The coach analyses this session", 16, False, FG),
                 ("Hold B again for drills", 14, False, DIM)]
    _centered(draw, lines, centre_y=120)
    return image


def upload_off_screen(status: dict | None, closing: bool) -> Image.Image:
    """A held with uploads still to go: upload first, then switch off by itself."""
    image, draw = _canvas()
    if closing:
        _centered(draw, [("Switching off", 24, True, FG)], centre_y=48)
    else:
        _button(draw, "A", "power", "Off now")
        _button(draw, "B", "close", "Cancel")
        draw.text((WIDTH // 2, 48), "Uploading, then off", font=font(22, True), fill=FG, anchor="mm")
    y = _upload_rows(draw, status, 80)
    ups = (status or {}).get("uploads") or {}
    if closing and ups.get("retrying"):
        draw.text((WIDTH // 2, y + 14), "The rest goes next time the Pi is on", font=_fit(draw, "x" * 36, 14, WIDTH - 24),
                  fill=DIM, anchor="mm")
    return image


def blank() -> Image.Image:
    return _canvas()[0]


def switching_off_screen() -> Image.Image:
    image, draw = _canvas()
    _centered(draw, [("Switching off…", 28, True, AMBER), ("Unplug when the screen", 18, False, FG),
                     ("goes dark", 18, False, FG)])
    return image


def final_screen(kind: str) -> Image.Image:
    """Drawn by the shutdown hook, the last thing that runs before the Pi stops."""
    image, draw = _canvas()
    if kind == "reboot":
        _centered(draw, [("Restarting…", 28, True, FG)])
    else:
        _centered(draw, [("Safe to unplug", 30, True, GREEN)])
    return image
