"""English holidays: a banner, title colours and a little decoration on the day (Easter eggs).

Dates use the container's timezone (TZ). Set HOLIDAY=<key> in the environment to preview one,
e.g. HOLIDAY=christmas.
"""
from __future__ import annotations

import os
from datetime import date, timedelta


def easter_sunday(year: int) -> date:
    """Anonymous Gregorian algorithm."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = (h + l - 7 * m + 114) % 31 + 1
    return date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


# key -> (banner text, decoration character or "", number of decorations)
HOLIDAYS: dict[str, tuple[str, str, int]] = {
    "newyear":     ("Happy New Year! Here's to another year of not missing a single live.", "✨", 18),
    "pancake":     ("It's Pancake Day! Lemon and sugar, obviously.", "", 0),
    "mothering":   ("Happy Mothering Sunday - have you rung your mum?", "", 0),
    "easter":      ("Happy Easter! Hope you find all the eggs.", "", 0),
    "stgeorge":    ("Happy St George's Day!", "", 0),
    "halloween":   ("Happy Halloween! Spooky season is here.", "🦇", 8),
    "bonfire":     ("Remember, remember the fifth of November.", "✨", 18),
    "remembrance": ("Lest we forget.", "", 0),
    "christmaseve": ("It's Christmas Eve - he's on his way!", "❄", 24),
    "christmas":   ("Merry Christmas!", "❄", 24),
    "boxingday":   ("Happy Boxing Day - leftovers for breakfast.", "❄", 24),
    "nye":         ("Happy New Year's Eve! See you on the other side.", "✨", 18),
}
# Which colour scheme each one uses (several share one).
THEME = {"christmaseve": "christmas", "boxingday": "christmas", "nye": "newyear", "mothering": "easter"}


def holiday_key(today: date | None = None) -> str | None:
    d = today or date.today()
    y = d.year
    easter = easter_sunday(y)
    fixed = {
        (1, 1): "newyear", (4, 23): "stgeorge", (10, 31): "halloween", (11, 5): "bonfire",
        (11, 11): "remembrance", (12, 24): "christmaseve", (12, 25): "christmas",
        (12, 26): "boxingday", (12, 31): "nye",
    }
    if (d.month, d.day) in fixed:
        return fixed[(d.month, d.day)]
    if d == easter - timedelta(days=47):
        return "pancake"
    if d == easter - timedelta(days=21):
        return "mothering"
    if easter - timedelta(days=2) <= d <= easter + timedelta(days=1):  # Good Friday to Easter Monday
        return "easter"
    if d == _nth_weekday(y, 11, 6, 2):  # Remembrance Sunday: second Sunday in November
        return "remembrance"
    return None


def today() -> dict | None:
    key = os.environ.get("HOLIDAY", "").strip().lower() or holiday_key()
    if key not in HOLIDAYS:
        return None
    text, deco, count = HOLIDAYS[key]
    # Decorations: deterministic "random" positions so the page doesn't jump on every refresh.
    bits = [{"left": (i * 37 + 11) % 100, "delay": (i * 1.7) % 9, "dur": 9 + (i * 2.3) % 7,
             "size": 10 + (i * 5) % 9} for i in range(count)]
    return {"key": key, "theme": THEME.get(key, key), "text": text, "deco": deco, "bits": bits}
