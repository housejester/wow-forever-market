"""What each dungeon and raid drops, per run: the creatures in it, the gold they drop
and the items they drop per kill. For ranking where to farm by today's prices.

Loot and spawns are Classic Era's, from the CMaNGOS classic-db dump (GPL-3.0; facts
only reach the database): creature (spawns per map), creature_template (name, levels,
rank, gold drop, loot id), creature_loot_template and reference_loot_template. The
dungeons new in Forever are not in it. Names and instance types come from the
Forever client's Map table, and each item's name, quality, binding and vendor price
from its ItemSparse table, which holds only the items Forever added or changed;
the rest from Classic Era's (wago.tools).

A loot table is read as the server rolls it:
  - an entry outside any group drops on its own at its chance
  - a group drops at most one of its entries: the ones with a chance at that chance,
    the ones without one sharing what is left of 100% equally
  - a negative mincountOrRef points at a reference table, rolled maxcount times
    at the entry's chance (references can nest)
  - a negative chance is a quest drop, only for people on the quest: left out
A count range drops its mean.

dungeons(dest, wago_dir) writes
  dungeon_mobs.parquet   map, dungeon, instance type, creature, rank, levels, spawns,
                         gold per kill (copper, the mean of its range)
  dungeon_drops.parquet  map, dungeon, creature (name, rank, spawns), item, expected count
                         per kill and per run (every spawn killed once), the item's count per
                         run from every mob in the dungeon (item_per_run), and the item's
                         name, quality, binding and vendor sell price
"""

import functools
import json
import pathlib

import duckdb

import recipe_sources as rs

TABLES = ("creature", "creature_template", "creature_loot_template", "reference_loot_template")
KEEP = {
    "creature": ["guid", "id", "map"],
    "creature_template": ["Entry", "Name", "MinLevel", "MaxLevel", "Rank", "LootId", "MinLootGold", "MaxLootGold"],
    "creature_loot_template": ["entry", "item", "ChanceOrQuestChance", "groupid", "mincountOrRef", "maxcount"],
    "reference_loot_template": ["entry", "item", "ChanceOrQuestChance", "groupid", "mincountOrRef", "maxcount"],
}
BINDING = {0: "none", 1: "on pickup", 2: "on equip", 3: "on use", 4: "quest"}
QUALITY = {0: "POOR", 1: "COMMON", 2: "UNCOMMON", 3: "RARE", 4: "EPIC", 5: "LEGENDARY", 6: "ARTIFACT", 7: "HEIRLOOM"}


def _num(v, cast=float, default=0):
    try:
        return cast(v)
    except (TypeError, ValueError):
        return default


def _expectation(tables: dict):
    """per_kill(table, entry) -> {item_id: expected count per roll of that loot table}."""
    by_entry = {}
    for name in ("creature_loot_template", "reference_loot_template"):
        rows = {}
        for r in tables[name]:
            rows.setdefault(_num(r["entry"], int), []).append(r)
        by_entry[name] = rows

    @functools.lru_cache(maxsize=None)
    def per_roll(name: str, entry: int, depth: int = 0) -> tuple:
        out = {}
        if depth > 5:
            return ()
        rows = by_entry[name].get(entry, [])

        def add(r, chance):
            ref, maxc = _num(r["mincountOrRef"], int, 1), _num(r["maxcount"], int, 1)
            if ref < 0:   # a reference table, rolled maxcount times
                for item, n in per_roll("reference_loot_template", -ref, depth + 1):
                    out[item] = out.get(item, 0) + chance * max(maxc, 1) * n
            else:
                out[_num(r["item"], int)] = out.get(_num(r["item"], int), 0) + chance * (max(ref, 1) + max(maxc, ref, 1)) / 2

        groups = {}
        for r in rows:
            chance = _num(r["ChanceOrQuestChance"])
            if chance < 0:
                continue   # quest drop
            g = _num(r["groupid"], int)
            if g == 0:
                add(r, chance / 100)
            else:
                groups.setdefault(g, []).append(r)
        for rs_ in groups.values():
            explicit = sum(_num(r["ChanceOrQuestChance"]) for r in rs_ if _num(r["ChanceOrQuestChance"]) > 0)
            equal = [r for r in rs_ if _num(r["ChanceOrQuestChance"]) == 0]
            share = max(0.0, 100 - explicit) / len(equal) if equal else 0
            for r in rs_:
                c = _num(r["ChanceOrQuestChance"])
                add(r, (c if c > 0 else share) / 100)
        return tuple(out.items())

    return per_roll


def dungeons(dest: pathlib.Path, wago_dir: pathlib.Path) -> tuple:
    dump = rs.read_dump(rs.classic_db(dest), TABLES)
    dump = {t: [{k: r.get(k) for k in KEEP[t]} for r in rows] for t, rows in dump.items()}
    maps = rs._get(rs.WAGO_ERA.replace("wow_classic_era", "wowf").format(table="Map"), wago_dir / "Map.csv")
    era_items = rs._get(rs.WAGO_ERA.format(table="ItemSparse"), wago_dir / "era_ItemSparse.csv")
    per_roll = _expectation(dump)
    con = duckdb.connect()
    for t in ("creature", "creature_template"):
        f = dest / "cmangos" / f"dg_{t}.json"
        f.write_text(json.dumps(dump[t]))
        con.execute(f"create table {t} as select * from read_json_auto('{f}', maximum_object_size=1000000000)")
        f.unlink()
    con.execute(f"""
      create table mobs as
      select cast(m.ID as integer) map_id, m.MapName_lang dungeon,
             case cast(m.InstanceType as integer) when 1 then 'dungeon' when 2 then 'raid' end instance_type,
             cast(m.MaxPlayers as integer) max_players,
             cast(t.Entry as bigint) creature_id, t.Name creature_name, cast(t.Rank as integer) rank_code,
             cast(t.MinLevel as integer) min_level, cast(t.MaxLevel as integer) max_level,
             count(*) spawns, (cast(t.MinLootGold as double) + cast(t.MaxLootGold as double)) / 2 gold_per_kill,
             cast(t.LootId as bigint) loot_id
      from creature c
      join creature_template t on cast(t.Entry as bigint) = cast(c.id as bigint)
      join read_csv('{maps}', header=true) m on cast(m.ID as integer) = cast(c.map as integer)
      where cast(m.InstanceType as integer) in (1, 2)
      group by all
    """)
    drops = []
    for map_id, dungeon, cid, loot_id in con.execute("select map_id, dungeon, creature_id, loot_id from mobs where loot_id > 0").fetchall():
        for item, n in per_roll("creature_loot_template", int(loot_id)):
            if n > 0:
                drops.append((map_id, dungeon, cid, item, n))
    con.execute("create table d (map_id integer, dungeon varchar, creature_id bigint, item_id bigint, per_kill double)")
    con.executemany("insert into d values (?, ?, ?, ?, ?)", drops)
    mobs_out, drops_out = dest / "dungeon_mobs.parquet", dest / "dungeon_drops.parquet"
    # A dungeon's level range: its mobs that drop gold or loot (not critters), the 10th
    # percentile of their lowest level to the highest level of any of them.
    con.execute(f"""copy (
        with lv as (
          select map_id, cast(round(quantile_cont(min_level, 0.1) filter (where rank_code <> 3)) as integer) low_level,
                 max(max_level) high_level
          from mobs where gold_per_kill > 0 or loot_id > 0 group by 1
        )
        select m.*, case rank_code when 1 then 'elite' when 2 then 'rare elite' when 3 then 'boss'
                                   when 4 then 'rare' else 'normal' end as rank,
               coalesce(lv.low_level, lv.high_level) low_level, lv.high_level,
               case when m.instance_type = 'raid' then m.max_players else 5 end as group_size
        from mobs m left join lv using (map_id) order by map_id, creature_id) to '{mobs_out}' (format parquet)""")
    con.execute(f"""
      copy (
        select d.*, m.creature_name, m.rank, m.spawns, d.per_kill * m.spawns as per_run,
               -- the item's expected count per run from every mob in the dungeon
               sum(d.per_kill * m.spawns) over (partition by d.map_id, d.item_id) as item_per_run,
               cast(s.Display_lang as varchar) item_name,
               case cast(s.OverallQualityID as integer) {" ".join(f"when {k} then '{v}'" for k, v in QUALITY.items())} end quality,
               case cast(s.Bonding as integer) {" ".join(f"when {k} then '{v}'" for k, v in BINDING.items())} end binding,
               cast(s.SellPrice as bigint) sell_price
        from d left join (
          -- Forever's row where it has one, else Classic Era's
          select * from (
            select ID, Display_lang, OverallQualityID, Bonding, SellPrice, 0 pref from read_csv('{wago_dir / 'ItemSparse.csv'}', header=true)
            union all
            select ID, Display_lang, OverallQualityID, Bonding, SellPrice, 1 from read_csv('{era_items}', header=true)
          ) qualify row_number() over (partition by ID order by pref) = 1
        ) s on cast(s.ID as bigint) = d.item_id
        join '{mobs_out}' m using (map_id, creature_id)
        order by map_id, creature_id, item_id
      ) to '{drops_out}' (format parquet)
    """)
    # Bosses: the boss rank (raids), or a single-spawn elite whose own loot has a green or
    # better item at 10% or more (dungeon bosses carry the plain elite rank).
    con.execute(f"""
      create table bosses as
      select distinct map_id, creature_id from '{drops_out}'
      where rank = 'boss' or (spawns = 1 and rank in ('elite', 'rare elite') and per_kill >= 0.1
                              and quality in ('UNCOMMON', 'RARE', 'EPIC', 'LEGENDARY'))
    """)
    for path in (mobs_out, drops_out):
        tmp = path.with_suffix(".tmp.parquet")
        con.execute(f"""copy (select t.*, b.creature_id is not null as is_boss from '{path}' t
                             left join bosses b using (map_id, creature_id)) to '{tmp}' (format parquet)""")
        tmp.replace(path)
    n_maps, n_mobs = con.execute(f"select count(distinct map_id), count(*) from '{mobs_out}'").fetchone()
    print(f"dungeons: {n_maps} dungeons and raids, {n_mobs} creatures, {len(drops)} creature drops")
    return mobs_out, drops_out
