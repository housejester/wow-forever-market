"""Merge the history directory into the tables the model reads, and
optionally load them into the Credible database.

Writes <out>/*.parquet:

  items            one row per item: name, quality, class, subclass, levels, vendor price
                   (Blizzard's item API, falling back to TradeSkillMaster's name)
  houses           houses.csv from the repo: each auction house's faction and ruleset
  market_daily     Blizzard snapshot, one row per auction house per item per collected day
  market_scope_daily  the same for each scope: every house combined ("All rulesets") and
                   each ruleset's houses combined (Normal, PvP, Roleplay, Roleplay PvP)
  tsm_daily        TradeSkillMaster region values per item per collected day
  tsm_realm_daily  TradeSkillMaster values per ruleset and faction per item per day
  price_history    price per scope per item per day: our snapshots, plus Forever AH's
                   daily history (All rulesets only) for days before our snapshots began
  events           events.csv from the repo: launches and raid openings

Every daily table carries `days_ago` (0 = the newest day in that table), so views
can say "latest" or "7 days ago" without a subquery.

Run:  python scripts/build_tables.py --history <dir> --out build
      python scripts/build_tables.py --history <dir> --out build --load forever
--load replaces each table in that database through credible.py, in CRED_ORG /
CRED_ENV on CRED_CELL (default staging), authenticated by CRED_TOKEN or `cred token`.
"""

import argparse
import pathlib

import duckdb

REPO = pathlib.Path(__file__).resolve().parent.parent
TABLES = ("items", "houses", "market_daily", "market_scope_daily", "tsm_daily", "tsm_realm_daily",
          "price_history", "events")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--history", required=True, type=pathlib.Path)
    ap.add_argument("--region", default="us")
    ap.add_argument("--out", type=pathlib.Path, default=pathlib.Path("build"))
    ap.add_argument("--load", metavar="DATABASE")
    ap.add_argument("--cred", default="cred", help="cred CLI command")
    args = ap.parse_args()

    h, out, region = args.history, args.out, args.region
    out.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    con.execute(f"create view bnet as select * from read_parquet('{h}/bnet_market/*.parquet', union_by_name=true)")
    con.execute(f"create view tsm as select * from read_parquet('{h}/tsm_region/*.parquet', union_by_name=true)")
    con.execute(f"create view tsm_realm as select * from read_parquet('{h}/tsm_realm/*.parquet', union_by_name=true)")
    con.execute(f"create view bitems as select * from '{h}/items/{region}.parquet'")
    backfill = h / "ah_backfill" / f"{region}_daily.parquet"
    if backfill.exists():
        con.execute(f"create view bf as select * from '{backfill}'")
    else:
        con.execute("create view bf as select null::varchar as region, null::bigint as item_id, null::date as day, "
                    "null::bigint as min_unit, null::bigint as p10_unit, null::bigint as median_unit, "
                    "null::bigint as quantity, null::bigint as listings where false")

    def write(name: str, sql: str) -> None:
        dest = out / f"{name}.parquet"
        con.execute(f"copy ({sql}) to '{dest}' (format parquet)")
        n = con.execute(f"select count(*) from '{dest}'").fetchone()[0]
        print(f"{name:16} {n:>9} rows")

    write("items", """
      select item_id, name, quality, item_class, item_subclass, item_level, required_level, vendor_sell_price
      from bitems where name is not null
      union all
      select item_id, any_value(name), null, null, null, null, null, null
      from tsm where item_id not in (select item_id from bitems where name is not null)
      group by item_id
    """)
    write("houses", f"select * from read_csv('{REPO / 'houses.csv'}', header=true)")
    # A scope is every house combined ("All rulesets", house_id 0) or one ruleset's
    # houses combined (house_id 1000 + ruleset id); its name is houses.csv's ruleset.
    con.execute(f"""
      create view scopes as
      select house_id, ruleset as scope from read_csv('{REPO / 'houses.csv'}', header=true)
      where house_id = 0 or house_id >= 1000
    """)
    write("market_daily", """
      select snapshot_date, region, house_id, item_id, min_unit, p10_unit, median_unit, quantity, listings,
             date_diff('day', snapshot_date, max(snapshot_date) over ()) as days_ago
      from bnet where house_id between 1 and 999
    """)
    write("market_scope_daily", """
      select b.snapshot_date, b.region, s.scope, b.item_id, b.min_unit, b.p10_unit, b.median_unit,
             b.quantity, b.listings,
             date_diff('day', b.snapshot_date, max(b.snapshot_date) over ()) as days_ago
      from bnet b join scopes s using (house_id)
    """)
    write("tsm_daily", """
      select * exclude (name), date_diff('day', snapshot_date, max(snapshot_date) over ()) as days_ago from tsm
    """)
    write("tsm_realm_daily", """
      select *, date_diff('day', snapshot_date, max(snapshot_date) over ()) as days_ago from tsm_realm
    """)
    write("price_history", f"""
      with ours as (
        select s.scope, b.item_id, b.snapshot_date as price_date, b.min_unit, b.p10_unit, b.median_unit,
               b.quantity, b.listings, 'Blizzard snapshot' as data_source
        from bnet b join scopes s using (house_id)
      ),
      theirs as (
        select 'All rulesets' as scope, item_id, day as price_date, min_unit, p10_unit, median_unit,
               quantity, listings, 'Forever AH history' as data_source
        from bf where day < (select coalesce(min(price_date), date '9999-01-01') from ours)
      ),
      allrows as (select * from ours union all select * from theirs)
      select '{region}' as region, *, date_diff('day', price_date, max(price_date) over ()) as days_ago
      from allrows
    """)
    write("events", f"select cast(day as date) as event_date, kind, title, url from read_csv_auto('{REPO / 'events.csv'}', header=true)")

    if args.load:
        # Through the control plane's table and load API (credible.py): the published
        # cred CLI's `add table` creates a table from a file, which the API no longer
        # does. Each table is keyless and replaced whole.
        from credible import Credible
        cred = Credible(cred=args.cred)
        for name in TABLES:
            cred.put_table(args.load, name)
            cred.load(args.load, name, [out / f"{name}.parquet"], mode="replace")
            print(f"{name}: replaced")


if __name__ == "__main__":
    main()
