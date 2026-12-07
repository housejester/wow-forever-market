"""Profession recipes from Blizzard's API: what each recipe makes and what it takes.

fetch_recipes() writes two parquet files, every row stamped with the game build
the data came from (the build in Blizzard's static namespace, e.g. 1.60.1_70399):

  recipes.parquet          one row per recipe: profession, skill tier, category,
                           product item and quantity made (null product: an enchant
                           or other recipe that makes no item)
  recipe_reagents.parquet  one row per reagent of a recipe: item and quantity

Each recipe also carries its skill thresholds and how it is learned, from the
Forever build's own client tables on wago.tools (fetch_skill):

  yellow_skill, gray_skill  SkillLineAbility's TrivialSkillLineRankLow and High: below
                            yellow a craft always gives a point (orange), from gray never
  skill_ups                 points one skill-up gives
  recipe_item_id            the pattern, plans, formula... that teaches it, if any
                            (ItemEffect's learn effect names the recipe's spell)
  cooldown_hours            hours before it can be crafted again (SpellCooldowns), if any
  cooldown_group            recipes that share the cooldown (SpellCategory, e.g. every
                            transmute), else the recipe's own name

and where it is learned, from recipe_sources.py (server data: CMaNGOS classic-db):

  learned_from              'automatic' (learned with the profession), 'trainer', 'vendor'
                            (a vendor sells its recipe item), 'pattern' (a recipe item
                            found another way: drops, quests) or 'unknown' (none of these;
                            most are recipes new in Forever)
  learn_skill               the skill needed to learn it that way
  trainer_fee, pattern_vendor_price, pattern_vendors, pattern_limited   what it costs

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
import urllib.request

import duckdb

import bnet
import recipe_sources

BUILD_RE = re.compile(r"namespace=static-([0-9][^&\"]*?)-forever-")


def current_build(bn: "bnet.BattleNet") -> str:
    """The game build of Blizzard's static data, read from the profession index's links."""
    raw = bn.raw("/data/wow/profession/index", f"static-forever-{bn.region}").decode()
    m = BUILD_RE.search(raw)
    if not m:
        raise RuntimeError("no build in the profession index's links")
    return m.group(1)


WAGO = "https://wago.tools/db2/{table}/csv?product=wowf"


def fetch_skill(dest: pathlib.Path) -> pathlib.Path:
    """Skill thresholds and learn sources per recipe (SkillLineAbility.ID = Blizzard's
    recipe id), from the WoW Forever client tables wago.tools publishes."""
    raw = dest / "wago"
    raw.mkdir(parents=True, exist_ok=True)
    for table in ("SkillLineAbility", "ItemXItemEffect", "ItemEffect", "Item", "ItemSparse",
                  "SpellCooldowns", "SpellCategories", "SpellCategory"):
        req = urllib.request.Request(WAGO.format(table=table), headers={"User-Agent": "wow-forever-market"})
        with urllib.request.urlopen(req, timeout=300) as r:
            (raw / f"{table}.csv").write_bytes(r.read())
    out = dest / "recipe_skill.parquet"
    duckdb.connect().execute(f"""
      copy (
        with taught as (
          -- a recipe item's learn effect (TriggerType 6) names the spell it teaches
          select e.SpellID as spell, min(x.ItemID) as item_id, min(s.RequiredSkillRank) as req,
                 min(s.Display_lang) as item_name
          from read_csv('{raw / 'ItemXItemEffect.csv'}', header=true) x
          join read_csv('{raw / 'ItemEffect.csv'}', header=true) e on e.ID = x.ItemEffectID and e.TriggerType = 6
          join read_csv('{raw / 'Item.csv'}', header=true) i on i.ID = x.ItemID and i.ClassID = 9
          join read_csv('{raw / 'ItemSparse.csv'}', header=true) s on s.ID = x.ItemID
          group by 1
        )
        select cast(a.ID as bigint) as recipe_id,
               cast(a.TrivialSkillLineRankLow as integer) as yellow_skill,
               cast(a.TrivialSkillLineRankHigh as integer) as gray_skill,
               cast(greatest(a.NumSkillUps, 1) as integer) as skill_ups,
               a.AcquireMethod = 1 as automatic,
               cast(t.req as integer) as recipe_item_skill,
               cast(t.item_id as bigint) as recipe_item_id,
               cast(t.item_name as varchar) as recipe_item_name,
               -- a cooldown of its own, or one its category shares (every transmute)
               cast(nullif(greatest(coalesce(cd.RecoveryTime, 0), coalesce(cd.CategoryRecoveryTime, 0)), 0) / 3600000.0 as double) as cooldown_hours,
               cast(case when coalesce(cd.CategoryRecoveryTime, 0) > 0 and cat.Name_lang is not null then cat.Name_lang end as varchar) as cooldown_category
        from read_csv('{raw / 'SkillLineAbility.csv'}', header=true) a
        left join taught t on t.spell = a.Spell
        left join (select SpellID, max(RecoveryTime) RecoveryTime, max(CategoryRecoveryTime) CategoryRecoveryTime
                   from read_csv('{raw / 'SpellCooldowns.csv'}', header=true) group by 1) cd on cd.SpellID = a.Spell
        left join (select SpellID, max(Category) Category from read_csv('{raw / 'SpellCategories.csv'}', header=true) group by 1) sc on sc.SpellID = a.Spell
        left join read_csv('{raw / 'SpellCategory.csv'}', header=true) cat on cat.ID = sc.Category
      ) to '{out}' (format parquet)
    """)
    return out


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
    add_learning(out)
    print(f"recipes: build {build}: {len(recipes)} recipes, {len(reagents)} reagent lines")
    return build


def add_learning(out: pathlib.Path) -> None:
    """Fold each recipe's thresholds and where it is learned into recipes.parquet."""
    skill = fetch_skill(out)
    src = recipe_sources.sources(skill, out / "wago", out)
    merged = out / "recipes.merged.parquet"
    duckdb.connect().execute(f"""copy (
        select r.*, s.* exclude (recipe_id, automatic, recipe_item_skill, cooldown_category), g.* exclude (recipe_id),
               case when s.cooldown_hours is not null then coalesce(s.cooldown_category, r.recipe_name) end as cooldown_group,
               case when s.automatic then 'automatic' when g.trainer_fee is not null then 'trainer'
                    when g.pattern_vendor_price is not null then 'vendor'
                    when s.recipe_item_id is not null then 'pattern' else 'unknown' end as learned_from,
               cast(case when s.automatic then 1 when g.trainer_fee is not null then g.trainer_skill
                         when s.recipe_item_id is not null then s.recipe_item_skill end as integer) as learn_skill
        from '{out / 'recipes.parquet'}' r
        left join '{skill}' s using (recipe_id)
        left join '{src}' g using (recipe_id)
      ) to '{merged}' (format parquet)""")
    merged.replace(out / "recipes.parquet")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=pathlib.Path, default=pathlib.Path("../build/recipes"))
    ap.add_argument("--region", default="us")
    args = ap.parse_args()
    fetch_recipes(args.region, args.out)


if __name__ == "__main__":
    main()
