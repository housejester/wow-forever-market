# wow-forever-market

A Credible data app for the World of Warcraft: Forever auction house, US region:
price history for every listed item, the week's biggest risers and fallers, gold
listed and traded by item class, trades between your faction and Blackwater, and
what to craft now: every recipe's cost and profit in each auction house, and the
cheapest route to level a profession at today's prices.

```
wow.malloy                  the model: latest snapshot, hourly history, items, TSM values, events
public/index.html           the data app (Publisher.query against wow.malloy)
events.csv                  launches, raid openings and patch notes, drawn as markers on charts
houses.csv                  each auction house's faction and ruleset, and the combined scopes
vendor_reagents.csv         reagents a vendor sells (thread, dye, vials, flux, spices), by name
scripts/sync.py             one hourly run: snapshot every house, append it to the database
scripts/bnet.py             the Blizzard snapshot and item details
scripts/collect.py          the day's TradeSkillMaster files
scripts/recipes.py          every profession's recipes and reagents, and the game build they are from
scripts/vendor_prices.py    vendor_reagents.csv to item ids and vendor prices
scripts/recipe_sources.py   who trains each recipe or sells its pattern, and what events' quests ask for (CMaNGOS)
scripts/events.py           the world event calendar, from the game client
scripts/dungeons.py         each dungeon's creatures, gold and loot per run, from CMaNGOS
scripts/disenchant.py       every result a disenchant can have, with its odds, from CMaNGOS
scripts/sales.py            sales estimated from listings that disappear between snapshots
scripts/credible.py         a small client for Credible's table and load API
scripts/backfill.py         one-time Forever AH backfill of daily history (Nov 23-29, 2026)
scripts/migrate_history.py  one-time move of the pre-hourly history into the keyed tables
.github/workflows/hourly-sync.yml   runs sync.py at 54 minutes past every hour
```

## Data

| Source | What | Terms |
|---|---|---|
| [Blizzard Battle.net API](https://develop.battle.net/) | Every listing in all 15 Forever US auction houses, every day (two calls per house, about a minute in all): lowest, 10th-percentile and median unit price weighted by quantity, quantity and listings per house and for all houses combined; item names and classes | Free client from develop.battle.net; Forever's endpoints are not documented yet (namespace `dynamic-forever-us`, `/data/wow/ruleset/{id}/auctions/{houseId}`) |
| [TradeSkillMaster public data](https://tradeskillmaster.com/public-data) | US Forever region file every day: market value, 60-day historical value, and sale signals from TSM users (average sale price, sale rate, sold per day). Plus one file per ruleset (Normal, PvP, Roleplay, Roleplay PvP) and faction | Free, no key; credit "Pricing data from TradeSkillMaster"; download once per update; **no bulk republishing** |
| [Forever AH](https://forever-ah.com/api/) | One-time backfill: daily price history from Nov 23, 2026 for the 200 most-sold items, before our own snapshots began | Free, no key; credit Forever AH; about one request a second |

Because of TradeSkillMaster's terms, the collected history lives in the app's
Credible database, never in this repo. (Before hourly loads it was kept in a
private repo, `housejester/wow-forever-market-data`, which now only archives
Nov 23-30, 2026.)

Blizzard's API does not say which ruleset an auction house belongs to (the ruleset
in the path is ignored). `houses.csv` records it: labeled once on 2026-11-30 by
matching each house's lowest buyouts against TradeSkillMaster's per-ruleset files
(32-74% exact matches for the right house, 4% or less for any other).

The game client's spell tables give some cooldowns Forever does not run: they put the elemental
transmutes at a day and the metal ones at an hour, where on Forever every Alchemy transmute but
Iron to Gold and Mithril to Truesilver shares one 2-day cooldown, and those two have a day each.
`cooldowns.csv` records what players report, and the daily sync loads it (`cooldowns`) over the
client's numbers. Add a line when a cooldown is wrong.

The Ruleset and Faction pickers apply to every tab: a ruleset's houses combined, or,
with a faction, one auction house (the model's `area`: "Normal" or "Normal · Horde").

The app has two looks: Dark (the default, framed like an in-game tooltip) and Light
(parchment), switched in the header and remembered per browser. Money shows as gold, silver
and copper coins. The fonts, Cinzel and Alegreya Sans, are bundled in `public/vendor/fonts`
under the SIL Open Font License (license files beside them).

The data app shows medians and 10th percentiles, never the mean: a few joke
listings at millions of gold make an item's mean meaningless.

## Hourly sync

Every hour, `.github/workflows/hourly-sync.yml` snapshots all 15 auction houses
(about a minute) and loads it into the `forever` database:

| Table | Kind | Written |
|---|---|---|
| `history.market_snapshots` | keyed by `snapshot_at, house_id, item_id`; merged, so appended | every hour, ~97k rows: 12 houses, 4 rulesets and all combined |
| `latest_market` | replaced | every hour: the newest snapshot, for "now" views |
| `history.items` | keyed by `item_id`; merged | new items as they appear |
| `history.tsm_region`, `history.tsm_realm` | keyed by date (and ruleset, faction) and item; merged | once a day: the first run after 09:00 UTC |
| `tsm_latest`, `houses`, `events` | replaced | once a day |
| `recipes`, `recipe_reagents`, `vendor_reagents`, `craft_lines` | replaced | once a day, only when Blizzard's static data changes build (a patch) |

Each merge brings one snapshot hour (or one day of TradeSkillMaster files), keyed
by it, so a retried hour overwrites its own rows and nothing earlier. (The load
API's `maxReplacedRows` would cap that too; Publisher 0.18.9 does not accept it yet.) The history
lives only in the database; the package reads it directly, so new data shows
without publishing a version.

The workflow needs three secrets: `CRED_TOKEN` (a group access token for the
`wow-sync` group in the `jimmeh` staging org, modeler on the `wow-forever`
environment), and `BNET_CLIENT_ID` / `BNET_CLIENT_SECRET` (a Battle.net API client).

## Professions: Earn

The Professions: Earn tab prices every recipe in each auction house: reagents at the
house's 10th-percentile price now, or a vendor's price when that is lower, and
the product at its 10th-percentile price less the auction house cut (5%, or 15%
in Blackwater). Recipes come from Blizzard's profession and recipe API (2,494 at
build 1.60.1); `craft_lines` repeats each recipe's reagents once per house so the
model can look a reagent's price up in the house it is crafted in.

Vendor discounts (the Bartering legacy points and reputation) are set in the page
and saved in the browser; they apply to the reagents bought from a vendor.

Recipes also include crafts made by using a reusable tool rather than a recipe (the
Salt Shaker turns Deeprock Salt into Refined Deeprock Salt on a 3-day cooldown): an
item whose on-use spell creates an item from reagents other than itself, from the
client's ItemEffect, SpellEffect and SpellReagents tables. Each recipe's shopping list
shows where making a reagent yourself beats buying it, and the profit if you do; the
Find box searches every recipe by product or name, profitable or not.

**Where it sells.** With a ruleset picked, each craft sells where it pays most: your house;
Blackwater, under the lower of Blackwater's price and the other faction's, less 15%; or,
with **I have a character on the other side** ticked, the other faction's house less 5%,
handed over in Blackwater at the break-even price (cost ÷ 0.85, whose 15% cut is the
handoff's cost). **Sell: at home only** turns that off. A product not listed at home now
but stocked there at least half of the last week is priced at its usual price, flagged.
"Sold / day" and gold a day use the estimated sales of the house it sells in (the last 7 days
of the hourly sales estimates); TradeSkillMaster's region-wide figure stays in a craft's
detail, which also compares every place it could sell.

## Professions: Level

The Professions: Level tab plans a route up a profession in one auction house at today's
prices. At each skill point it takes the craft with the lowest expected cost per
point: what one craft's reagents cost, divided by the chance of a point, plus a
share of what learning the recipe costs (spread over the points it can cover). A
craft is certain to give a point below its yellow skill; from yellow the chance
falls in a straight line to zero at gray. Three routes:

- **Cheapest** adds a few copper per craft, so near ties go to fewer crafts.
- **Fewest crafts** adds 5 gold per craft, so it keeps to orange and yellow, like
  the guides' standard paths.
- **Sell as you go** chooses on cost after selling: each recipe's products go to
  the auction house up to that house's share of the region's sales
  (TradeSkillMaster's sales a day over 12 houses, for the days set), the rest to a
  vendor. A recipe that sells for more than it costs counts as free, never as a
  reason to make more of it, so the route leans to profitable recipes without
  grinding green ones.

In Cheapest and Fewest crafts, selling what you make only shows as what comes back.
A recipe's learning cost is spread over the points the route uses it for (the plan
is re-run a few times to find them). A recipe with a cooldown (the game's
`SpellCooldowns`; every transmute shares one, via `SpellCategory`) is made once, at
the point where one craft is sure of a skill point and saves the most.

The route also lists each rank to train on the way (Apprentice to Artisan) with the
trainer's fee and the skill and character level it needs (`profession_ranks`, Classic
Era's trainers from CMaNGOS), less the reputation discount set on the Professions: Earn
tab, which also applies to trainer recipe fees. Click a step for its materials, for that
step's crafts or as many as you set.

By default a route uses trainer recipes, patterns vendors sell, and other patterns
only when one is listed on that house's auction house now. Checked on 2026-12-07
against goldcap.gg's cheapest Forever Tailoring route at US PvP Horde (438 crafts,
464g of reagents): Cheapest planned 429 crafts and 398g, Fewest crafts 346 crafts
and 419g, on nearly the same recipes up to 269.

The thresholds, and which pattern or plans item teaches a recipe, come from the
Forever client's own tables, published by [wago.tools](https://wago.tools)
(`SkillLineAbility`, and `ItemEffect`'s learn effects). Who trains a recipe or
sells its pattern is server data the client does not hold: `scripts/recipe_sources.py`
reads it from the [CMaNGOS classic-db](https://github.com/cmangos/classic-db) dump
(GPL-3.0; Classic Era's world, at a pinned commit) when the recipes are refreshed,
and only the facts (fee, required skill, vendor, price, limited stock) reach the
database; none of the dump is kept in this repository. A trainer's required skill
moves as far as Forever moved the recipe's yellow skill. Recipes new in Forever are
not in it, so their source shows as unknown.

Each recipe then has one source: known with the profession, a trainer (with its
fee), a vendor's pattern (with its price), another pattern (drops, quests; with its
auction house price when one is listed) or unknown. The Professions: Earn tab shows it beside
each recipe, outside the profit. The Professions: Level planner uses trainer and vendor
recipes by default, leaves out cooldown recipes, and counts what learning the
route's recipes costs apart from the crafting cost.

The recipe catalog changes only with a patch, so the daily step reads the build
from one call (it is in the links of `/data/wow/profession/index`) and re-fetches
the catalog, a few thousand calls, five wago.tools tables and the classic-db dump,
only when it differs
from the loaded build.

What you make, when it goes to the auction house, sells where it pays most, as on
Professions: Earn: the two tabs share the **Sell** and **I have a character on the other
side** settings, and the **Buy reagents in Blackwater too** one. Sell as you go caps each step
at that many days of the selling house's own estimated sales; a step's detail says where
its product sells.

## Cross-faction

Each ruleset has three auction houses: Alliance, Horde and Blackwater (Booty Bay,
Gadgetzan, Everlook), the only one both factions can use. With your faction picked, the
Cross-faction tab lists two trades through Blackwater:

- **Buy in Blackwater, sell at home**: Blackwater's 10th-percentile price (a buyer pays no
  cut) against your house's, less its 5% cut.
- **Buy at home, list in Blackwater**: your house's price against Blackwater's, less its 15%
  cut, capped at what the other faction pays in its own house: their players buy from
  Blackwater only under that. An item missing from Blackwater but dear on the other side
  is the opening.
- **With an alt or friend on the other side**: buy in one faction's house, hand it over in
  Blackwater (one character lists it, the other buys it straight away), and sell in the
  other faction's house less its 5% cut. The handoff costs Blackwater's 15% cut on the price
  it is listed at: by default the break-even price, what the item cost ÷ 0.85, so a stranger
  buying it first still leaves what was paid. A trade's detail switches to listing at cost
  (cheaper, but a stranger's purchase costs the cut) or any price. Both directions.

Prices count only when at least three units are listed; a trade shows when it clears 1s and
10% of its cost. Buying in Blackwater also needs the item listed there in at least half of
the last week's snapshot hours (`snapshots -> stock`): stock there one hour is no plan. Gold
a day multiplies the profit by what sells a day (`sales -> faction_sales`, the last 7 days
of the hourly sales estimates), capped by what the buying house has listed: your house's
sales for the first trade; for the second, the larger of Blackwater's and the other
faction's, since those are the buyers it is for (an upper bound: only some of them look in
Blackwater). Below the trades, the Alliance against Horde price gaps.

A selling price more than half again over its usual price this week in that house (the
week's average 10th percentile while listed) is flagged as a jump: a market reset, or a few
listings held high, may not hold. **Sell prices: usual when they jump** (the default, shared
with Professions: Earn) uses the usual price for profit and ranking; **as listed now** uses
today's.

Blackwater's sales leave out likely alt transfers. Players pass items to a character on the
other faction through Blackwater, often listed well above the market so nobody else buys
first, and a listing that leaves that way is no demand. A buyer weighs Blackwater against
their own faction's house, so a whole listing that left priced more than half again over
both faction houses' 10th percentile that hour saves no buyer anything: the hourly sync
counts it apart (`history.sales_transfers`, `scripts/sales.py`; the margin covers ordinary
drift between houses and convenience buys, like a hunter restocking arrows in Booty Bay).
Stacks sold in part, items one faction house does not list, and ammunition (hunters buy whole stacks wherever they are) are not judged. The hours
before 2026-12-08 were estimated once from each hour's totals
(`scripts/backfill_transfers.py`). A trade's detail shows the transfers beside the sales.

Professions: Earn and Professions: Level share a **Buy reagents in Blackwater too**
option: each reagent comes from whichever of your house and the ruleset's Blackwater house
is cheaper (the product still sells in your house), and the shopping lists say where. The
model carries both sets of costs (`craft`'s `*_bw` fields, from a join to the ruleset's
Blackwater house).

## Listing deposits

A listing's deposit is a share of the item's vendor sell price for its duration, at least
1 copper; it comes back when the item sells and is lost when the listing expires. The rates
are Classic's until Forever's are checked in game (`DEPOSIT_RATES` in `public/index.html`):
faction houses 5% / 20% / 60% of the vendor price for 2 / 8 / 24 hours, Blackwater 75% / 150%
/ 300%. Each sale estimates its wait W: listed at the 10th percentile, the tenth of the listed
units priced under it plus its own, at the selling house's sales a day. Sales arrive at
random, so a listing of H hours expires with chance e^(-H/W), and relisting until it sells
loses p/(1-p) deposits on average. The listing length with the smallest expected loss is
used (24 hours unless a shorter one loses at least a tenth less), and that expected loss
comes off profit, gold a day and the where-to-sell choice (on Earn, Level and Cross-faction). With no sales seen there is no estimate: the deposit at risk is
shown, not counted. An alt's handoff in Blackwater sells at once, so its deposit comes back.

## Market events and patch notes

`events.csv` holds the dated things that move prices: a launch, a raid opening, patch notes. Add a line
when one happens; the daily sync loads the file into the `events` table, so it shows the next day (or
load it by hand, as `sync.py` does).

```
day,kind,title,url,items
2026-12-08,patch,"Patch notes: Craftsman's Writs give far more reputation, and are no longer daily",,Craftsman's Writ*
```

- `kind`: launch, raid, patch, or another word.
- `title`: what changed, in a line. Quote it when it has a comma.
- `url`: the announcement, when there is one.
- `items`: the items it explains, names separated by `;`, a trailing `*` matching every name that starts
  so. Empty for an event about the whole market, which marks every item's chart; one with items marks
  only theirs, and a riser or faller among them shows the event under its name for a week.

To find them, `python scripts/blue_posts.py --since 2026-12-01` prints Blizzard's own posts in the WoW: Forever
forum boards since a date (Community Manager and Blizzard News accounts; MVPs and the Community Council are
players and left out), each with its link and the lines that name items, professions or the economy marked.
Most are the running "WoW: Forever Hotfixes" thread. Check a candidate against the market (does its price or
listing count move from that day?) before adding it.

## World events

The Events tab lists what is on and what is coming in the
next 60 days, and for each event the items its quests ask for, and the reagents of
the crafted ones, at the current scope's prices with their change over the week.
Event starts are marked on the item charts.

- `calendar` comes from the game client's own calendar (`Holidays`, `HolidayNames`,
  `HolidayDescriptions` on wago.tools; `scripts/events.py`), rebuilt daily: every
  occurrence from a year back to three ahead, in realm time. The Darkmoon Faire
  alternates between Elwynn Forest and Mulgore on the first Monday of the month.
- `event_items` comes from Classic Era's quests in the CMaNGOS classic-db dump
  (`scripts/recipe_sources.py`): the quests each event lists or its NPCs take, their
  required items, and the reagents of the ones a recipe makes. Forever may have
  changed some; it refreshes with the recipes after a patch.

## Dungeons

The Dungeons tab ranks dungeons by what one run is worth (every spawn killed once, not
per hour): the gold mobs drop, plus their loot at your house's 10th-percentile price
when it can sell on the auction house for more than a vendor pays, else the vendor
price. Steady value counts items seen at least once in ten runs (from every mob in the
dungeon together); long shots are the rarer ones, worth their share on average. A
dungeon's detail lists both, top ten each plus the rest summed, under its gold, so it
adds up to the row. Solo shows dungeons whose mobs are a set
number of levels below you; group shows each person's share.

`scripts/dungeons.py` reads Classic Era's loot tables, spawns and gold drops from the
CMaNGOS classic-db dump as the server rolls them (independent drops, one-of groups,
nested reference tables; quest drops left out), with dungeon names from the client's
`Map` table and item binding and vendor prices from `ItemSparse` (Forever's rows, which
cover only what it added or changed, then Classic Era's). Bosses are approximate: the
boss rank, or a single-spawn elite whose loot has a green or better item at 10% or more.
Forever's new dungeons are not in the dump; an addon's Forever loot tables (Dungeon
Codex, GPLv2) could fill them in.

**Forever's own loot.** Classic's tables lack Forever's new dungeons and the drops Forever
added to old ones (new plans and recipes, for one). Those come from players running
Efficient Games' EG Link addon, who record each loot window and boss roll:
[eg-link-output-wowf](https://github.com/JIVESCORP/eg-link-output-wowf), "Data from
[Efficient Games](https://efficient.games), licensed under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)." `scripts/forever_loot.py` adds
every Forever build's counts together and turns them into drops per kill, with the kills
behind each (a boss's need/greed rolls where at least three were seen), daily
(`forever_mobs`, `forever_drops`). The new dungeons get their own table, valued by their
bosses alone (there are no spawn counts for their trash); an old dungeon's detail lists
what Forever's players saw drop there that Classic's tables don't, per kill. Samples are
small so far: a boss's rate often rests on four kills. Items Forever added that Blizzard
hasn't published yet have a name but no quality or vendor price.

## Scheduler

Blizzard refreshes the auction data about once an hour, a few minutes past. A
Cloudflare Worker (`scheduler/`) asks every minute whether one house's data changed
since the refresh it last started a run for (a conditional request: a `304` with no
body when it hasn't) and starts the workflow through GitHub's API as soon as it has,
so a snapshot lands a few minutes after Blizzard publishes it rather than up to an
hour later. If no run has started for 75 minutes it starts one anyway. It re-enables
the workflow first, in case GitHub disabled it for inactivity. The workflow has no
schedule of its own.

Each run also checks before it snapshots: one conditional request per house against
the refresh times in the previous run's listings. When no house changed (a fallback
start while Blizzard is late, or a second start for the same refresh), it skips the
snapshot, the sales estimate and the item details, and still runs the daily steps when
they are due. Start it by hand with `force` to snapshot anyway:

```
gh workflow run hourly-sync.yml -f force=true
```

```
cd scheduler
npx wrangler deploy
npx wrangler secret put GITHUB_TOKEN        # fine-grained token: this repo only, Actions read and write
npx wrangler secret put BNET_CLIENT_ID      # the Battle.net client the sync uses
npx wrangler secret put BNET_CLIENT_SECRET
npx wrangler tail                      # watch it run
```

## Moving the database

`scripts/copy_database.py` copies the app's managed database from one Credible environment
to another (staging's `forever` to the community-apps environment in production): every
table with its key and column types, read through the source connection's SQL endpoint in
pages under its 100,000-row cap, cast back to the table's own types, and merged into the
target (keyed tables; the rest replaced). It checks each table's row count against the
source's. `--since <time>` copies only the hours since a previous copy, and a rerun is safe.

```
python scripts/copy_database.py --to-cell production --to-org community --to-env community-apps
```

## Run it yourself

**Entirely on your own machine, with no Credible:** [LOCAL.md](LOCAL.md) fills a local DuckLake with the
same pipeline and serves the app from the open-source Malloy Publisher.

Into a Credible environment:

```
pip install duckdb
cd scripts
python sync.py --daily      # CRED_TOKEN, or a signed-in `cred`; BNET_CLIENT_ID / _SECRET, or ~/.config/wow-forever/bnet.env
```

`sync.py` writes to `CRED_ORG` / `CRED_ENV` on `CRED_CELL` (default jimmeh /
wow-forever on staging).

## Run the app locally against Credible

For a standalone copy with no Credible at all, see [LOCAL.md](LOCAL.md). `cred dev` serves this directory's model and page from a Malloy Publisher on your machine.
The data stays in Credible: the local Publisher has no copy of the `forever` database, and
forwards each query to the environment it is pinned to. So you need the `cred` CLI, signed in
(`cred login`), and an environment holding a `forever` database the pipeline has loaded
(jimmeh / wow-forever on staging, or your own; see Run it yourself).

```
cred dev                          # this directory's pinned organization and environment
cred dev -o ORG -e ENVIRONMENT    # another one; remembered in .credible/config.json
```

The first run downloads the Publisher (about 30 seconds) and opens the Publisher's own UI.
The app is at

```
http://localhost:<uiPort>/environments/<environment>-local/packages/wow-forever-market/index.html
```

with `uiPort` from `.credible/config.json` (4000 by default; `--port` picks another, and is remembered) and the
environment's name with `-local` after it: `wow-forever-local` for wow-forever. Ctrl-C stops it.

- **Edits apply as you save.** A change to `wow.malloy` or `public/` is served on the next
  request; reload the page.
- **The daily summaries are not built locally.** `cred dev` plans `daily_prices` and
  `daily_sales` (`#(materialize)`) without building them, so their views are answered from the
  hourly tables: Cross-faction, Professions: Earn and their 7-day columns are slower than on
  Credible, from seconds to a minute.
- **Nothing here publishes.** Publishing is `cred publish`, after `cred status` shows the
  organization and environment you mean.

World of Warcraft is a trademark of Blizzard Entertainment, Inc. This project is
not affiliated with Blizzard, TradeSkillMaster or Forever AH. Code is MIT licensed.

The page's footer has an About and privacy note: the data is provided as is (Blizzard's API
terms ask for that statement), the page collects no personal information, and choices made
on it are kept only in the visitor's browser.
