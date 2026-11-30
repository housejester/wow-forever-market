# wow-forever-market

A Credible data app for the World of Warcraft: Forever auction house, US region:
price history for every listed item, the week's biggest risers and fallers, gold
listed and traded by item class, and Alliance vs Horde (and PvP vs Normal) prices.

```
wow.malloy                  the model: items, price history, market, TSM values, events
public/index.html           the data app (Publisher.query against wow.malloy)
events.csv                  launches and raid openings, drawn as markers on charts
houses.csv                  each auction house's faction and ruleset
scripts/bnet.py             one day's snapshot of every auction house from Blizzard's API, and item details
scripts/collect.py          one day's TradeSkillMaster files into the history directory
scripts/backfill.py         one-time backfill of Forever AH's daily history (from Nov 23, 2026)
scripts/build_tables.py     history directory -> tables, and `cred add table --replace` to load them
.github/workflows/daily-sync.yml   runs collect + bnet + build + load every day at 10:15 UTC
```

## Data

| Source | What | Terms |
|---|---|---|
| [Blizzard Battle.net API](https://develop.battle.net/) | Every listing in all 15 Forever US auction houses, every day (two calls per house, about a minute in all): lowest, 10th-percentile and median unit price weighted by quantity, quantity and listings per house and for all houses combined; item names and classes | Free client from develop.battle.net; Forever's endpoints are not documented yet (namespace `dynamic-forever-us`, `/data/wow/ruleset/{id}/auctions/{houseId}`) |
| [TradeSkillMaster public data](https://tradeskillmaster.com/public-data) | US Forever region file every day: market value, 60-day historical value, and sale signals from TSM users (average sale price, sale rate, sold per day). Plus one file per ruleset (Normal, PvP, Roleplay, Roleplay PvP) and faction | Free, no key; credit "Pricing data from TradeSkillMaster"; download once per update; **no bulk republishing** |
| [Forever AH](https://forever-ah.com/api/) | One-time backfill: daily price history from Nov 23, 2026 for the 200 most-sold items, before our own snapshots began | Free, no key; credit Forever AH; about one request a second |

Because of TradeSkillMaster's terms, the collected history lives in a private
repo (`housejester/wow-forever-market-data`) and in the app's Credible database,
never in this repo.

Blizzard's API does not say which ruleset an auction house belongs to (the ruleset
in the path is ignored). `houses.csv` records it: labeled once on 2026-11-30 by
matching each house's lowest buyouts against TradeSkillMaster's per-ruleset files
(32-74% exact matches for the right house, 4% or less for any other).

The data app shows medians and 10th percentiles, never the mean: a few joke
listings at millions of gold make an item's mean meaningless.

## Daily sync

`.github/workflows/daily-sync.yml` runs in this repo (public repos get free
Actions minutes) and needs four secrets:

- `BNET_CLIENT_ID`, `BNET_CLIENT_SECRET`: a Battle.net API client
- `DATA_DEPLOY_KEY`: a write deploy key for the private history repo
- `CRED_TOKEN`: a group access token for the `wow-sync` group in the `jimmeh`
  staging org, which has modeler on the `wow-forever` environment

It collects the day's snapshots, commits them to the history repo, rebuilds the
tables and replaces them in the `forever` database. The package reads the
database directly, so new data appears without publishing a new version.

## Run it yourself

```
pip install duckdb
python scripts/collect.py  --history ../wow-forever-market-data/history
python scripts/bnet.py     --history ../wow-forever-market-data/history   # BNET_CLIENT_ID / _SECRET, or ~/.config/wow-forever/bnet.env
python scripts/backfill.py --history ../wow-forever-market-data/history   # once
python scripts/build_tables.py --history ../wow-forever-market-data/history --out build --load forever
cred publish
```

`--load` and `cred publish` act on whatever Credible cell and environment `cred`
is pinned to in this directory (`cred init`); check `cred status` first.

World of Warcraft is a trademark of Blizzard Entertainment, Inc. This project is
not affiliated with Blizzard, TradeSkillMaster or Forever AH. Code is MIT licensed.
