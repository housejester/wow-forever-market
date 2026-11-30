"""Snapshot every WoW: Forever auction house from Blizzard's Battle.net API.

Writes, for the UTC date of the run (or --date):

  <history>/bnet_market/<date>.parquet  one row per auction house per item, plus
      house_id 0 for every house combined and 1000 + ruleset id for each
      ruleset's houses combined: lowest, 10th-percentile and median unit
      price (weighted by quantity, in copper), quantity and number of listings,
      from the full listing set (regular auctions plus commodities)
  <history>/items/<region>.parquet       item names, quality, class and levels,
      fetched once per new item from Blizzard's item API (Forever's namespace,
      then Classic Era's for original items Forever's lacks) and kept across days

Credentials come from BNET_CLIENT_ID and BNET_CLIENT_SECRET in the environment,
or from ~/.config/wow-forever/bnet.env when they are not set. A Battle.net client
is free at https://develop.battle.net/access/clients.

Forever is not in Blizzard's API documentation yet. The namespace is
dynamic-forever-<region>; auction paths are /data/wow/ruleset/{id}/auctions/...,
where the ruleset in the path is ignored and every ruleset lists the same houses.
The houses do not say which ruleset they belong to; houses.csv records which is
which, labeled once on 2026-11-30 by matching each house's lowest buyouts against
TradeSkillMaster's per-ruleset files.

Run: python scripts/bnet.py --history ../wow-forever-market-data/history
"""

import argparse
import base64
import datetime as dt
import json
import os
import pathlib
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import duckdb

UA = "wow-forever-market-data-app/0.1 (+https://github.com/housejester/wow-forever-market)"


def credentials() -> tuple[str, str]:
    cid, sec = os.environ.get("BNET_CLIENT_ID"), os.environ.get("BNET_CLIENT_SECRET")
    if not (cid and sec):
        f = pathlib.Path.home() / ".config/wow-forever/bnet.env"
        kv = dict(l.strip().split("=", 1) for l in f.read_text().splitlines() if "=" in l and not l.startswith("#"))
        cid, sec = kv["BNET_CLIENT_ID"], kv["BNET_CLIENT_SECRET"]
    return cid.strip().strip('"'), sec.strip().strip('"')


class BattleNet:
    def __init__(self, region: str):
        self.region = region
        cid, sec = credentials()
        req = urllib.request.Request(
            "https://oauth.battle.net/token", data=b"grant_type=client_credentials",
            headers={"Authorization": "Basic " + base64.b64encode(f"{cid}:{sec}".encode()).decode(),
                     "Content-Type": "application/x-www-form-urlencoded", "User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            self.token = json.load(r)["access_token"]

    def raw(self, path: str, namespace: str, retries: int = 4) -> bytes:
        q = urllib.parse.urlencode({"namespace": namespace, "locale": "en_US"})
        url = f"https://{self.region}.api.blizzard.com{path}?{q}"
        for attempt in range(retries):
            try:
                req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token}", "User-Agent": UA})
                with urllib.request.urlopen(req, timeout=180) as r:
                    return r.read()
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    raise
                if e.code == 429 or e.code >= 500:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise
            except urllib.error.URLError:
                time.sleep(2 * (attempt + 1))
        raise RuntimeError(f"giving up on {path}")

    def get(self, path: str, namespace: str):
        return json.loads(self.raw(path, namespace))


def faction(name: str) -> str:
    for f in ("Alliance", "Horde", "Blackwater"):
        if name.startswith(f):
            return f
    return "Unknown"


# Quantity-weighted percentiles of unit price, per house, for every house combined
# (house_id 0) and for each ruleset's houses combined (1000 + ruleset id, from
# houses.csv): sort an item's listings by unit price and take the first
# price at which the running quantity reaches 10% and 50% of the total.
SUMMARY = """
  with w as (
    select house_id, item_id, unit, qty,
           sum(qty) over (partition by house_id, item_id order by unit rows unbounded preceding) as cum,
           sum(qty) over (partition by house_id, item_id) as total
    from (select house_id, item_id, unit, qty from listings
          union all
          select 0, item_id, unit, qty from listings
          union all
          select m.scope_id, item_id, unit, qty from listings join scope_map m using (house_id))
  )
  select house_id, item_id,
         min(unit) as min_unit,
         min(unit) filter (where cum >= 0.1 * total) as p10_unit,
         min(unit) filter (where cum >= 0.5 * total) as median_unit,
         cast(any_value(total) as bigint) as quantity,
         count(*) as listings
  from w group by house_id, item_id
"""


def collect_bnet(region: str, day: str, out: pathlib.Path) -> set[int]:
    dest = out / "bnet_market" / f"{day}.parquet"
    if dest.exists():
        print(f"skip {dest} (exists)")
        return set(r[0] for r in duckdb.connect().execute(f"select distinct item_id from '{dest}'").fetchall())
    dest.parent.mkdir(parents=True, exist_ok=True)
    bn = BattleNet(region)
    ns = f"dynamic-forever-{region}"
    rulesets = sorted(r["id"] for r in bn.get("/data/wow/ruleset/index", ns)["rulesets"])
    index = bn.get(f"/data/wow/ruleset/{rulesets[0]}/auctions/index", ns)["auctions"]
    con = duckdb.connect()
    con.execute("create table listings (house_id integer, item_id bigint, unit bigint, qty bigint)")
    con.execute("create table houses (house_id integer, house_name varchar, faction varchar, scanned_at timestamptz)")
    con.execute("insert into houses values (0, 'All Auction Houses', 'All', now())")
    # Each ruleset's houses combined, keyed 1000 + ruleset id (houses.csv).
    houses_csv = pathlib.Path(__file__).resolve().parent.parent / "houses.csv"
    con.execute(f"""
      create table scope_map as
      select house_id, 1000 + ruleset_id as scope_id from read_csv('{houses_csv}', header=true)
      where house_id between 1 and 999 and ruleset_id is not null
    """)
    con.execute(f"""
      insert into houses
      select house_id, 'All Auction Houses: ' || ruleset, 'All', now()
      from read_csv('{houses_csv}', header=true) where house_id >= 1000
    """)
    # Regular auctions carry a buyout for the whole stack (none for bid-only
    # auctions, which are left out); commodities carry a unit price.
    kinds = {"": "a.buyout / nullif(a.quantity, 0)", "/commodities": "a.unit_price"}
    with tempfile.TemporaryDirectory() as tmp:
        for ah in index:
            before = con.execute("select count(*) from listings").fetchone()[0]
            for kind, unit in kinds.items():
                f = pathlib.Path(tmp) / f"{ah['id']}{kind.replace('/', '-')}.json"
                try:
                    f.write_bytes(bn.raw(f"/data/wow/ruleset/{rulesets[0]}/auctions/{ah['id']}{kind}", ns))
                except urllib.error.HTTPError as e:
                    print(f"house {ah['id']}{kind}: HTTP {e.code}, skipped")
                    continue
                if json.loads(f.read_bytes()).get("auctions"):
                    con.execute(f"""
                      insert into listings
                      select {ah['id']}, a.item.id, {unit}, a.quantity
                      from (select unnest(auctions) as a from read_json('{f}', maximum_object_size=1000000000))
                      where {unit} is not null and a.quantity > 0
                    """)
                f.unlink()
            con.execute("insert into houses values (?, ?, ?, now())", [ah["id"], ah["name"], faction(ah["name"])])
            n = con.execute("select count(*) from listings").fetchone()[0] - before
            print(f"bnet_market {day}: house {ah['id']} {ah['name']}: {n} listings")
    con.execute(f"""
      copy (
        select date '{day}' as snapshot_date, '{region}' as region,
               h.house_id, h.house_name, h.faction, h.scanned_at, s.* exclude (house_id)
        from ({SUMMARY}) s join houses h using (house_id)
        order by h.house_id, s.item_id
      ) to '{dest}' (format parquet)
    """)
    total = con.execute(f"select count(*), count(distinct item_id), count(distinct house_id) from '{dest}'").fetchone()
    print(f"bnet_market {day}: {total[0]} rows, {total[1]} items, {total[2]} houses including the combined one")
    return set(r[0] for r in con.execute(f"select distinct item_id from '{dest}'").fetchall())


def update_items(region: str, item_ids: set[int], out: pathlib.Path) -> None:
    """Fetch details for items not yet in the items file (about 20 a second)."""
    dest = out / "items" / f"{region}.parquet"
    dest.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    known = set()
    if dest.exists():
        # Rows that never resolved are retried each run.
        known = set(r[0] for r in con.execute(f"select item_id from '{dest}' where name is not null").fetchall())
    missing = sorted(item_ids - known)
    print(f"items: {len(known)} known, fetching {len(missing)}")
    if not missing:
        return
    bn = BattleNet(region)
    # Forever's own item namespace lacks many original items (about 40% of those
    # listed on Nov 30, 2026); Classic Era's has them with the same ids.
    namespaces = [f"static-forever-{region}", f"static-classic1x-{region}"]
    rows = []
    for i, item_id in enumerate(missing, 1):
        it, status, used = None, None, None
        for ns in namespaces:
            try:
                it, status, used = bn.get(f"/data/wow/item/{item_id}", ns), 200, ns
                break
            except urllib.error.HTTPError as e:
                status = e.code
                if e.code != 404:
                    break
        time.sleep(0.05)
        if it is None:
            rows.append({"item_id": item_id, "name": None, "fetch_status": status})
            continue
        rows.append({
            "item_id": item_id, "name": it.get("name"),
            "quality": (it.get("quality") or {}).get("type"),
            "item_class": (it.get("item_class") or {}).get("name"),
            "item_subclass": (it.get("item_subclass") or {}).get("name"),
            "item_level": it.get("level"), "required_level": it.get("required_level"),
            "vendor_sell_price": it.get("sell_price"), "fetch_status": status, "namespace": used,
        })
        if i % 500 == 0:
            print(f"items: {i}/{len(missing)}")
    tmp = dest.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(rows))
    new = f"select * from read_json_auto('{tmp}', maximum_object_size=1000000000)"
    fetched = ",".join(str(i) for i in missing)
    if dest.exists():
        con.execute(f"""create table merged as
                        select * from '{dest}' where item_id not in ({fetched})
                        union all by name {new}""")
    else:
        con.execute(f"create table merged as {new}")
    con.execute(f"copy merged to '{dest}' (format parquet)")
    tmp.unlink()
    print(f"items: {con.execute('select count(*), count(name) from merged').fetchone()} (rows, named) in {dest.name}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--history", required=True, type=pathlib.Path)
    ap.add_argument("--region", default="us")
    ap.add_argument("--date", default=dt.datetime.now(dt.timezone.utc).date().isoformat())
    args = ap.parse_args()
    item_ids = collect_bnet(args.region, args.date, args.history)
    update_items(args.region, item_ids, args.history)


if __name__ == "__main__":
    main()
