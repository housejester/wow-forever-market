"""Snapshot every WoW: Forever auction house from Blizzard's Battle.net API.

take_snapshot() writes one parquet file for one run: a row per auction house per
item, plus house_id 0 for every house combined and 1000 + ruleset id for each
ruleset's houses combined (houses.csv): lowest, 10th-percentile and median unit
price (weighted by quantity, in copper), quantity and number of listings, from
the full listing set (regular auctions plus commodities). Every row carries
snapshot_at, the run's start truncated to the hour (UTC), so a retried hour has
the same key. With listings_dest it also writes every listing (house, auction id,
item, unit price, quantity, time-left bracket) and data_at, the time Blizzard last
refreshed that house's data (its Last-Modified header), for scripts/sales.py.

fetch_items() writes item names, quality, class and levels from Blizzard's item
API: Forever's namespace first, then Classic Era's for the original items
Forever's lacks (about 40% of those listed on Nov 30, 2026).

Credentials come from BNET_CLIENT_ID and BNET_CLIENT_SECRET in the environment,
or from ~/.config/wow-forever/bnet.env when they are not set. A Battle.net client
is free at https://develop.battle.net/access/clients.

Forever is not in Blizzard's API documentation yet. The namespace is
dynamic-forever-<region>; auction paths are /data/wow/ruleset/{id}/auctions/...,
where the ruleset in the path is ignored and every ruleset lists the same houses.
The houses do not say which ruleset they belong to; houses.csv records which is
which, labeled once on 2026-11-30 by matching each house's lowest buyouts against
TradeSkillMaster's per-ruleset files.

Run: python scripts/bnet.py --out build/snap
"""

import argparse
import base64
import datetime as dt
import email.utils
import json
import os
import pathlib
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import duckdb

UA = "wow-forever-market-data-app/0.2 (+https://github.com/housejester/wow-forever-market)"
REPO = pathlib.Path(__file__).resolve().parent.parent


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
        return self.raw_modified(path, namespace, retries)[0]

    def raw_modified(self, path: str, namespace: str, retries: int = 4):
        """The body and its Last-Modified time (UTC, None if absent)."""
        q = urllib.parse.urlencode({"namespace": namespace, "locale": "en_US"})
        url = f"https://{self.region}.api.blizzard.com{path}?{q}"
        for attempt in range(retries):
            try:
                req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token}", "User-Agent": UA})
                with urllib.request.urlopen(req, timeout=180) as r:
                    lm = r.headers.get("Last-Modified")
                    return r.read(), (email.utils.parsedate_to_datetime(lm).astimezone(dt.timezone.utc) if lm else None)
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

    def modified_since(self, path: str, namespace: str, since: dt.datetime) -> bool:
        """Whether the resource changed after since (If-Modified-Since: a 304 with no body
        when it has not). A 200's body is left unread."""
        q = urllib.parse.urlencode({"namespace": namespace, "locale": "en_US"})
        req = urllib.request.Request(f"https://{self.region}.api.blizzard.com{path}?{q}", headers={
            "Authorization": f"Bearer {self.token}", "User-Agent": UA,
            "If-Modified-Since": email.utils.format_datetime(since.astimezone(dt.timezone.utc), usegmt=True)})
        try:
            with urllib.request.urlopen(req, timeout=60):
                return True
        except urllib.error.HTTPError as e:
            if e.code == 304:
                return False
            raise


# Quantity-weighted percentiles of unit price, per house, for every house combined
# (house_id 0) and for each ruleset's houses combined (1000 + ruleset id, from
# houses.csv): sort an item's listings by unit price and take the first price at
# which the running quantity reaches 10% and 50% of the total.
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
  select cast(house_id as integer) as house_id, cast(item_id as bigint) as item_id,
         cast(min(unit) as bigint) as min_unit,
         cast(min(unit) filter (where cum >= 0.1 * total) as bigint) as p10_unit,
         cast(min(unit) filter (where cum >= 0.5 * total) as bigint) as median_unit,
         cast(any_value(total) as bigint) as quantity,
         cast(count(*) as bigint) as listings
  from w group by house_id, item_id
"""


LISTING_TIME_LEFT = "case a.time_left when 'SHORT' then 0 when 'MEDIUM' then 1 when 'LONG' then 2 when 'VERY_LONG' then 3 end"


def take_snapshot(region: str, dest: pathlib.Path, snapshot_at: dt.datetime, listings_dest: pathlib.Path = None) -> pathlib.Path:
    """Every house's listings, summarized per house and per scope, into dest; with
    listings_dest, every listing too."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    bn = BattleNet(region)
    ns = f"dynamic-forever-{region}"
    rulesets = sorted(r["id"] for r in bn.get("/data/wow/ruleset/index", ns)["rulesets"])
    index = bn.get(f"/data/wow/ruleset/{rulesets[0]}/auctions/index", ns)["auctions"]
    con = duckdb.connect()
    con.execute("""create table raw (house_id integer, auction_id bigint, item_id bigint, unit bigint, qty bigint,
                                      time_left tinyint, data_at timestamptz)""")
    con.execute(f"""
      create table scope_map as
      select house_id, 1000 + ruleset_id as scope_id from read_csv('{REPO / 'houses.csv'}', header=true)
      where house_id between 1 and 999 and ruleset_id is not null
    """)
    # Regular auctions carry a buyout for the whole stack (none for bid-only
    # auctions, which are left out); commodities carry a unit price.
    kinds = {"": "a.buyout / nullif(a.quantity, 0)", "/commodities": "a.unit_price"}
    with tempfile.TemporaryDirectory() as tmp:
        for ah in index:
            before = con.execute("select count(*) from raw").fetchone()[0]
            for kind, unit in kinds.items():
                f = pathlib.Path(tmp) / f"{ah['id']}{kind.replace('/', '-')}.json"
                try:
                    body, modified = bn.raw_modified(f"/data/wow/ruleset/{rulesets[0]}/auctions/{ah['id']}{kind}", ns)
                    f.write_bytes(body)
                except urllib.error.HTTPError as e:
                    print(f"house {ah['id']}{kind}: HTTP {e.code}, skipped")
                    continue
                data_at = f"timestamptz '{modified.isoformat()}'" if modified else "null"
                if json.loads(f.read_bytes()).get("auctions"):
                    con.execute(f"""
                      insert into raw
                      select {ah['id']}, a.id, a.item.id, {unit}, a.quantity, {LISTING_TIME_LEFT}, {data_at}
                      from (select unnest(auctions) as a from read_json('{f}', maximum_object_size=1000000000))
                      where {unit} is not null and a.quantity > 0
                    """)
                f.unlink()
            n = con.execute("select count(*) from raw").fetchone()[0] - before
            print(f"snapshot: house {ah['id']} {ah['name']}: {n} listings")
    con.execute("create view listings as select house_id, item_id, unit, qty from raw")
    if listings_dest:
        listings_dest.parent.mkdir(parents=True, exist_ok=True)
        con.execute(f"""
          copy (select timestamptz '{snapshot_at.isoformat()}' as snapshot_at, house_id, auction_id,
                       any_value(item_id) item_id, any_value(unit) unit, any_value(qty) qty,
                       any_value(time_left) time_left, any_value(data_at) data_at
                from raw group by house_id, auction_id order by house_id, auction_id)
          to '{listings_dest}' (format parquet, compression zstd)
        """)
    con.execute(f"""
      copy (
        select timestamptz '{snapshot_at.isoformat()}' as snapshot_at, '{region}' as region, s.*,
               'Blizzard snapshot' as data_source
        from ({SUMMARY}) s order by house_id, item_id
      ) to '{dest}' (format parquet)
    """)
    rows, items, houses = con.execute(
        f"select count(*), count(distinct item_id), count(distinct house_id) from '{dest}'").fetchone()
    print(f"snapshot {snapshot_at:%Y-%m-%d %H:00} UTC: {rows} rows, {items} items, {houses} houses and scopes")
    return dest


ITEM_COLUMNS = """
  cast(item_id as bigint) as item_id, cast(name as varchar) as name, cast(quality as varchar) as quality,
  cast(item_class as varchar) as item_class, cast(item_subclass as varchar) as item_subclass,
  cast(item_level as bigint) as item_level, cast(required_level as bigint) as required_level,
  cast(vendor_sell_price as bigint) as vendor_sell_price, cast(fetch_status as integer) as fetch_status,
  cast(namespace as varchar) as namespace
"""


def fetch_items(region: str, item_ids, dest: pathlib.Path):
    """Details for the given items (about 10 a second) into dest; None if there are none."""
    item_ids = sorted(item_ids)
    if not item_ids:
        return None
    dest.parent.mkdir(parents=True, exist_ok=True)
    bn = BattleNet(region)
    namespaces = [f"static-forever-{region}", f"static-classic1x-{region}"]
    rows = []
    for i, item_id in enumerate(item_ids, 1):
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
        it = it or {}
        rows.append({
            "item_id": item_id, "name": it.get("name"),
            "quality": (it.get("quality") or {}).get("type"),
            "item_class": (it.get("item_class") or {}).get("name"),
            "item_subclass": (it.get("item_subclass") or {}).get("name"),
            "item_level": it.get("level"), "required_level": it.get("required_level"),
            "vendor_sell_price": it.get("sell_price"), "fetch_status": status, "namespace": used,
        })
        if i % 500 == 0:
            print(f"items: {i}/{len(item_ids)}")
    tmp = dest.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(rows))
    duckdb.connect().execute(f"""
      copy (select {ITEM_COLUMNS} from read_json_auto('{tmp}', maximum_object_size=1000000000))
      to '{dest}' (format parquet)
    """)
    tmp.unlink()
    print(f"items: {len(rows)} fetched, {sum(1 for r in rows if r['name'])} named")
    return dest


def hour_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(minute=0, second=0, microsecond=0)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=pathlib.Path, default=pathlib.Path("build/snap"))
    ap.add_argument("--region", default="us")
    args = ap.parse_args()
    at = hour_now()
    take_snapshot(args.region, args.out / f"market_{at:%Y%m%dT%H}.parquet", at)


if __name__ == "__main__":
    main()
