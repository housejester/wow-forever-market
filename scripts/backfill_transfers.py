"""One-off: likely alt transfers for the sales estimates collected before sales.py
classified them (2026-12-07 to 2026-12-08), into history.sales_transfers.

The hourly sync classifies each Blackwater listing that left against the faction houses'
prices that hour (scripts/sales.py). The earlier rows kept only each hour's totals, so here
a Blackwater item's whole listings that left (gone, less reposted) count as likely transfers
when the cheapest of them was priced more than sales.TRANSFER_MARKUP times the dearer
faction house's 10th percentile in that hour's snapshot; their gold is the hour's gone gold
scaled to those units. Rows get method 'hour totals'. Run once, before the first sync that
loads history.sales_transfers:

  python scripts/backfill_transfers.py [--before 2026-12-08T18:00:00Z]
"""

import argparse
import os
import pathlib

import duckdb

import sales
import sync
from credible import Credible

# Each Blackwater house's two faction houses, from houses.csv.
QUERY = """
run: sales extend {{
  dimension:
    ally_house is pick 111 when house_id = 117 pick 110 when house_id = 116 pick 119 when house_id = 121 pick 123 when house_id = 125 else null
    horde_house is pick 114 when house_id = 117 pick 113 when house_id = 116 pick 120 when house_id = 121 pick 124 when house_id = 125 else null
    snap_hour is data_at.hour
  join_one: a is snapshots on a.item_id = item_id and a.house_id = ally_house and a.snapshot_at = snap_hour
  join_one: z is snapshots on z.item_id = item_id and z.house_id = horde_house and z.snapshot_at = snap_hour
}} -> {{
  where: houses.faction = 'Blackwater' and data_at < @{before} and gone_units > reposted_units
    and a.p10_unit is not null and z.p10_unit is not null
    and gone_min_unit > {markup} * greatest(a.p10_unit, z.p10_unit)
  select: data_at, house_id, item_id
    transfer_units is gone_units - reposted_units
    transfer_copper is round(gone_copper * (gone_units - reposted_units) / gone_units)
    ref_unit is greatest(a.p10_unit, z.p10_unit)
  limit: 500000
}}
"""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--before", default="2026-12-08 18:00:00", help="classify rows before this UTC time")
    ap.add_argument("--out", type=pathlib.Path, default=pathlib.Path("../build/sync/transfers_backfill.parquet"))
    ap.add_argument("--cred", default="cred")
    args = ap.parse_args()
    os.environ.setdefault("CRED_ORG", "jimmeh")
    os.environ.setdefault("CRED_ENV", "wow-forever")
    cred = Credible(cred=args.cred)
    rows = cred.query(sync.PACKAGE, sync.MODEL, QUERY.format(before=args.before, markup=sales.TRANSFER_MARKUP))
    print(f"backfill: {len(rows)} Blackwater items and hours look like alt transfers")
    if not rows:
        return
    args.out.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    con.execute("create table t (data_at timestamptz, house_id integer, item_id bigint, transfer_units bigint, transfer_copper bigint, ref_unit bigint, method varchar)")
    con.executemany("insert into t values (?, ?, ?, ?, ?, ?, 'hour totals')",
                    [(r["data_at"], r["house_id"], r["item_id"], r["transfer_units"], r["transfer_copper"], r["ref_unit"]) for r in rows])
    con.execute(f"copy t to '{args.out}' (format parquet)")
    sync.append(cred, "history.sales_transfers", args.out)


if __name__ == "__main__":
    main()
