"""WoW: Forever's world events, from the game client's own calendar: the Holidays,
HolidayNames and HolidayDescriptions tables wago.tools publishes for the Forever
build (the same data the in-game calendar shows).

calendar(dest) writes calendar.parquet, one row per occurrence from a year back
to three years ahead:

  holiday_id     the client's holiday id
  event_name     e.g. "Darkmoon Faire (Mulgore)", "Feast of Winter Veil"
  location       where, when the description says (the Faire alternates)
  starts_at      realm time, as the client gives it
  ends_at
  description    the client's text, first paragraph

A holiday's dates are packed: minute, hour, weekday, day, month and year in bit
fields, where an all-ones field means "any". The schedule comes in four shapes:
  dated occurrences      the year is set (the Faire, Lunar Festival, Noblegarden)
  every year             the year is "any" (Winter Veil, Hallow's End, Midsummer)
  every week             only the weekday and hour are set (the fishing tournament)
  looping                a start and a cycle of durations (battleground weekends)
Holidays the client leaves unnamed are skipped.
"""

import csv
import datetime as dt
import io
import pathlib
import re
import urllib.request

import duckdb

WAGO = "https://wago.tools/db2/{table}/csv?product=wowf"


def _table(name: str) -> list:
    req = urllib.request.Request(WAGO.format(table=name), headers={"User-Agent": "wow-forever-market"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return list(csv.DictReader(io.StringIO(r.read().decode())))


def _unpack(v: int):
    """minute, hour, weekday, day (1-based), month (1-based), year; None for "any"."""
    v &= 0xFFFFFFFF
    if v == 0:
        return None
    mi, h, wd, d, mo, y = v & 63, (v >> 6) & 31, (v >> 11) & 7, (v >> 14) & 63, (v >> 20) & 15, (v >> 24) & 31
    return (None if mi == 63 else mi, None if h == 31 else h, None if wd == 7 else wd,
            None if d == 63 else d + 1, None if mo == 15 else mo + 1, None if y == 31 else 2000 + y)


def _location(description: str):
    m = re.search(r"this time (?:in|at) (?:idyllic )?(?:the foot of )?([A-Z][\w' ]+?)[.,]", description or "")
    return m.group(1).strip() if m else None


def occurrences(today: dt.date, back_days: int = 365, ahead_days: int = 3 * 365) -> list:
    names = {r["ID"]: r["Name_lang"] for r in _table("HolidayNames")}
    descs = {r["ID"]: r["Description_lang"] for r in _table("HolidayDescriptions")}
    lo = dt.datetime.combine(today - dt.timedelta(days=back_days), dt.time())
    hi = dt.datetime.combine(today + dt.timedelta(days=ahead_days), dt.time())
    out = []
    for h in _table("Holidays"):
        name = names.get(h["HolidayNameID"])
        if not name:
            continue
        desc = (descs.get(h["HolidayDescriptionID"]) or "").split("\n")[0].strip()
        loc = _location(desc)
        title = f"{name} ({'Mulgore' if loc == 'Thunder Bluff' else loc})" if name == "Darkmoon Faire" and loc else name
        durations = [int(h[f"Duration_{i}"]) for i in range(10)]
        dates = [p for p in (_unpack(int(h[f"Date_{i}"])) for i in range(26)) if p]

        def add(start, hours):
            hours = hours or 168   # a few dated holidays give no length; a week is the usual
            end = start + dt.timedelta(hours=hours)
            if end >= lo and start <= hi:
                out.append({"holiday_id": int(h["ID"]), "event_name": title, "location": loc,
                            "starts_at": start, "ends_at": end, "description": desc})

        if h["Looping"] == "1" and dates:
            mi, hr, _, d, mo, y = dates[0]
            cycle = sum(x for x in durations if x)
            start = dt.datetime(y, mo, d, hr or 0, mi or 0)
            while start > lo:
                start -= dt.timedelta(hours=cycle)
            while start <= hi:
                add(start, durations[0])
                start += dt.timedelta(hours=cycle)
            continue
        for i, (mi, hr, wd, d, mo, y) in enumerate(dates):
            hours = durations[i] if i < len(durations) and durations[i] else durations[0]
            if y and mo and d:
                add(dt.datetime(y, mo, d, hr or 0, mi or 0), hours)
            elif mo and d:
                for year in range(lo.year, hi.year + 1):
                    add(dt.datetime(year, mo, d, hr or 0, mi or 0), hours)
            elif wd is not None and hr is not None:
                # weekday 0 = Sunday, as the client counts
                first = lo + dt.timedelta(days=(wd - (lo.weekday() + 1) % 7) % 7)
                start = first.replace(hour=hr, minute=mi or 0)
                while start <= hi:
                    add(start, hours)
                    start += dt.timedelta(days=7)
    return out


def calendar(dest: pathlib.Path, today: dt.date = None) -> pathlib.Path:
    rows = occurrences(today or dt.date.today())
    con = duckdb.connect()
    con.execute("""create table c (holiday_id integer, event_name varchar, location varchar,
                                   starts_at timestamp, ends_at timestamp, description varchar)""")
    con.executemany("insert into c values (?, ?, ?, ?, ?, ?)",
                    [(r["holiday_id"], r["event_name"], r["location"], r["starts_at"], r["ends_at"], r["description"]) for r in rows])
    con.execute(f"copy (select * from c order by starts_at, event_name) to '{dest}' (format parquet)")
    print(f"calendar: {len(rows)} occurrences of {len({r['event_name'] for r in rows})} events")
    return dest
