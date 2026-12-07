"""Profession recipes from Blizzard's API: what each recipe makes and what it takes.

fetch_recipes() writes two parquet files, every row stamped with the game build
the data came from (the build in Blizzard's static namespace, e.g. 1.60.1_70399):

  recipes.parquet          one row per recipe: profession, skill tier, category,
                           product item and quantity made (null product: an enchant
                           or other recipe that makes no item)
  recipe_reagents.parquet  one row per reagent of a recipe: item and quantity

current_build() reads the build from one small API call, so the daily sync can
re-fetch only when Blizzard ships a patch.

Run: python recipes.py --out ../build/recipes
"""

import argparse
import json
import pathlib
import re
import time
import urllib.error

import duckdb

import bnet

BUILD_RE = re.compile(r"namespace=static-([0-9][^&\"]*?)-forever-")


def current_build(bn: "bnet.BattleNet") -> str:
    """The game build of Blizzard's static data, read from the profession index's links."""
    raw = bn.raw("/data/wow/profession/index", f"static-forever-{bn.region}").decode()
    m = BUILD_RE.search(raw)
    if not m:
        raise RuntimeError("no build in the profession index's links")
    return m.group(1)


def fetch_recipes(region: str, out: pathlib.Path) -> str:
    out.mkdir(parents=True, exist_ok=True)
    bn = bnet.BattleNet(region)
    ns = f"static-forever-{region}"
    build = current_build(bn)
    index = bn.get("/data/wow/profession/index", ns)["professions"]
    recipes, reagents = [], []
    for prof in index:
        if "[DNT]" in prof["name"]:
            continue
        detail = bn.get(f"/data/wow/profession/{prof['id']}", ns)
        for tier in detail.get("skill_tiers", []):
            t = bn.get(f"/data/wow/profession/{prof['id']}/skill-tier/{tier['id']}", ns)
            for cat in t.get("categories", []):
                for r in cat.get("recipes", []):
                    try:
                        rec = bn.get(f"/data/wow/recipe/{r['id']}", ns)
                    except urllib.error.HTTPError as e:
                        print(f"recipe {r['id']} {r.get('name')}: HTTP {e.code}, skipped")
                        continue
                    item = rec.get("crafted_item") or rec.get("alliance_crafted_item") or {}
                    qty = rec.get("crafted_quantity") or {}
                    made = qty.get("value") or (
                        (qty.get("minimum", 1) + qty.get("maximum", qty.get("minimum", 1))) / 2 if qty else None)
                    recipes.append({
                        "build": build, "recipe_id": rec["id"], "recipe_name": rec.get("name"),
                        "profession_id": prof["id"], "profession": prof["name"],
                        "skill_tier": tier["name"], "tier_min_skill": t.get("minimum_skill_level"),
                        "tier_max_skill": t.get("maximum_skill_level"), "category": cat.get("name"),
                        "product_item_id": item.get("id"), "product_name": item.get("name"),
                        "quantity_made": float(made) if item and made else None,
                        "reagent_count": len(rec.get("reagents", [])),
                    })
                    for g in rec.get("reagents", []):
                        reagents.append({"build": build, "recipe_id": rec["id"],
                                         "reagent_item_id": g["reagent"]["id"],
                                         "reagent_name": g["reagent"].get("name"),
                                         "quantity": int(g["quantity"])})
                    time.sleep(0.03)
            print(f"recipes: {prof['name']} {tier['name']}: {sum(1 for x in recipes if x['profession_id'] == prof['id'])} so far")
    con = duckdb.connect()
    for name, rows, cols in (
        ("recipes", recipes, """cast(build as varchar) build, cast(recipe_id as bigint) recipe_id,
            cast(recipe_name as varchar) recipe_name, cast(profession_id as bigint) profession_id,
            cast(profession as varchar) profession, cast(skill_tier as varchar) skill_tier,
            cast(tier_min_skill as integer) tier_min_skill, cast(tier_max_skill as integer) tier_max_skill,
            cast(category as varchar) category, cast(product_item_id as bigint) product_item_id,
            cast(product_name as varchar) product_name, cast(quantity_made as double) quantity_made,
            cast(reagent_count as integer) reagent_count"""),
        ("recipe_reagents", reagents, """cast(build as varchar) build, cast(recipe_id as bigint) recipe_id,
            cast(reagent_item_id as bigint) reagent_item_id, cast(reagent_name as varchar) reagent_name,
            cast(quantity as integer) quantity"""),
    ):
        tmp = out / f"{name}.json.tmp"
        tmp.write_text(json.dumps(rows))
        con.execute(f"copy (select {cols} from read_json_auto('{tmp}', maximum_object_size=1000000000)) "
                    f"to '{out / (name + '.parquet')}' (format parquet)")
        tmp.unlink()
    print(f"recipes: build {build}: {len(recipes)} recipes, {len(reagents)} reagent lines")
    return build


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=pathlib.Path, default=pathlib.Path("../build/recipes"))
    ap.add_argument("--region", default="us")
    args = ap.parse_args()
    fetch_recipes(args.region, args.out)


if __name__ == "__main__":
    main()
