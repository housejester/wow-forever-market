"""Resolve vendor_reagents.csv (names) to item ids from the recipe data, and take each
item's vendor price (purchase_price, copper, for purchase_quantity units) from
Blizzard's item API. Writes vendor_reagents.parquet: item_id, name, vendor_unit_price.

Run: python vendor_prices.py --recipes ../build/recipes --out ../build/recipes
"""
import argparse, json, pathlib, time, urllib.error
import duckdb
import bnet

REPO = pathlib.Path(__file__).resolve().parent.parent


def vendor_prices(region: str, recipes_dir: pathlib.Path, out: pathlib.Path) -> pathlib.Path:
    con = duckdb.connect()
    rows = con.execute(f"""
      select v.name, min(r.reagent_item_id) as item_id, count(distinct r.reagent_item_id) as ids
      from read_csv('{REPO / 'vendor_reagents.csv'}', header=true) v
      left join '{recipes_dir / 'recipe_reagents.parquet'}' r on r.reagent_name = v.name
      group by v.name order by v.name
    """).fetchall()
    bn = bnet.BattleNet(region)
    found = []
    for name, item_id, ids in rows:
        if item_id is None:
            print(f"vendor: {name}: not a reagent in any recipe, skipped")
            continue
        if ids > 1:
            print(f"vendor: {name}: {ids} item ids share the name, using {item_id}")
        it = None
        for ns in (f"static-forever-{region}", f"static-classic1x-{region}"):
            try:
                it = bn.get(f"/data/wow/item/{item_id}", ns)
                break
            except urllib.error.HTTPError:
                continue
        time.sleep(0.05)
        price, per = (it or {}).get("purchase_price"), (it or {}).get("purchase_quantity") or 1
        if not price:
            print(f"vendor: {name} ({item_id}): no vendor price in the item API, skipped")
            continue
        found.append({"item_id": item_id, "name": name, "vendor_unit_price": price / per})
    dest = out / "vendor_reagents.parquet"
    tmp = out / "vendor.json.tmp"
    tmp.write_text(json.dumps(found))
    con.execute(f"""copy (select cast(item_id as bigint) as item_id, cast(name as varchar) as name,
                         cast(vendor_unit_price as double) vendor_unit_price
                  from read_json_auto('{tmp}')) to '{dest}' (format parquet)""")
    tmp.unlink()
    print(f"vendor: {len(found)} of {len(rows)} reagents priced")
    return dest


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--recipes", type=pathlib.Path, default=pathlib.Path("../build/recipes"))
    ap.add_argument("--out", type=pathlib.Path, default=pathlib.Path("../build/recipes"))
    ap.add_argument("--region", default="us")
    a = ap.parse_args()
    vendor_prices(a.region, a.recipes, a.out)
