"""One-time move of the history collected before hourly loads (Nov 23-30, 2026) into
the keyed tables sync.py appends to. Run once, before the first hourly sync.

  history.market_snapshots  the Nov 30 Blizzard snapshot (houses and scopes), plus
                            Forever AH's daily history for Nov 23-29 as house_id 0
                            ("All rulesets") rows at 00:00 UTC of each day
  history.items             item details collected so far
  history.tsm_region, history.tsm_realm, tsm_latest   the Nov 30 TradeSkillMaster files
  houses, events            from the repo

Run: python scripts/migrate_history.py --history ../wow-forever-market-data/history
"""

import argparse
import os
import pathlib

import duckdb

import bnet
from credible import Credible
from sync import append, replace

REPO = pathlib.Path(__file__).resolve().parent.parent


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--history", required=True, type=pathlib.Path)
    ap.add_argument("--out", type=pathlib.Path, default=pathlib.Path("build/migrate"))
    ap.add_argument("--cred", default="cred")
    ap.add_argument("--dry-run", action="store_true", help="write the files, load nothing")
    args = ap.parse_args()
    os.environ.setdefault("CRED_ORG", "jimmeh")
    os.environ.setdefault("CRED_ENV", "wow-forever")
    h, out = args.history, args.out
    out.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    # Day boundaries in UTC, as the hourly runs use, whatever the machine's zone.
    con.execute("set TimeZone = 'UTC'")

    snaps = out / "market_snapshots_migrated.parquet"
    con.execute(f"""
      copy (
        select date_trunc('hour', min(scanned_at) over (partition by snapshot_date)) as snapshot_at, region,
               cast(house_id as integer) as house_id, cast(item_id as bigint) as item_id,
               cast(min_unit as bigint) as min_unit, cast(p10_unit as bigint) as p10_unit,
               cast(median_unit as bigint) as median_unit, cast(quantity as bigint) as quantity,
               cast(listings as bigint) as listings, 'Blizzard snapshot' as data_source
        from read_parquet('{h}/bnet_market/*.parquet')
        union all
        select cast(day as timestamptz) as snapshot_at, region, cast(0 as integer), cast(item_id as bigint),
               cast(min_unit as bigint), cast(p10_unit as bigint), cast(median_unit as bigint),
               cast(quantity as bigint), cast(listings as bigint), 'Forever AH history'
        from read_parquet('{h}/ah_backfill/*.parquet')
        where day < (select min(snapshot_date) from read_parquet('{h}/bnet_market/*.parquet'))
      ) to '{snaps}' (format parquet)
    """)
    items = out / "items_migrated.parquet"
    con.execute(f"copy (select {bnet.ITEM_COLUMNS} from '{h}/items/us.parquet') to '{items}' (format parquet)")
    region_files = sorted((h / "tsm_region").glob("*.parquet"))
    realm_files = sorted((h / "tsm_realm").glob("*.parquet"))
    tsm_region = out / "tsm_region_migrated.parquet"
    tsm_realm = out / "tsm_realm_migrated.parquet"
    con.execute(f"copy (select * from read_parquet({[str(p) for p in region_files]})) to '{tsm_region}' (format parquet)")
    con.execute(f"copy (select * from read_parquet({[str(p) for p in realm_files]})) to '{tsm_realm}' (format parquet)")
    houses, events = out / "houses.parquet", out / "events.parquet"
    con.execute(f"copy (select * from read_csv('{REPO / 'houses.csv'}', header=true)) to '{houses}' (format parquet)")
    con.execute(f"""copy (select cast(day as date) as event_date, kind, title, url
                         from read_csv_auto('{REPO / 'events.csv'}', header=true)) to '{events}' (format parquet)""")
    for f in (snaps, items, tsm_region, tsm_realm):
        print(f"{f.name}: {con.execute(f'select count(*) from {chr(39)}{f}{chr(39)}').fetchone()[0]} rows")
    if args.dry_run:
        return

    cred = Credible(cred=args.cred)
    append(cred, "history.market_snapshots", snaps)
    replace(cred, "latest_market", snaps_latest(con, snaps, out))
    append(cred, "history.items", items)
    append(cred, "history.tsm_region", tsm_region)
    append(cred, "history.tsm_realm", tsm_realm)
    replace(cred, "tsm_latest", region_files[-1])
    replace(cred, "houses", houses)
    replace(cred, "events", events)


def snaps_latest(con, snaps, out):
    latest = out / "latest_market_migrated.parquet"
    con.execute(f"""copy (select * from '{snaps}' where snapshot_at = (select max(snapshot_at) from '{snaps}'))
                    to '{latest}' (format parquet)""")
    return latest


if __name__ == "__main__":
    main()
