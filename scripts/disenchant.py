"""What an item disenchants into, from Classic Era's disenchant tables (CMaNGOS classic-db, the
same pinned dump scripts/recipe_sources.py reads; GPL-3.0, facts only reach the database).

disenchant(dest) writes two files into dest:

  item_disenchant.parquet       item_id, disenchant_id, quality, item_level: the disenchant
                                table each item uses (items Forever added are not in it)
  disenchant_outcomes.parquet   disenchant_id, outcome, probability, item_id, units: every
                                result one disenchant can have, as one row per material in it.
                                An outcome with two materials (essence and a shard) is two rows
                                with the same outcome number and probability; the probabilities
                                of a disenchant_id's outcomes sum to 1.

A disenchant table lists materials in groups. A group rolls exactly one of its entries; entries
whose chance is 0 split what the group's other chances leave. Entries outside a group (group 0)
roll on their own chance. A count is uniform between its minimum and maximum. The odds never
change, so they are worked out here once; the model values each outcome at a house's prices.

Run: python scripts/disenchant.py build/disenchant
"""

import collections
import pathlib
import sys

import duckdb

import recipe_sources


def outcomes(rows):
    """Every result of one disenchant: [(probability, {item_id: units})]."""
    groups = collections.defaultdict(list)
    for r in rows:
        groups[int(r["groupid"])].append(r)
    out = [(1.0, {})]
    for g, members in sorted(groups.items()):
        explicit = sum(float(r["ChanceOrQuestChance"]) for r in members if float(r["ChanceOrQuestChance"]) > 0)
        zeros = [r for r in members if float(r["ChanceOrQuestChance"]) == 0]
        if g:
            options = []
            for r in members:
                chance = (float(r["ChanceOrQuestChance"]) or (100 - explicit) / len(zeros)) / 100
                lo, hi = int(r["mincountOrRef"]), int(r["maxcount"])
                options += [(chance / (hi - lo + 1), int(r["item"]), k) for k in range(lo, hi + 1)]
            rest = 1 - sum(o[0] for o in options)
            if rest > 1e-9:
                options.append((rest, None, 0))
            out = [(p * q, {**got, **({item: got.get(item, 0) + k} if item else {})}) for p, got in out for q, item, k in options]
        else:
            for r in members:
                chance = float(r["ChanceOrQuestChance"]) / 100
                lo, hi = int(r["mincountOrRef"]), int(r["maxcount"])
                item = int(r["item"])
                out = [x for p, got in out for x in
                       [(p * (1 - chance), got)] + [(p * chance / (hi - lo + 1), {**got, item: got.get(item, 0) + k}) for k in range(lo, hi + 1)]]
    # Merge identical results (the same materials and units) into one outcome.
    merged = collections.defaultdict(float)
    for p, got in out:
        merged[tuple(sorted(got.items()))] += p
    return sorted(((p, dict(k)) for k, p in merged.items() if p > 1e-12), key=lambda x: -x[0])


def disenchant(dest: pathlib.Path):
    dest.mkdir(parents=True, exist_ok=True)
    dump = recipe_sources.read_dump(recipe_sources.classic_db(dest), ("disenchant_loot_template", "item_template"))
    by_table = collections.defaultdict(list)
    for r in dump["disenchant_loot_template"]:
        by_table[int(r["entry"])].append(r)
    outcome_rows = []
    for table, rows in sorted(by_table.items()):
        for n, (p, got) in enumerate(outcomes(rows), 1):
            for item, units in sorted(got.items()) or [(None, 0)]:
                outcome_rows.append((table, n, p, item, units))
    item_rows = [(int(r["entry"]), int(r["DisenchantID"]), int(r["Quality"]), int(r["ItemLevel"]))
                 for r in dump["item_template"] if str(r.get("DisenchantID") or "0") not in ("0", "", "None")
                 and int(r["DisenchantID"]) in by_table]
    con = duckdb.connect()
    con.execute("create table o (disenchant_id integer, outcome integer, probability double, item_id bigint, units integer)")
    con.executemany("insert into o values (?, ?, ?, ?, ?)", outcome_rows)
    con.execute("create table i (item_id bigint, disenchant_id integer, quality integer, item_level integer)")
    con.executemany("insert into i values (?, ?, ?, ?)", item_rows)
    items_out, outcomes_out = dest / "item_disenchant.parquet", dest / "disenchant_outcomes.parquet"
    con.execute(f"copy i to '{items_out}' (format parquet)")
    con.execute(f"copy o to '{outcomes_out}' (format parquet)")
    print(f"disenchant: {len(by_table)} tables, {len(outcome_rows)} outcome rows, {len(item_rows)} items")
    return items_out, outcomes_out


if __name__ == "__main__":
    disenchant(pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "build/disenchant"))
