"""Forever's dungeon loot as players see it, from Efficient Games' EG Link data:
https://github.com/JIVESCORP/eg-link-output-wowf, "Data from Efficient Games
(https://efficient.games), licensed under CC BY 4.0." Changed here: every wowf build's
counts are added together, and the counts become drops per kill as below.

EG Link players record each loot window: per creature (npc:<id>, with |quest and |group
variants), the loot windows opened, each item's drops, and the kills (deaths, empty
corpses, unknown). Dungeon bosses also get their need/greed rolls from the loot history
(rolls[encounter:<id>|threshold:<quality>]: kills, unconfirmed kills, items' drops),
which a group's corpse misses when another member looted first.

Per creature, summed over every build and key (skinning and pick pocket left out):
  chance = drops / windows x the share of looted corpses with loot (from the solo keys,
           when at least 10 corpses were looked at, else 1): items per kill, as EG Link
           works it out per key
  kills  = deaths seen
For a boss, an item at or above a roll threshold takes its rolled chance instead,
drops / (kills + unconfirmed) over the thresholds at or under its quality, when at least
3 such kills were seen. Quest items are left out. Gold per kill is copper / copperWindows
(money from solo windows). A creature's dungeon is the instance it was looted in, or its
boss encounter's map.

forever_loot(dest, wago_dir) writes
  forever_mobs.parquet    map_id, dungeon, npc_id, creature_name, is_boss, encounter_id,
                          kills, gold_per_kill (copper)
  forever_drops.parquet   map_id, dungeon, npc_id, creature_name, is_boss, item_id,
                          item_name, quality, binding, sell_price, chance (per kill), kills
                          (behind that chance), drops, basis ('corpse' or 'roll')
Every dungeon and raid (instance types 1 and 2 in Forever's Map table), Classic's too.
An item's name, quality, binding and vendor price come from Forever's ItemSparse, else Classic
Era's; one Forever added that neither has yet is asked of Blizzard's item API (static-forever
namespace), else named from EG Link's item_hotfixes.
"""

import collections
import csv
import json
import pathlib
import shutil
import urllib.request

import duckdb

import bnet
import recipe_sources as rs

REPO = "JIVESCORP/eg-link-output-wowf"
RAW = f"https://raw.githubusercontent.com/{REPO}/main/data"
UA = {"User-Agent": "wow-forever-market"}
BINDING = {0: "none", 1: "on pickup", 2: "on equip", 3: "on use", 4: "quest"}
QUALITY = {0: "POOR", 1: "COMMON", 2: "UNCOMMON", 3: "RARE", 4: "EPIC", 5: "LEGENDARY", 6: "ARTIFACT", 7: "HEIRLOOM"}
MIN_LOOKED = 10      # corpses looked at before the empty-corpse share is trusted
MIN_ROLL_KILLS = 3   # roll kills before a boss item's rolled chance is used


def _get(url: str, dest: pathlib.Path):
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120) as r:
            dest.write_bytes(r.read())
    return json.loads(dest.read_text())


def _builds(cache: pathlib.Path) -> list:
    idx = _get(f"{RAW}/index.json", cache / "index.json")
    return sorted(idx["products"]["wowf"])


def forever_loot(dest: pathlib.Path, wago_dir: pathlib.Path):
    cache = dest / "eglink"
    shutil.rmtree(cache, ignore_errors=True)   # every build's files grow as players contribute
    builds = _builds(cache)
    windows = collections.Counter(); drops = collections.Counter(); quest_items = set()
    looked = collections.Counter(); with_loot = collections.Counter(); deaths = collections.Counter()
    copper = collections.Counter(); copper_windows = collections.Counter()
    npc_map = {}
    roll_drops = collections.Counter()               # (encounter, threshold, item)
    roll_kills = collections.Counter()               # (encounter, threshold)
    enc_info = {}; names = {}; item_names = {}
    for b in builds:
        base = f"{RAW}/wowf/{b}"
        try:
            loot = _get(f"{base}/loot.json", cache / b / "loot.json")
        except Exception as e:  # a build without loot
            print(f"forever_loot: {b}: no loot ({str(e)[:80]})")
            continue
        for key, src in loot.get("sources", {}).items():
            if not key.startswith("npc:") or "|spell:" in key:
                continue
            npc = int(key.split("|")[0][4:])
            windows[npc] += src.get("windows", 0)
            for iid, it in src.get("items", {}).items():
                if it.get("quest"):
                    quest_items.add(int(iid)); continue
                drops[(npc, int(iid))] += it.get("drops", 0)
            if "|group" not in key:
                copper[npc] += src.get("copper", 0); copper_windows[npc] += src.get("copperWindows", 0)
            for pos in src.get("positions", []):
                if pos.get("instance") is not None:
                    npc_map.setdefault(npc, collections.Counter())[int(pos["instance"])] += 1
        for key, k in loot.get("kills", {}).items():
            if not key.startswith("npc:"):
                continue
            npc = int(key.split("|")[0][4:])
            deaths[npc] += k.get("deaths", 0)
            if "|group" not in key:
                d, e, u = k.get("deaths", 0), k.get("empty", 0), k.get("unknown", 0)
                looked[npc] += d - u; with_loot[npc] += d - e - u
        for key, r in loot.get("rolls", {}).items():
            enc, thr = key.split("|")
            enc, thr = int(enc.split(":")[1]), int(thr.split(":")[1])
            roll_kills[(enc, thr)] += r.get("kills", 0) + r.get("unconfirmed", 0)
            for iid, it in r.get("items", {}).items():
                roll_drops[(enc, thr, int(iid))] += it.get("drops", 0)
        for name, target in (("encounters", "encounters"), ("creatures", "creatures"), ("item_hotfixes.enUS", "items")):
            try:
                data = _get(f"{base}/{name}.json", cache / b / f"{name}.json").get(target, {})
            except Exception:
                continue
            for k, v in data.items():
                if target == "encounters":
                    enc_info[int(k)] = v
                elif target == "creatures":
                    n = v.get("name") or (v.get("combatLog") or {}).get("name")
                    if n:
                        names[int(k)] = n
                elif v.get("status") == "valid" and v.get("name"):
                    item_names[int(k)] = v["name"]
    # Bosses: each encounter's creatures and map
    boss_of = {}
    for eid, e in enc_info.items():
        for npc in e.get("bosses") or []:
            boss_of[int(npc)] = (eid, e.get("map"), e.get("name"))
    maps = rs._get(rs.WAGO_ERA.replace("wow_classic_era", "wowf").format(table="Map"), wago_dir / "Map.csv")
    era_items = rs._get(rs.WAGO_ERA.format(table="ItemSparse"), wago_dir / "era_ItemSparse.csv")
    forever_items = rs._get(rs.WAGO_ERA.replace("wow_classic_era", "wowf").format(table="ItemSparse"), wago_dir / "ItemSparse.csv")
    instance = {}
    with open(maps, newline="") as f:
        for r in csv.DictReader(f):
            if r.get("InstanceType") in ("1", "2"):
                instance[int(r["ID"])] = r["MapName_lang"]
    def where(npc):
        if npc in boss_of and boss_of[npc][1] in instance:
            return boss_of[npc][1]
        seen = npc_map.get(npc)
        if seen:
            m = seen.most_common(1)[0][0]
            return m if m in instance else None
        return None
    mobs, rows = [], []
    for npc in set(windows) | set(deaths):
        m = where(npc)
        if m is None:
            continue
        share = with_loot[npc] / looked[npc] if looked[npc] >= MIN_LOOKED else 1.0
        enc = boss_of.get(npc, (None,))[0]
        name = names.get(npc) or (boss_of[npc][2] if npc in boss_of else f"Creature {npc}")
        mobs.append((m, instance[m], npc, name, npc in boss_of, enc, deaths[npc],
                     copper[npc] / copper_windows[npc] * share if copper_windows[npc] else 0.0))
        for (n2, iid), d in drops.items():
            if n2 != npc or iid in quest_items or windows[npc] == 0:
                continue
            # kills behind it: deaths seen, or the loot windows opened when no death was counted
            rows.append([m, instance[m], npc, name, npc in boss_of, iid, d / windows[npc] * share, max(deaths[npc], windows[npc]), d, "corpse"])
    # Rolled items: a boss item seen in rolls takes the rolled chance when enough kills back it
    con = duckdb.connect()
    con.execute(f"""create table q as select cast(ID as bigint) as id, Display_lang as name, cast(OverallQualityID as integer) quality,
                    cast(Bonding as integer) bonding, cast(SellPrice as bigint) sell_price, pref from (
                      select ID, Display_lang, OverallQualityID, Bonding, SellPrice, 0 pref from read_csv('{forever_items}', header=true, all_varchar=true)
                      union all select ID, Display_lang, OverallQualityID, Bonding, SellPrice, 1 from read_csv('{era_items}', header=true, all_varchar=true))
                    qualify row_number() over (partition by ID order by pref) = 1""")
    quality = dict(con.execute("select id, quality from q").fetchall())
    by_boss_item = {(r[2], r[5]): r for r in rows}
    for npc, (enc, m, ename) in boss_of.items():
        if m not in instance:
            continue
        items = {iid for (e2, t, iid) in roll_drops if e2 == enc}
        for iid in items:
            qual = quality.get(iid, 2)
            kills = sum(v for (e2, t), v in roll_kills.items() if e2 == enc and t <= qual)
            d = sum(v for (e2, t, i2), v in roll_drops.items() if e2 == enc and t <= qual and i2 == iid)
            if kills < MIN_ROLL_KILLS:
                continue
            name = names.get(npc) or ename
            r = by_boss_item.get((npc, iid))
            if r is None:
                r = [m, instance[m], npc, name, True, iid, 0.0, kills, 0, "roll"]
                rows.append(r); by_boss_item[(npc, iid)] = r
            r[6], r[7], r[8], r[9] = d / kills, kills, d, "roll"
    mobs_out, drops_out = dest / "forever_mobs.parquet", dest / "forever_drops.parquet"
    con.execute("create table m (map_id integer, dungeon varchar, npc_id bigint, creature_name varchar, is_boss boolean, encounter_id bigint, kills bigint, gold_per_kill double)")
    con.executemany("insert into m values (?, ?, ?, ?, ?, ?, ?, ?)", mobs)
    con.execute(f"copy (select * from m order by map_id, npc_id) to '{mobs_out}' (format parquet)")
    con.execute("create table d (map_id integer, dungeon varchar, npc_id bigint, creature_name varchar, is_boss boolean, item_id bigint, chance double, kills bigint, drops bigint, basis varchar)")
    con.executemany("insert into d values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    con.execute("create table hn (id bigint, name varchar)")
    con.executemany("insert into hn values (?, ?)", list(item_names.items()))
    # Items Forever added that neither client table has: Blizzard's item API
    missing = [r[0] for r in con.execute("select distinct item_id from d anti join q on q.id = d.item_id").fetchall()]
    api = []
    if missing:
        try:
            bn = bnet.BattleNet("us")
            for iid in missing:
                for ns in ("static-forever-us", "static-classic1x-us"):
                    try:
                        it = bn.get(f"/data/wow/item/{iid}", ns)
                    except Exception:
                        continue
                    bind = ((it.get("preview_item") or {}).get("binding") or {}).get("type")
                    api.append((iid, it.get("name"), (it.get("quality") or {}).get("type"),
                                {"ON_ACQUIRE": "on pickup", "ON_EQUIP": "on equip", "ON_USE": "on use", "QUEST": "quest"}.get(bind, "none"),
                                it.get("sell_price")))
                    break
        except Exception as e:   # no API credentials: names from item_hotfixes only
            print(f"forever_loot: item API skipped ({str(e)[:80]})")
        print(f"forever_loot: {len(api)} of {len(missing)} items not in the client tables found in Blizzard's item API")
    con.execute("create table ia (id bigint, name varchar, quality varchar, binding varchar, sell_price bigint)")
    if api:
        con.executemany("insert into ia values (?, ?, ?, ?, ?)", api)
    con.execute(f"""copy (
        select d.*, coalesce(q.name, ia.name, hn.name, 'Item ' || d.item_id) item_name,
               coalesce(case q.quality {" ".join(f"when {k} then '{v}'" for k, v in QUALITY.items())} end, ia.quality) quality,
               coalesce(case q.bonding {" ".join(f"when {k} then '{v}'" for k, v in BINDING.items())} end, ia.binding) binding,
               coalesce(q.sell_price, ia.sell_price) sell_price
        from d left join q on q.id = d.item_id left join ia on ia.id = d.item_id left join hn on hn.id = d.item_id
        where d.chance > 0 order by map_id, npc_id, item_id
      ) to '{drops_out}' (format parquet)""")
    n_maps, n_mobs, n_drops = con.execute(f"select count(distinct map_id), count(*), (select count(*) from '{drops_out}') from '{mobs_out}'").fetchone()
    print(f"forever_loot: {len(builds)} builds, {n_maps} dungeons and raids, {n_mobs} creatures, {n_drops} creature drops")
    return mobs_out, drops_out
