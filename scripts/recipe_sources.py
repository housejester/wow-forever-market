"""Where each recipe is learned, and what learning it costs: trainer fees, vendor-sold
patterns, and patterns found some other way (drops, quests).

The game client's tables (wago.tools) say which item teaches a recipe, but not who
trains it or who sells the item: that is server data. It comes from the CMaNGOS
classic-db dump (GPL-3.0, https://github.com/cmangos/classic-db), Classic Era's
world: npc_trainer and npc_trainer_template (fee and required skill per trainer),
npc_vendor and npc_vendor_template (who sells a pattern, and whether in limited
stock), creature_template (names). Only facts read from it reach the database;
none of the dump is kept in this repository.

A trainer's row names a teaching spell; Classic Era's SpellEffect (LEARN_SPELL)
gives the recipe it teaches. Forever moved many recipes' skill ranges, so a
trainer's required skill moves as far as the recipe's yellow skill moved between
Classic Era's SkillLineAbility and Forever's. Recipes new in Forever are not in
the dump: their source is 'unknown' unless an item teaches them.

sources(recipe_skill, dest) writes recipe_sources.parquet, one row per recipe id:
  trainer_fee, trainer_skill   cheapest fee (copper) and lowest required skill, moved
  trainer_count                trainers that teach it
  pattern_vendor_price         copper, when a vendor sells the recipe's item
  pattern_vendors              up to three vendor names
  pattern_limited              every vendor sells it in limited stock
"""

import gzip
import json
import pathlib
import urllib.request

import duckdb

CLASSIC_DB_SHA = "8f2c469940ebb0834b14a0577e9ba3c06909914f"   # update by hand
CLASSIC_DB_URL = f"https://raw.githubusercontent.com/cmangos/classic-db/{CLASSIC_DB_SHA}/Full_DB/ClassicDB_1_12_1_z2815.sql.gz"
WAGO_ERA = "https://wago.tools/db2/{table}/csv?product=wow_classic_era"
TABLES = ("npc_trainer", "npc_trainer_template", "npc_vendor", "npc_vendor_template", "creature_template")


def _get(url: str, dest: pathlib.Path) -> pathlib.Path:
    if not dest.exists():
        req = urllib.request.Request(url, headers={"User-Agent": "wow-forever-market"})
        with urllib.request.urlopen(req, timeout=600) as r:
            dest.write_bytes(r.read())
    return dest


def _rows(values: str):
    """The tuples of one MySQL dump INSERT's VALUES list, as lists of str or None."""
    row, field, i, n = [], [], 0, len(values)
    in_str = False
    quoted = False
    while i < n:
        ch = values[i]
        if in_str:
            if ch == "\\" and i + 1 < n:
                field.append(values[i + 1]); i += 2; continue
            if ch == "'":
                in_str = False
            else:
                field.append(ch)
        elif ch == "'":
            in_str = quoted = True
        elif ch == "(":
            row, field, quoted = [], [], False
        elif ch in ",)":
            if row is not None:
                text = "".join(field)
                row.append(text if quoted else (None if text == "NULL" else text))
                field, quoted = [], False
                if ch == ")":
                    yield row
                    row = None
        elif row is not None and not ch.isspace():
            field.append(ch)
        i += 1


def read_dump(path: pathlib.Path) -> dict:
    """The rows and column names of the tables we read, from the gzipped dump."""
    cols = {t: [] for t in TABLES}
    data = {t: [] for t in TABLES}
    current = None
    with gzip.open(path, "rt", encoding="utf-8", errors="replace") as f:
        for line in f:
            if line.startswith("CREATE TABLE `"):
                name = line.split("`")[1]
                current = name if name in TABLES else None
                continue
            if current and line.startswith("  `"):
                cols[current].append(line.split("`")[1])
                continue
            if line.startswith("INSERT INTO `"):
                name = line.split("`")[1]
                if name in TABLES:
                    data[name].extend(_rows(line[line.index(" VALUES ") + 8:]))
    return {t: [dict(zip(cols[t], r)) for r in data[t]] for t in TABLES}


def sources(recipe_skill: pathlib.Path, wago_dir: pathlib.Path, dest: pathlib.Path) -> pathlib.Path:
    """recipe_skill: fetch_skill's parquet (recipe ids, Forever thresholds, recipe items).
    wago_dir: Forever's SkillLineAbility and ItemSparse CSVs, from fetch_skill."""
    raw = dest / "cmangos"
    raw.mkdir(parents=True, exist_ok=True)
    dump = read_dump(_get(CLASSIC_DB_URL, raw / f"classic-db-{CLASSIC_DB_SHA[:12]}.sql.gz"))
    era_effect = _get(WAGO_ERA.format(table="SpellEffect"), raw / "era_SpellEffect.csv")
    era_sla = _get(WAGO_ERA.format(table="SkillLineAbility"), raw / "era_SkillLineAbility.csv")
    con = duckdb.connect()
    for t, rows in dump.items():
        tmp = raw / f"{t}.json"
        tmp.write_text(json.dumps(rows))
        con.execute(f"create table {t} as select * from read_json_auto('{tmp}', maximum_object_size=1000000000)")
        tmp.unlink()
    out = dest / "recipe_sources.parquet"
    con.execute(f"""
      copy (
        with creatures as (
          select cast(Entry as bigint) entry, Name name, cast(TrainerTemplateId as bigint) ttpl,
                 cast(VendorTemplateId as bigint) vtpl from creature_template
        ),
        trains as (   -- every creature's trainer rows, direct and through its template
          select cast(t.entry as bigint) npc, cast(t.spell as bigint) spell, cast(t.spellcost as bigint) fee,
                 cast(t.reqskillvalue as integer) req from npc_trainer t
          union all
          select c.entry, cast(t.spell as bigint), cast(t.spellcost as bigint), cast(t.reqskillvalue as integer)
          from creatures c join npc_trainer_template t on cast(t.entry as bigint) = c.ttpl where c.ttpl > 0
        ),
        sells as (
          select cast(v.entry as bigint) npc, cast(v.item as bigint) item, cast(v.maxcount as integer) maxcount from npc_vendor v
          union all
          select c.entry, cast(v.item as bigint), cast(v.maxcount as integer)
          from creatures c join npc_vendor_template v on cast(v.entry as bigint) = c.vtpl where c.vtpl > 0
        ),
        teaches as (  -- a trainer's spell is the recipe, or a spell that teaches it
          select tr.npc, coalesce(e.EffectTriggerSpell, tr.spell) as recipe_spell, tr.fee, tr.req
          from trains tr
          left join read_csv('{era_effect}', header=true) e on e.SpellID = tr.spell and e.Effect = 36
        ),
        fsla as (select ID recipe_id, Spell spell, TrivialSkillLineRankLow yellow from read_csv('{wago_dir / 'SkillLineAbility.csv'}', header=true)),
        esla as (select Spell spell, min(TrivialSkillLineRankLow) yellow from read_csv('{era_sla}', header=true) group by 1),
        trainer as (
          select f.recipe_id, min(t.fee) trainer_fee, count(distinct t.npc) trainer_count,
                 -- moved as far as Forever moved the yellow skill, never past it
                 least(max(f.yellow), greatest(1, min(t.req) + coalesce(max(f.yellow) - max(es.yellow), 0))) trainer_skill
          from teaches t join fsla f on f.spell = t.recipe_spell
          left join esla es on es.spell = t.recipe_spell
          group by 1
        ),
        vendor as (
          select r.recipe_id, min(cast(s.BuyPrice as bigint)) pattern_vendor_price,
                 string_agg(distinct c.name, ', ' order by c.name) filter (where c.name is not null) all_names,
                 bool_and(v.maxcount > 0) pattern_limited
          from '{recipe_skill}' r
          join sells v on v.item = r.recipe_item_id
          left join creatures c on c.entry = v.npc
          left join read_csv('{wago_dir / 'ItemSparse.csv'}', header=true) s on s.ID = r.recipe_item_id
          group by 1
        )
        select r.recipe_id,
               cast(t.trainer_fee as bigint) trainer_fee, cast(t.trainer_skill as integer) trainer_skill,
               cast(t.trainer_count as integer) trainer_count,
               cast(v.pattern_vendor_price as bigint) pattern_vendor_price,
               cast(array_to_string(list_slice(string_split(v.all_names, ', '), 1, 3), ', ') as varchar) pattern_vendors,
               v.pattern_limited
        from '{recipe_skill}' r
        left join trainer t using (recipe_id)
        left join vendor v using (recipe_id)
      ) to '{out}' (format parquet)
    """)
    return out
