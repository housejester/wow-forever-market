"""One-time backfill of daily price history from Forever AH, before our own
collection started.

For the --top most-sold items (TradeSkillMaster's region file), fetches each
item's daily history on Forever AH's combined ("All Auction Houses") house and writes <history>/ah_backfill/<region>_daily.parquet:
one row per item per day with min / p10 / median unit price, quantity and
listings. Run it after collect.py, which writes the TSM file it takes the
item list from. Forever AH answers slowly (up to minutes per item), so the default is the 200 most-sold items;
it caches each item's response, so an interrupted run picks up where it stopped.

Run: python scripts/backfill.py --history ../wow-forever-market-data/history
"""

import argparse
import json
import pathlib

import duckdb

from collect import FAH, get, get_json


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--history", required=True, type=pathlib.Path)
    ap.add_argument("--region", default="us")
    ap.add_argument("--cache", type=pathlib.Path, default=pathlib.Path(".backfill-cache"))
    ap.add_argument("--top", type=int, default=200, help="backfill the N most-sold items")
    args = ap.parse_args()

    houses = json.loads(get(f"{FAH}/houses"))
    unified = next(h for h in houses if h["region"] == args.region and h["house_type"] == "unified")
    key = unified["house_key"]

    # The items people trade most, by TradeSkillMaster's region-wide sales.
    latest = sorted((args.history / "tsm_region").glob("*.parquet"))[-1]
    items = [r[0] for r in duckdb.connect().execute(f"""
      select item_id from '{latest}' order by sold_per_day desc nulls last limit {int(args.top)}
    """).fetchall()]
    print(f"backfilling {len(items)} items on house {key}, the most sold in {latest.name}")

    cache = args.cache / args.region
    cache.mkdir(parents=True, exist_ok=True)
    for i, item_id in enumerate(items, 1):
        f = cache / f"{item_id}.json"
        if f.exists():
            continue
        f.write_text(json.dumps(get_json(f"/houses/{key}/items/{item_id}/history", resolution="day")))
        if i % 250 == 0:
            print(f"{i}/{len(items)}")

    rows = []
    for f in cache.glob("*.json"):
        d = json.loads(f.read_text())
        for p in d.get("points", []):
            rows.append({"region": args.region, "item_id": d["item"]["item_id"], "day": p["ts"][:10],
                         "min_unit": p.get("min_unit"), "p10_unit": p.get("p10_unit"),
                         "median_unit": p.get("median_unit"), "quantity": p.get("quantity"),
                         "listings": p.get("listings")})
    out = args.history / "ah_backfill"
    out.mkdir(parents=True, exist_ok=True)
    tmp = out / "rows.json.tmp"
    tmp.write_text(json.dumps(rows))
    dest = out / f"{args.region}_daily.parquet"
    duckdb.connect().execute(f"""
      copy (select * replace (cast(day as date) as day) from read_json_auto('{tmp}', maximum_object_size=1000000000))
      to '{dest}' (format parquet)
    """)
    tmp.unlink()
    print(f"wrote {dest}: {len(rows)} rows")


if __name__ == "__main__":
    main()
