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

It also reads what each world event's quests ask for (event_items.parquet): the
quests an event lists (game_event_quest) and those its NPCs take (game_event_creature
-> creature -> creature_involvedrelation), with each quest's required items
(quest_template), and, for a required item someone crafts, that recipe's reagents
(the event moves them too). Events map to the client's holiday ids; the Faire's two
locations have their own ids in the dump and are matched by name.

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
TABLES = ("npc_trainer", "npc_trainer_template", "npc_vendor", "npc_vendor_template", "creature_template",
          "game_event", "game_event_creature", "game_event_quest", "creature", "creature_involvedrelation", "quest_template")
# Columns kept from the wide tables (the rest are never read).
KEEP = {"creature": ["guid", "id"],
        "quest_template": ["entry", "Title"] + [f"ReqItemId{i}" for i in range(1, 5)] + [f"ReqItemCount{i}" for i in range(1, 5)]}


def classic_db(dest: pathlib.Path) -> pathlib.Path:
    """The pinned CMaNGOS classic-db dump, downloaded once into dest/cmangos."""
    raw = dest / "cmangos"
    raw.mkdir(parents=True, exist_ok=True)
    return _get(CLASSIC_DB_URL, raw / f"classic-db-{CLASSIC_DB_SHA[:12]}.sql.gz")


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


def read_dump(path: pathlib.Path, tables=None) -> dict:
    """The rows and column names of the tables we read, from the gzipped dump."""
    tables = tables or TABLES
    cols = {t: [] for t in tables}
    data = {t: [] for t in tables}
    current = None
    with gzip.open(path, "rt", encoding="utf-8", errors="replace") as f:
        for line in f:
            if line.startswith("CREATE TABLE `"):
                name = line.split("`")[1]
                current = name if name in tables else None
                continue
            if current and line.startswith("  `"):
                cols[current].append(line.split("`")[1])
                continue
            if line.startswith("INSERT INTO `"):
                name = line.split("`")[1]
                if name in tables:
                    data[name].extend(_rows(line[line.index(" VALUES ") + 8:]))
    return {t: [dict(zip(cols[t], r)) for r in data[t]] for t in tables}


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
        if t in KEEP:
            rows = [{k: r.get(k) for k in KEEP[t]} for r in rows]
        tmp = raw / f"{t}.json"
        tmp.write_text(json.dumps(rows))
        con.execute(f"create table {t} as select * from read_json_auto('{tmp}', maximum_object_size=1000000000)")
        tmp.unlink()
    # Every creature, and every item each sells, directly and through its vendor template.
    con.execute("""create view creatures as
      select cast(Entry as bigint) as entry, Name as name, cast(TrainerTemplateId as bigint) as ttpl,
             cast(VendorTemplateId as bigint) as vtpl from creature_template""")
    con.execute("""create view sells as
      select cast(v.entry as bigint) npc, cast(v.item as bigint) item, cast(v.maxcount as integer) maxcount from npc_vendor v
      union all
      select c.entry, cast(v.item as bigint), cast(v.maxcount as integer)
      from creatures c join npc_vendor_template v on cast(v.entry as bigint) = c.vtpl where c.vtpl > 0""")
    out = dest / "recipe_sources.parquet"
    con.execute(f"""
      copy (
        with trains as (   -- every creature's trainer rows, direct and through its template
          select cast(t.entry as bigint) npc, cast(t.spell as bigint) spell, cast(t.spellcost as bigint) fee,
                 cast(t.reqskillvalue as integer) req from npc_trainer t
          union all
          select c.entry, cast(t.spell as bigint), cast(t.spellcost as bigint), cast(t.reqskillvalue as integer)
          from creatures c join npc_trainer_template t on cast(t.entry as bigint) = c.ttpl where c.ttpl > 0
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
    event_items(con, dest)
    rank_fees(con, dest)
    vendor_items(con, dest, wago_dir)
    return out


def vendor_items(con, dest: pathlib.Path, wago_dir: pathlib.Path) -> pathlib.Path:
    """Every item a vendor sells, at Forever's price for one unit (BuyPrice for a
    VendorStackCount stack, from Forever's ItemSparse), and whether every vendor's stock of
    it is limited. Nobody pays more on the auction house than a vendor asks for an item
    vendors sell without limit, so the data app caps a selling price there. Only vendors
    in CMaNGOS's Classic data: one that is new in Forever is not here."""
    out = dest / "vendor_items.parquet"
    con.execute(f"""
      copy (
        select v.item as item_id,
               cast(min(cast(s.BuyPrice as double) / greatest(cast(s.VendorStackCount as integer), 1)) as double) as vendor_unit_price,
               cast(count(distinct v.npc) as integer) as vendor_count,
               bool_and(v.maxcount > 0) as limited
        from sells v
        join read_csv('{wago_dir / 'ItemSparse.csv'}', header=true) s on s.ID = v.item
        where cast(s.BuyPrice as bigint) > 0
        group by 1
      ) to '{out}' (format parquet)
    """)
    return out


RANKS = {"Apprentice": (1, 75), "Journeyman": (2, 150), "Expert": (3, 225), "Artisan": (4, 300)}
PROFESSIONS = ("Alchemy", "Blacksmithing", "Cooking", "Enchanting", "Engineering", "First Aid", "Leatherworking",
               "Tailoring", "Mining", "Herbalism", "Skinning", "Fishing")


def rank_fees(con, dest: pathlib.Path) -> pathlib.Path:
    """What a trainer charges for each profession rank (Apprentice, Journeyman, Expert,
    Artisan), the skill and character level it needs, and the cap it raises the skill
    to. A trainer's row names a teaching spell ("Journeyman Tailor") that teaches the
    rank spell, whose name is the profession and subtext the rank (Classic Era's
    SpellName and Spell tables). Ranks no trainer teaches (a book or quest) are absent.
    con holds the dump's npc_trainer, npc_trainer_template and creature_template."""
    raw = dest / "cmangos"
    effect = _get(WAGO_ERA.format(table="SpellEffect"), raw / "era_SpellEffect.csv")
    names = _get(WAGO_ERA.format(table="SpellName"), raw / "era_SpellName.csv")
    spells = _get(WAGO_ERA.format(table="Spell"), raw / "era_Spell.csv")
    out = dest / "profession_ranks.parquet"
    ranks = ", ".join(f"('{k}', {o}, {cap})" for k, (o, cap) in RANKS.items())
    profs = ", ".join(f"'{p}'" for p in PROFESSIONS)
    con.execute(f"""
      copy (
        with trains as (
          select cast(spell as bigint) spell, cast(spellcost as bigint) fee, cast(reqskillvalue as integer) req,
                 cast(reqlevel as integer) lvl from npc_trainer
          union all
          select cast(t.spell as bigint), cast(t.spellcost as bigint), cast(t.reqskillvalue as integer), cast(t.reqlevel as integer)
          from creature_template c join npc_trainer_template t on cast(t.entry as bigint) = cast(c.TrainerTemplateId as bigint)
          where cast(c.TrainerTemplateId as bigint) > 0
        ),
        r(rank_name, rank_order, max_skill) as (values {ranks})
        select cast(n.Name_lang as varchar) profession, cast(s.NameSubtext_lang as varchar) rank_name,
               cast(any_value(r.rank_order) as integer) rank_order, cast(any_value(r.max_skill) as integer) max_skill,
               cast(min(t.req) as integer) required_skill, cast(max(t.lvl) as integer) required_level,
               cast(min(t.fee) as bigint) trainer_fee, cast(count(*) as integer) trainer_count
        from trains t
        left join read_csv('{effect}', header=true) e on e.SpellID = t.spell and e.Effect = 36
        join read_csv('{names}', header=true) n on n.ID = coalesce(e.EffectTriggerSpell, t.spell)
        join read_csv('{spells}', header=true) s on s.ID = coalesce(e.EffectTriggerSpell, t.spell)
        join r on r.rank_name = s.NameSubtext_lang
        where n.Name_lang in ({profs})
        group by 1, 2
        order by 1, 3
      ) to '{out}' (format parquet)
    """)
    n = con.execute(f"select count(*) from '{out}'").fetchone()[0]
    print(f"profession ranks: {n} rows")
    return out


def event_items(con, dest: pathlib.Path) -> pathlib.Path:
    """What each world event's quests ask for, and the reagents of the crafted ones.
    con holds the dump's tables; dest holds recipes.parquet and recipe_reagents.parquet."""
    out = dest / "event_items.parquet"
    con.execute(f"""
      copy (
        with ev as (
          select cast(entry as int) as event,
                 case when description like 'Darkmoon Faire (Elwynn%' then 263
                      when description like 'Darkmoon Faire (Mulgore%' then 264
                      else cast(holiday as int) end as holiday_id
          from game_event
        ),
        eq as (
          select cast(event as int) as event, cast(quest as bigint) as quest from game_event_quest
          union
          select cast(g.event as int), cast(r.quest as bigint) from game_event_creature g
          join creature c on cast(c.guid as bigint) = cast(g.guid as bigint)
          join creature_involvedrelation r on cast(r.id as bigint) = cast(c.id as bigint)
          where cast(g.event as int) > 0
        ),
        req as (
          select cast(entry as bigint) as quest, Title as title,
                 unnest([ReqItemId1, ReqItemId2, ReqItemId3, ReqItemId4]) as item,
                 unnest([ReqItemCount1, ReqItemCount2, ReqItemCount3, ReqItemCount4]) as n
          from quest_template
        ),
        turn_in as (
          select distinct ev.holiday_id, req.title as quest, cast(req.item as bigint) as item_id, cast(req.n as integer) as qty
          from eq join ev using (event) join req using (quest)
          where ev.holiday_id > 0 and cast(req.item as bigint) > 0
        )
        select holiday_id, quest, item_id, qty, 'turn-in' as role, cast(null as bigint) as via_item_id from turn_in
        union all
        select distinct t.holiday_id, t.quest, rr.reagent_item_id, cast(ceil(rr.quantity * t.qty / coalesce(r.quantity_made, 1)) as integer),
               'reagent', t.item_id
        from turn_in t
        join '{dest / 'recipes.parquet'}' r on r.product_item_id = t.item_id
        join '{dest / 'recipe_reagents.parquet'}' rr using (recipe_id)
      ) to '{out}' (format parquet)
    """)
    n, h = con.execute(f"select count(*), count(distinct holiday_id) from '{out}'").fetchone()
    print(f"event items: {n} rows for {h} events")
    return out
