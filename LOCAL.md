# Run Forever Market on your own machine

Everything here runs locally with open-source pieces: the pipeline in `scripts/` collects the data
into a [DuckLake](https://ducklake.select) on your machine, and the open-source
[Malloy Publisher](https://github.com/malloydata/publisher) serves the model and the app over it.
No Credible account, no cloud.

```mermaid
flowchart LR
  B[Blizzard API<br/>TSM, wago.tools, CMaNGOS, EG Link] -->|scripts/sync.py --local| L[(DuckLake<br/>Postgres catalog + Parquet files)]
  L -->|forever connection| P[Malloy Publisher]
  P --> A[the app in your browser]
```

The lake is a Postgres database holding the catalog, and a directory holding the Parquet files.
The Publisher serves a DuckLake through a Postgres catalog, and Postgres also lets the sync write
while the Publisher reads.

## What you need

- **Python 3 with DuckDB 1.5.5:** `pip install duckdb==1.5.5`. DuckLake's catalog format follows
  DuckDB's version, and the Publisher below reads the lake with DuckDB 1.5.5, so the sync must
  write it with the same version. A newer DuckDB writes a catalog the Publisher refuses.
- **Node.js** (for `npx`), to run the Publisher.
- **Docker**, or any Postgres you can reach, for the catalog.
- **A Battle.net API client** (free): create one at <https://develop.battle.net/access/clients> and
  put its id and secret in `~/.config/wow-forever/bnet.env`:

  ```
  BNET_CLIENT_ID=...
  BNET_CLIENT_SECRET=...
  ```

  or export `BNET_CLIENT_ID` and `BNET_CLIENT_SECRET`. Nothing else needs a key: TradeSkillMaster's
  daily files, wago.tools' game tables, CMaNGOS's world data and EG Link's loot are public downloads.

Pick a directory for the lake's files and the Publisher's state, outside this repository (the
Publisher serves the repository as the package). The examples use `~/wow-forever-lake`.

## 1. Start the catalog

```
docker run -d --name wow-forever-catalog --restart unless-stopped \
  -e POSTGRES_PASSWORD=forever -e POSTGRES_DB=forever \
  -p 127.0.0.1:5433:5432 -v wow-forever-catalog:/var/lib/postgresql/data postgres:17
```

The scripts reach it at `host=127.0.0.1 port=5433 dbname=forever user=postgres password=forever`
by default. For another Postgres, set `FOREVER_CATALOG` to its libpq connection string, the same
way for the sync and the Publisher. It listens on localhost only; the password is a local one.

## 2. Fill the lake

```
python scripts/sync.py --local ~/wow-forever-lake --out ~/wow-forever-lake/sync/run --daily --force
```

The first run takes a snapshot of every US Forever auction house, looks up every item listed, and
runs the once-a-day steps: TSM's files, the recipe catalog, vendors, dungeons, the event calendar
and Forever's dungeon loot. **It takes over an hour**, almost all of it item details and the
recipe catalog, fetched from Blizzard one call at a time. Later runs fetch only what is new and
take a couple of minutes.

Price history starts with this run. Sales estimates need two snapshots, so they start with the
second run; the 7-day columns need two days.

`--out` holds each run's files, including the listings the next run compares against to estimate
sales, so keep it the same from run to run.

## 3. Keep it current

Blizzard refreshes the auction data about once an hour. Run the sync on a schedule, without
`--daily` and `--force`. A run that finds no house changed since the last one stops after one
cheap request per house. The first run after 09:00 UTC each day also runs the daily steps, and
compacts the lake. With cron, every 15 minutes:

```
*/15 * * * * cd /path/to/wow-forever-market && python3 scripts/sync.py --local ~/wow-forever-lake --out ~/wow-forever-lake/sync/run >> ~/wow-forever-lake/sync.log 2>&1
40 * * * * curl -s -X POST -H 'content-type: application/json' -d '{}' http://localhost:4000/api/v0/environments/local/packages/wow-forever-market/materializations > /dev/null
```

The second line rebuilds the daily summaries every hour (see Serve it).

## 4. Serve it

```
python scripts/local_publisher.py --lake ~/wow-forever-lake
```

It writes `~/wow-forever-lake/publisher.config.json` (an environment named `local`, holding this
package and a DuckLake connection named `forever` to the lake) and starts Publisher 0.23.0 on port
4000, with MCP on 4040. `--port` picks another pair (MCP is always the port 40 above). The first
start downloads the Publisher. Then open

<http://localhost:4000/environments/local/packages/wow-forever-market/index.html>

- **The daily summaries.** `daily_prices` and `daily_sales` (`#(materialize)` in `wow.malloy`) are
  built into the lake by the Publisher when asked: the second cron line above asks every hour. On
  Credible their freshness window brings the same hourly refresh; the standalone Publisher's own
  scheduler runs only cron schedules, which this package doesn't declare. Until the first build,
  their views are answered from the hourly tables, which is slower once the lake holds weeks of
  history. To build now:

  ```
  curl -X POST -H 'content-type: application/json' -d '{}' \
    http://localhost:4000/api/v0/environments/local/packages/wow-forever-market/materializations
  ```

- **Edits apply as you save.** The Publisher runs with `--watch-env local`, which serves this
  checkout in place: a change to `wow.malloy` or `public/` is served on the next request, so
  reload the page. Without it, the Publisher would publish the package as the version
  `publisher.json` names and never read your edits.
- **The Publisher's own state** (`publisher.db`, and `publisher_data/`, which links to this
  checkout) is in `~/wow-forever-lake` beside the lake's files.
- `--config-only` writes the config and prints the command, to run the Publisher yourself
  (Docker, a service manager).

## What differs from the hosted app

**History.** The hosted app's history goes back to 2026-11-23, with Forever AH's daily prices
from before this pipeline started. Yours starts at your first sync.
