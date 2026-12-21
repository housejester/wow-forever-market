"""One run of the market sync: what the workflow does every hour.

Every run first asks Blizzard whether any house's auctions changed since the listings
the previous run kept (a conditional request per house, a 304 with no body when not);
when none did, it skips the snapshot, the sales estimate and the item details, since
the last run already loaded that data (--force snapshots anyway). Otherwise
  1. snapshots every auction house (bnet.take_snapshot), then loads it twice:
     latest_market                 replaced: the current snapshot, for "now" views
     history.market_snapshots      appended (keyed by snapshot_at, house_id, item_id);
                                   the merge may rewrite at most as many rows as the
                                   snapshot has, so a retried hour can rewrite itself
                                   and nothing older
  2. estimates what sold in each house since the previous run, from the listings
     that disappeared (scripts/sales.py), and merges it in:
     history.sales_estimates       keyed by data_at (Blizzard's refresh time for the
                                   house), house_id, item_id
     history.sales_transfers       Blackwater units that left priced well above both
                                   faction houses: likely alt transfers, not sales
     The previous run's listings come from --prev-listings (the workflow carries the
     file between runs in the Actions cache); this run's replace them.
  3. fetches details for items the history.items table does not name yet and merges
     them in (keyed by item_id)

Once a day (the first run after 09:00 UTC that finds today's TSM files not loaded,
or --daily), also
  4. downloads TradeSkillMaster's region and per-ruleset files once (their terms: at
     most once per update) and loads them:
     tsm_latest                    replaced: today's region values and sale signals
     history.tsm_region            appended (keyed by snapshot_date, item_id)
     history.tsm_realm             appended (keyed by snapshot_date, ruleset, faction, item_id)
  5. retries items Blizzard could not find, and reloads houses and events from the repo
  6. re-fetches the recipe catalog when Blizzard's static data changed build (one call
     to check; a few thousand only after a patch), with what each world event's
     quests ask for (event_items), and each dungeon's creatures and loot (dungeon_mobs,
     dungeon_drops)
  7. rebuilds the world event calendar from the game client's (calendar)
  8. reloads Forever's dungeon loot as EG Link players recorded it (forever_mobs,
     forever_drops; scripts/forever_loot.py, Efficient Games' data, CC BY 4.0)
  9. reloads the cooldowns players report where the game client's are wrong (cooldowns, from
     cooldowns.csv) and what each item disenchants into (item_disenchant, disenchant_outcomes;
     scripts/disenchant.py, CMaNGOS classic-db)

Where: CRED_ORG and CRED_ENV (default jimmeh / wow-forever), CRED_CELL (default
staging). Auth: CRED_TOKEN (a group access token), else `cred token`.

Mirror: with CRED_MIRROR_ORG set, every table write also goes to a second
environment (CRED_MIRROR_CELL, CRED_MIRROR_ORG, CRED_MIRROR_ENV, CRED_MIRROR_TOKEN),
the same database name. Reads come from the first only. A mirror write that fails is
reported and never stops the sync; scripts/copy_database.py --since fills the gap.

Local: with --local DIR, the tables go to a local DuckLake instead (scripts/local_lake.py): a
Postgres catalog (FOREVER_CATALOG) and Parquet files in DIR/data, for running the app on a
Publisher of your own with no Credible (LOCAL.md). The daily steps then also compact the lake.

Run: python scripts/sync.py [--daily] [--force] [--out build/sync] [--local DIR]
"""

import argparse
import datetime as dt
import os
import pathlib
import shutil

import duckdb

import bnet
import collect
import disenchant
import dungeons
import events
import forever_loot
import recipes
import sales
import vendor_prices
from credible import Credible
from local_lake import LocalLake

REPO = pathlib.Path(__file__).resolve().parent.parent
DATABASE = "forever"
PACKAGE, MODEL = "wow-forever-market", "wow.malloy"
DAILY_HOUR_UTC = 9   # TSM's region file updates around 08:40 UTC

KEYS = {
    "history.market_snapshots": ["snapshot_at", "house_id", "item_id"],
    "history.items": ["item_id"],
    "history.tsm_region": ["snapshot_date", "item_id"],
    "history.tsm_realm": ["snapshot_date", "ruleset", "faction", "item_id"],
    "history.sales_estimates": ["data_at", "house_id", "item_id"],
    "history.sales_transfers": ["data_at", "house_id", "item_id"],
}


class Mirror:
    """A Credible target whose writes (put_table, load) are repeated on a second one.

    Reads and everything else go to the primary. The mirror's failures are printed
    as GitHub warnings and never raised, so the primary's sync never waits on it.
    """

    def __init__(self, primary: Credible, mirror: Credible):
        self.primary, self.mirror = primary, mirror

    def __getattr__(self, name):
        return getattr(self.primary, name)

    def _also(self, name, args, kwargs):
        try:
            getattr(self.mirror, name)(*args, **kwargs)
        except Exception as e:
            print(f"::warning::mirror {self.mirror.cell}/{self.mirror.org}/{self.mirror.env}: {name} {args[1] if len(args) > 1 else ''} failed ({str(e)[:300]})")

    def put_table(self, *args, **kwargs):
        done = self.primary.put_table(*args, **kwargs)
        self._also("put_table", args, kwargs)
        return done

    def load(self, *args, **kwargs):
        done = self.primary.load(*args, **kwargs)
        self._also("load", args, kwargs)
        return done


def target(cred_cmd: str):
    """The environment to sync, and its mirror when CRED_MIRROR_ORG names one."""
    cred = Credible(cred=cred_cmd)
    if not os.environ.get("CRED_MIRROR_ORG"):
        return cred
    try:
        mirror = Credible(org=os.environ["CRED_MIRROR_ORG"], env=os.environ["CRED_MIRROR_ENV"],
                          cell=os.environ.get("CRED_MIRROR_CELL", "production"), cred=cred_cmd,
                          token=os.environ.get("CRED_MIRROR_TOKEN") or None)
    except Exception as e:
        print(f"::warning::mirror not set up ({str(e)[:300]}); syncing {cred.cell}/{cred.org}/{cred.env} only")
        return cred
    print(f"mirroring writes to {mirror.cell}/{mirror.org}/{mirror.env}")
    return Mirror(cred, mirror)


def rows(path) -> int:
    return duckdb.connect().execute(f"select count(*) from '{path}'").fetchone()[0]


def append(cred: Credible, table: str, path) -> None:
    """Merge a file into a keyed table.

    Each file holds one snapshot hour (or day), so a merge adds it, or rewrites only
    that hour's rows when a run is retried. The API's maxReplacedRows would also cap
    the rows a merge may rewrite at the file's own count, but Publisher 0.18.9 refuses
    the option ("Unknown key 'maxReplacedRows'"); set it here once Publisher takes it.
    """
    cred.put_table(DATABASE, table, key=KEYS[table])
    n = rows(path)
    done = cred.load(DATABASE, table, [path], mode="merge")
    print(f"{table}: merged {n} rows ({done.get('status')})")


def replace(cred: Credible, table: str, path) -> None:
    cred.load(DATABASE, table, [path], mode="replace")
    print(f"{table}: replaced with {rows(path)} rows")


def known_items(cred: Credible):
    """Item ids the history.items table already holds: named ones, and ones Blizzard 404'd."""
    try:
        got = cred.query(PACKAGE, MODEL, "run: items -> { select: item_id, name, fetch_status; limit: 100000 }")
    except RuntimeError as e:
        # Never fall back to fetching every item (over an hour of item calls): skip
        # the step this run; the next run tries again.
        print(f"items: could not read the items table ({str(e)[:160]}); skipping item details this run")
        return None
    named = {r["item_id"] for r in got if r.get("name")}
    missing = {r["item_id"] for r in got if not r.get("name")}
    return named, missing


def unchanged_since(region: str, prev: pathlib.Path):
    """When no house's auctions changed since the previous run's listings, the newest
    refresh time those listings hold (the data the last run loaded); else None. Any
    doubt (no previous listings, a failed check) is None: the run goes ahead."""
    if not prev.exists():
        return None
    try:
        houses = duckdb.connect().execute(
            f"select house_id, max(data_at) from '{prev}' where data_at is not null group by 1 order by 1").fetchall()
        if not houses:
            return None
        bn = bnet.BattleNet(region)
        ns = f"dynamic-forever-{region}"
        ruleset = min(r["id"] for r in bn.get("/data/wow/ruleset/index", ns)["rulesets"])
        for house, at in houses:
            if bn.modified_since(f"/data/wow/ruleset/{ruleset}/auctions/{house}", ns, at):
                return None
        return max(at for _, at in houses)
    except Exception as e:   # a failed check never stops a run
        print(f"snapshot: could not check for new data ({str(e)[:160]}); taking the snapshot")
        return None


def daily_due(cred: Credible, at) -> bool:
    """The once-a-day steps run in the first run after TSM's daily update (about
    08:40 UTC) that finds today's TSM files not loaded yet. Keyed to what is loaded,
    not to one hour, because GitHub's schedule skips hours; still once a day, so
    TSM's files are downloaded once per update."""
    if at.hour < DAILY_HOUR_UTC:
        return False
    try:
        got = cred.query(PACKAGE, MODEL, "run: tsm_history -> { aggregate: latest_day is snapshot_date.max() }")
    except RuntimeError as e:
        print(f"daily: could not read the TSM history ({str(e)[:160]}); skipping the daily steps this run")
        return False
    latest = str((got[0] or {}).get("latest_day") or "")[:10] if got else ""
    return latest < at.date().isoformat()


def refresh_recipes(cred: Credible, region: str, out: pathlib.Path, force: bool = False) -> None:
    """Re-fetch the recipe catalog only when Blizzard's static data changed build.

    One call reads the current build; recipes, reagents, vendor prices and the
    recipe x reagent x house lines the crafting model reads are rebuilt only when
    it differs from the build the recipes table holds, or with force (the first load)."""
    build = recipes.current_build(bnet.BattleNet(region))
    loaded = None
    if not force:
        try:
            got = cred.query(PACKAGE, MODEL, "run: recipes -> { aggregate: loaded_build is build.max() }")
            loaded = (got[0] or {}).get("loaded_build") if got else None
        except RuntimeError as e:
            # A failed read is not a new build: skip, so a passing error never costs
            # the few thousand calls a re-fetch takes. The next daily run tries again.
            print(f"recipes: could not read the loaded build ({str(e)[:160]}); skipping this run")
            return
    if loaded == build:
        print(f"recipes: build {build} already loaded")
        return
    print(f"recipes: build {build} (loaded: {loaded}); fetching the catalog")
    rdir = out / "recipes"
    recipes.fetch_recipes(region, rdir)
    vendor_prices.vendor_prices(region, rdir, rdir)
    lines = rdir / "craft_lines.parquet"
    duckdb.connect().execute(f"""
      copy (
        select r.build, r.recipe_id, r.reagent_item_id, r.reagent_name, r.quantity,
               cast(h.house_id as integer) as house_id
        from '{rdir / 'recipe_reagents.parquet'}' r
        cross join (select house_id from read_csv('{REPO / 'houses.csv'}', header=true)
                    where house_id between 1 and 999) h
      ) to '{lines}' (format parquet)
    """)
    dungeons.dungeons(rdir, rdir / "wago")
    for name in ("recipes", "recipe_reagents", "vendor_reagents", "craft_lines", "event_items", "dungeon_mobs", "dungeon_drops",
                 "profession_ranks", "vendor_items"):
        replace(cred, name, rdir / f"{name}.parquet")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=pathlib.Path, default=pathlib.Path("build/sync"))
    ap.add_argument("--region", default="us")
    ap.add_argument("--daily", action="store_true", help="also run the once-a-day steps now")
    ap.add_argument("--force", action="store_true", help="snapshot even when no house's data changed since the last run")
    ap.add_argument("--cred", default="cred", help="cred CLI command, for `cred token` when CRED_TOKEN is unset")
    ap.add_argument("--local", type=pathlib.Path, default=None,
                    help="write to a local DuckLake in this directory instead of Credible (LOCAL.md)")
    ap.add_argument("--prev-listings", type=pathlib.Path, default=None,
                    help="the previous run's listings, for sales estimates (default: <out>/../listings/prev.parquet)")
    args = ap.parse_args()
    os.environ.setdefault("CRED_ORG", "jimmeh")
    os.environ.setdefault("CRED_ENV", "wow-forever")
    cred = LocalLake(args.local) if args.local else target(args.cred)
    at = bnet.hour_now()
    daily = args.daily or daily_due(cred, at)
    out = args.out
    out.mkdir(parents=True, exist_ok=True)

    prev = args.prev_listings or out.parent / "listings" / "prev.parquet"
    loaded = None if args.force else unchanged_since(args.region, prev)
    if loaded:
        print(f"snapshot: no house changed since {loaded.astimezone(dt.timezone.utc):%Y-%m-%d %H:%M:%S} UTC, the data the last run loaded; "
              "skipping the snapshot (--force to take it anyway)")
    else:
        snapshot(cred, args.region, at, out, prev, daily)

    if daily:
        run_daily(cred, args.region, at, out)
        if isinstance(cred, LocalLake):
            cred.compact()
    print(f"sync {at:%Y-%m-%d %H:00} UTC done{' (no new data)' if loaded else ''}{' (with daily steps)' if daily else ''}")


def snapshot(cred: Credible, region: str, at, out: pathlib.Path, prev: pathlib.Path, daily: bool) -> None:
    listings = out / f"listings_{at:%Y%m%dT%H}.parquet"
    snap = bnet.take_snapshot(region, out / f"market_{at:%Y%m%dT%H}.parquet", at, listings_dest=listings)
    replace(cred, "latest_market", snap)
    append(cred, "history.market_snapshots", snap)

    try:
        est = sales.estimate(prev, listings, out / f"sales_{at:%Y%m%dT%H}.parquet")
        if est:
            append(cred, "history.sales_estimates", est)
            moved = est.with_name(est.stem + "_transfers.parquet")
            if moved.exists() and rows(moved):
                append(cred, "history.sales_transfers", moved)
    except Exception as e:   # an estimate never stops the market sync
        print(f"sales: estimate failed ({str(e)[:300]}); skipped this run")
    prev.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(listings, prev)

    listed = {r[0] for r in duckdb.connect().execute(f"select distinct item_id from '{snap}'").fetchall()}
    known = known_items(cred)
    if known is not None:
        named, missing = known
        todo = listed - named - (set() if daily else missing)
        items = bnet.fetch_items(region, todo, out / f"items_{at:%Y%m%dT%H}.parquet")
        if items:
            append(cred, "history.items", items)


def run_daily(cred: Credible, region: str, at, out: pathlib.Path) -> None:
    day = at.date().isoformat()
    collect.collect_tsm(region, day, out)
    collect.collect_tsm_realms(region, day, out)
    region_file = out / "tsm_region" / f"{day}.parquet"
    realm_file = out / "tsm_realm" / f"{day}.parquet"
    replace(cred, "tsm_latest", region_file)
    append(cred, "history.tsm_region", region_file)
    if realm_file.exists():
        append(cred, "history.tsm_realm", realm_file)
    con = duckdb.connect()
    con.execute(f"copy (select * from read_csv('{REPO / 'houses.csv'}', header=true)) to '{out / 'houses.parquet'}' (format parquet)")
    con.execute(f"""copy (select cast(day as date) as event_date, kind, title, url, cast(items as varchar) as items
                         from read_csv_auto('{REPO / 'events.csv'}', header=true, all_varchar=true)) to '{out / 'events.parquet'}' (format parquet)""")
    con.execute(f"""copy (select recipe_name, cast(cooldown_hours as double) as cooldown_hours, cooldown_group, source
                         from read_csv('{REPO / 'cooldowns.csv'}', header=true, all_varchar=true)) to '{out / 'cooldowns.parquet'}' (format parquet)""")
    replace(cred, "houses", out / "houses.parquet")
    replace(cred, "events", out / "events.parquet")
    replace(cred, "cooldowns", out / "cooldowns.parquet")
    refresh_recipes(cred, region, out)
    replace(cred, "calendar", events.calendar(out / "calendar.parquet", at.date()))
    try:   # Forever's dungeon loot from EG Link players: a day's new kills; never stops a sync
        rdir = out / "recipes"
        (rdir / "wago").mkdir(parents=True, exist_ok=True)
        fm, fd = forever_loot.forever_loot(rdir, rdir / "wago")
        replace(cred, "forever_mobs", fm)
        replace(cred, "forever_drops", fd)
    except Exception as e:
        print(f"forever_loot: skipped ({str(e)[:200]})")
    try:   # disenchant odds: static, rebuilt from the pinned dump (a second); never stops a sync
        items_de, outcomes_de = disenchant.disenchant(out / "disenchant")
        replace(cred, "item_disenchant", items_de)
        replace(cred, "disenchant_outcomes", outcomes_de)
    except Exception as e:
        print(f"disenchant: skipped ({str(e)[:200]})")


if __name__ == "__main__":
    main()
