"""Estimate what sold in each auction house since the previous snapshot, from the
listings themselves: Blizzard's API shows what is listed, never what sold.

A listing that was in the previous snapshot and is gone now either sold, was
cancelled, or expired. Its time-left bracket rules out expiry when the bracket's
shortest remaining time is longer than the time between the two snapshots:

  bracket     time left        counted when the gap is under
  SHORT       under 30 min     never
  MEDIUM      30 min - 2 h     30 minutes
  LONG        2 - 12 h         2 hours
  VERY_LONG   12 - 48 h        12 hours

So those "eligible" listings that disappear sold or were cancelled. Cancellations
can't be told from sales; a gone listing whose item and quantity reappear under a
new auction id in the same house is counted apart as likely reposted (cancelled
and listed again), so the two can be weighed later. A listing still there with a
smaller quantity sold part of its stack.

The gap is measured per house from Blizzard's own refresh times (Last-Modified),
not from when the sync ran: a house whose data has not refreshed is skipped.

What this misses: anything listed and bought between two snapshots, and anything
bought in its last 30 minutes to 2 hours (SHORT and MEDIUM listings), so it counts
low; and it counts cancellations, so it counts high. These are estimates, being
checked against TradeSkillMaster's sales before the app relies on them.

estimate(prev, cur, dest) writes one row per house per item with any eligible,
gone or partly sold listing, keyed by data_at (this house's refresh time),
house_id and item_id. Prices in copper.

Likely alt transfers. Players hand items to a character on the other faction through
the Blackwater house: one lists it, the other buys it, often at a price well above the
market so nobody else does first. Such a "sale" is no demand. A buyer weighs Blackwater
against their own faction's house, so a price above BOTH faction houses saves no buyer
anything; past a margin for convenience (a hunter restocking arrows in Booty Bay pays a
little more rather than fly home) and drift between houses, it is likely a handoff. So a
whole Blackwater listing that left (gone, not reposted) priced more than TRANSFER_MARKUP
times the dearer of the ruleset's two faction houses' 10th-percentile price that hour is
counted as a likely transfer. Stacks sold in part are left alone (a handoff takes the whole
listing), as are items one faction house does not list (its players may have nowhere else
to buy them). These include cancellations priced that high, which can't be told apart. Those rows (Blackwater houses only, where any) go to a second file beside dest,
<dest>_transfers.parquet, keyed the same way, with method 'listings'; an item neither
faction house lists is not classified. (Rows before 2026-12-08 were estimated once from each
hour's totals instead, method 'hour totals': see scripts/backfill_transfers.py.)
"""

import pathlib

import duckdb

HOUSES = pathlib.Path(__file__).resolve().parent.parent / "houses.csv"
# A whole Blackwater listing that left priced more than this times the dearer faction
# house's 10th percentile is a likely alt transfer: a few percent is drift between houses,
# a little more is convenience; half again over both houses saves no buyer anything.
TRANSFER_MARKUP = 1.5

# Shortest time left, in hours, for each time_left code (0 SHORT .. 3 VERY_LONG).
MIN_LEFT_HOURS = {0: 0.0, 1: 0.5, 2: 2.0, 3: 12.0}


def estimate(prev: pathlib.Path, cur: pathlib.Path, dest: pathlib.Path):
    """Sales estimates between two listing files from bnet.take_snapshot; None when
    there is no previous file or no house refreshed in between."""
    if not prev.exists():
        print("sales: no previous listings, nothing to compare yet")
        return None
    min_left = " ".join(f"when {k} then {v}" for k, v in MIN_LEFT_HOURS.items())
    con = duckdb.connect()
    con.execute(f"create view p as select * from '{prev}'")
    con.execute(f"create view c as select * from '{cur}'")
    con.execute("""
      create table gap as
      select house_id, max(c_at) as data_at, max(p_at) as prev_at,
             date_diff('second', max(p_at), max(c_at)) / 3600.0 as gap_hours
      from (select house_id, max(data_at) c_at, null::timestamptz p_at from c group by 1
            union all select house_id, null, max(data_at) from p group by 1)
      group by 1
    """)
    usable = con.execute("select house_id, gap_hours from gap where gap_hours > 0 and gap_hours < 12 order by 1").fetchall()
    skipped = con.execute("select house_id, gap_hours from gap where not (gap_hours > 0 and gap_hours < 12) or gap_hours is null").fetchall()
    for h, g in skipped:
        print(f"sales: house {h}: gap {g if g is None else round(g, 2)} h, skipped")
    if not usable:
        return None
    con.execute(f"""
      copy (
        with prev as (
          select p.*, g.gap_hours, g.data_at, g.prev_at,
                 (case p.time_left {min_left} end) > g.gap_hours as eligible
          from p join gap g using (house_id)
          where g.gap_hours > 0 and g.gap_hours < 12
        ),
        fresh as (   -- listings new since the previous snapshot
          select c.house_id, c.item_id, c.qty from c anti join p using (house_id, auction_id)
        ),
        fresh_n as (select house_id, item_id, qty, count(*) n from fresh group by all),
        gone as (    -- eligible listings that are no longer there
          select pr.* from prev pr anti join c using (house_id, auction_id) where pr.eligible
        ),
        gone_r as (  -- reposted: the same item and quantity is listed again under a new id
          select g.*, coalesce(f.n, 0) > 0 as reposted
          from gone g left join fresh_n f on f.house_id = g.house_id and f.item_id = g.item_id and f.qty = g.qty
        ),
        partial as ( -- still listed with fewer units: part of the stack sold
          select pr.house_id, pr.item_id, pr.unit, pr.qty - c.qty as sold
          from prev pr join c using (house_id, auction_id) where c.qty < pr.qty
        ),
        e as (select house_id, item_id, count(*) n, sum(qty) units from prev where eligible group by all),
        go as (select house_id, item_id, count(*) n, sum(qty) units, sum(qty * unit) copper, min(unit) min_unit,
                      count(*) filter (where reposted) rn, coalesce(sum(qty) filter (where reposted), 0) ru
               from gone_r group by all),
        pa as (select house_id, item_id, sum(sold) units, sum(sold * unit) copper from partial group by all),
        keys as (select house_id, item_id from e union select house_id, item_id from pa)
        select g.data_at, g.prev_at, cast(round(g.gap_hours * 60) as integer) as gap_minutes,
               cast(k.house_id as integer) as house_id, cast(k.item_id as bigint) as item_id,
               cast(coalesce(e.n, 0) as bigint) as eligible_listings, cast(coalesce(e.units, 0) as bigint) as eligible_units,
               cast(coalesce(go.n, 0) as bigint) as gone_listings, cast(coalesce(go.units, 0) as bigint) as gone_units,
               cast(coalesce(go.copper, 0) as bigint) as gone_copper, cast(go.min_unit as bigint) as gone_min_unit,
               cast(coalesce(go.rn, 0) as bigint) as reposted_listings, cast(coalesce(go.ru, 0) as bigint) as reposted_units,
               cast(coalesce(pa.units, 0) as bigint) as partial_units, cast(coalesce(pa.copper, 0) as bigint) as partial_copper
        from keys k join gap g using (house_id)
        left join e using (house_id, item_id) left join go using (house_id, item_id) left join pa using (house_id, item_id)
        order by house_id, item_id
      ) to '{dest}' (format parquet)
    """)
    n, gone, units = con.execute(f"select count(*), sum(gone_listings), sum(gone_units + partial_units) from '{dest}'").fetchone()
    print(f"sales: {len(usable)} houses compared (gaps {sorted({round(g, 2) for _, g in usable})} h): "
          f"{n} items, {gone} eligible listings gone, {units} units gone or partly sold")
    transfers(con, dest)
    return dest


def transfers(con, dest: pathlib.Path) -> pathlib.Path:
    """Likely alt transfers in each Blackwater house, from the views and gap table estimate()
    set up: whole listings that left priced over TRANSFER_MARKUP times the dearer faction
    house's 10th percentile (quantity-weighted, from the previous snapshot) for the item."""
    out = dest.with_name(dest.stem + "_transfers.parquet")
    con.execute(f"""
      copy (
        with h as (select cast(house_id as integer) house_id, faction, ruleset from read_csv('{HOUSES}', header=true) where house_id between 1 and 999),
        w as (   -- each faction house's quantity-weighted 10th percentile per item, previous snapshot
          select p.house_id, p.item_id, p.unit,
                 sum(p.qty) over (partition by p.house_id, p.item_id order by p.unit rows unbounded preceding) cum,
                 sum(p.qty) over (partition by p.house_id, p.item_id) total
          from p join h using (house_id) where h.faction in ('Alliance', 'Horde')
        ),
        ref as (   -- the dearer of the two faction houses, only when both list the item
          select h.ruleset, w.item_id, max(w.p10) ref_unit
          from (select house_id, item_id, min(unit) filter (where cum >= 0.1 * total) p10 from w group by all) w join h using (house_id)
          group by all having count(distinct h.faction) = 2
        ),
        bw as (select house_id, ruleset from h where faction = 'Blackwater'),
        usable as (select * from gap where gap_hours > 0 and gap_hours < 12),
        left_bw as (   -- whole Blackwater listings that left: gone (eligible) and not reposted
          select pr.house_id, pr.item_id, pr.unit, pr.qty units
          from p pr join usable g using (house_id) join bw using (house_id)
          where (case pr.time_left when 0 then 0.0 when 1 then 0.5 when 2 then 2.0 when 3 then 12.0 end) > g.gap_hours
            and not exists (select 1 from c where c.house_id = pr.house_id and c.auction_id = pr.auction_id)
            and not exists (select 1 from c where c.house_id = pr.house_id and c.item_id = pr.item_id and c.qty = pr.qty
                            and not exists (select 1 from p p2 where p2.house_id = c.house_id and p2.auction_id = c.auction_id))
        )
        select g.data_at, cast(l.house_id as integer) house_id, cast(l.item_id as bigint) item_id,
               cast(sum(l.units) as bigint) transfer_units, cast(sum(l.units * l.unit) as bigint) transfer_copper,
               cast(min(r.ref_unit) as bigint) ref_unit, 'listings' as method
        from left_bw l join bw using (house_id) join ref r on r.ruleset = bw.ruleset and r.item_id = l.item_id
        join gap g using (house_id)
        where l.unit > {TRANSFER_MARKUP} * r.ref_unit
        group by all order by 2, 3
      ) to '{out}' (format parquet)
    """)
    n, units = con.execute(f"select count(*), coalesce(sum(transfer_units), 0) from '{out}'").fetchone()
    print(f"sales: {n} Blackwater items with likely alt transfers, {units} units")
    return out
