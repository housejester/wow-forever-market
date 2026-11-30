"""Collect one day's TradeSkillMaster files for WoW: Forever into the history directory.

Writes, for the UTC date of the run (or --date):

  <history>/tsm_region/<date>.parquet  the US Forever region file: market value,
                                       60-day historical value, and sale signals
                                       from TSM users (avg sale price, sale rate,
                                       sold per day)
  <history>/tsm_realm/<date>.parquet   the file for each ruleset (Normal, PvP,
                                       Roleplay, Roleplay PvP) and faction: market
                                       value, lowest buyout, recent and historical value

Auction listings come from Blizzard's API instead (scripts/bnet.py). The Forever
AH helpers here (get_json) serve the one-time backfill.

Re-running for a date that already has files skips them, so a retried job never
downloads a file twice (TSM's terms: at most once per update).

Run: python scripts/collect.py --history ../wow-forever-market-data/history
Needs only `duckdb`.
"""

import argparse
import datetime as dt
import json
import pathlib
import time
import urllib.parse
import urllib.request

import duckdb

TSM_REGION = "https://public-data.tradeskillmaster.com/forever/{region}/region/items.csv"
TSM_REALM = "https://public-data.tradeskillmaster.com/forever/{region}/realm/{slug}/items.csv"
# TradeSkillMaster lists Forever's auction houses as one "realm" per ruleset and
# faction (tradeskillmaster.com/forever/us, Nov 30, 2026). Add a ruleset here
# when Forever opens one (Hardcore is expected in 2027).
TSM_RULESETS = {
    "us": ["normal", "pvp", "roleplay", "roleplay-pvp"],
    "eu": ["normal", "pvp", "roleplay", "roleplay-pvp"],
}
FAH = "https://forever-ah.com/v1"
UA = {"User-Agent": "wow-forever-market-data-app/0.1 (+https://github.com/housejester/wow-forever-market)"}
PAUSE_S = 1.05      # Forever AH asks for about one request a second


def get(url: str, retries: int = 4):
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                wait = int(e.headers.get("Retry-After") or 0) or 5 * (attempt + 1)
                time.sleep(wait)
                continue
            raise
        except urllib.error.URLError:
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"giving up on {url}")


def get_json(path: str, **params):
    q = urllib.parse.urlencode(params)
    data = json.loads(get(f"{FAH}{path}{'?' + q if q else ''}"))
    time.sleep(PAUSE_S)
    return data



def collect_tsm(region: str, day: str, out: pathlib.Path) -> None:
    dest = out / "tsm_region" / f"{day}.parquet"
    if dest.exists():
        print(f"skip {dest} (exists)")
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    raw = dest.with_suffix(".csv.tmp")
    raw.write_bytes(get(TSM_REGION.format(region=region)))
    con = duckdb.connect()
    con.execute(f"""
      copy (
        select date '{day}' as snapshot_date, '{region}' as region,
               itemId as item_id, name, marketValue as market_value, historical as historical_value,
               avgSalePrice as avg_sale_price, saleRate as sale_rate, soldPerDay as sold_per_day,
               updatedAt as source_updated_at
        from read_csv_auto('{raw}')
      ) to '{dest}' (format parquet)
    """)
    raw.unlink()
    n = con.execute(f"select count(*) from '{dest}'").fetchone()[0]
    print(f"tsm_region {day}: {n} items")


def collect_tsm_realms(region: str, day: str, out: pathlib.Path) -> None:
    """TradeSkillMaster's file for each ruleset and faction auction house: market
    value, lowest buyout, recent and 60-day historical value, for every item."""
    dest = out / "tsm_realm" / f"{day}.parquet"
    if dest.exists():
        print(f"skip {dest} (exists)")
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    parts = []
    for ruleset in TSM_RULESETS.get(region, []):
        for fac in ("alliance", "horde"):
            raw = dest.parent / f"{day}-{ruleset}-{fac}.csv.tmp"
            try:
                raw.write_bytes(get(TSM_REALM.format(region=region, slug=f"{ruleset}-{fac}")))
            except urllib.error.HTTPError as e:
                print(f"tsm_realm {ruleset}-{fac}: HTTP {e.code}, skipped")
                continue
            parts.append(f"""
              select date '{day}' as snapshot_date, '{region}' as region, '{ruleset}' as ruleset,
                     '{fac.capitalize()}' as faction, itemId as item_id, marketValue as market_value,
                     minBuyout as min_buyout, recent as recent_value, historical as historical_value,
                     updatedAt as source_updated_at
              from read_csv_auto('{raw}')""")
    if parts:
        con.execute(f"copy ({' union all '.join(parts)}) to '{dest}' (format parquet)")
        n = con.execute(f"select count(*) from '{dest}'").fetchone()[0]
        print(f"tsm_realm {day}: {n} rows from {len(parts)} auction houses")
    for raw in dest.parent.glob(f"{day}-*.csv.tmp"):
        raw.unlink()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--history", required=True, type=pathlib.Path)
    ap.add_argument("--region", default="us")
    ap.add_argument("--date", default=dt.datetime.now(dt.timezone.utc).date().isoformat())
    args = ap.parse_args()
    collect_tsm(args.region, args.date, args.history)
    collect_tsm_realms(args.region, args.date, args.history)


if __name__ == "__main__":
    main()
