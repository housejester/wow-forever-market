"""Serve the app from a Malloy Publisher on this machine, over a local lake: no Credible.

Writes DIR/publisher.config.json (one environment, `local`, holding this package and a `forever`
DuckLake connection to the lake scripts/sync.py --local DIR keeps: the Postgres catalog in
FOREVER_CATALOG and the Parquet files in DIR/data), then starts the open-source Publisher with
DIR as its root, in the foreground (Ctrl-C stops it):

  python scripts/local_publisher.py --lake ~/wow-forever-lake
  # the app: http://localhost:4000/environments/local/packages/wow-forever-market/index.html

The Publisher keeps its own state in DIR too (publisher.db, publisher_data/). Its
materialization scheduler is on, so the package's schedule (publisher.json) rebuilds the daily
summaries every hour. --config-only writes the config and prints the command instead.
Needs Node.js (npx); the first start downloads the Publisher.
"""

import argparse
import json
import os
import pathlib
import shlex

from local_lake import catalog_dsn, catalog_fields, data_path

REPO = pathlib.Path(__file__).resolve().parent.parent
# The Publisher release this was tested with. Its DuckDB (1.5.5) must match the one that
# writes the lake (pip install duckdb==1.5.5): DuckLake's catalog format follows it.
PUBLISHER = "@malloy-publisher/server@0.23.0"


def config(lake: pathlib.Path) -> dict:
    # Named forever, as the connection is in Credible, so the model's forever.table(...) reads it.
    pg = catalog_fields(catalog_dsn())
    return {
        "environments": [{
            "name": "local",
            "packages": [{"name": "wow-forever-market", "location": str(REPO)}],
            "connections": [{
                "name": "forever",
                "type": "ducklake",
                "ducklakeConnection": {
                    "catalog": {"postgresConnection": {
                        "host": pg.get("host", "127.0.0.1"), "port": int(pg.get("port", 5432)),
                        "databaseName": pg["dbname"], "userName": pg["user"], "password": pg.get("password", ""),
                    }},
                    "storage": {"bucketUrl": str(data_path(lake))},
                },
            }],
        }],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--lake", type=pathlib.Path, required=True, help="the directory sync.py --local writes")
    ap.add_argument("--port", type=int, default=4000, help="HTTP port; MCP listens on the port 40 above")
    ap.add_argument("--config-only", action="store_true", help="write the config and print the command; start nothing")
    args = ap.parse_args()
    lake = args.lake.expanduser().resolve()
    if not data_path(lake).exists():
        raise SystemExit(f"{data_path(lake)} does not exist: run scripts/sync.py --local {lake} --daily first")
    cfg = lake / "publisher.config.json"
    cfg.write_text(json.dumps(config(lake), indent=2) + "\n")
    env = {"PUBLISHER_MATERIALIZATION_SCHEDULER_ENABLED": "true"}
    # MCP on the port 40 above, as cred dev does, so two Publishers on one machine don't collide on 4040.
    # --watch-env serves the package from this checkout in place and reloads it on save. Without it
    # the Publisher publishes the package at startup as the immutable version publisher.json
    # names, and an edited checkout under the same version then fails to load (VERSION_CONFLICT).
    cmd = ["npx", "-y", PUBLISHER, "--port", str(args.port), "--mcp-port", str(args.port + 40),
           "--config", str(cfg), "--root", str(lake), "--watch-env", "local"]
    print(f"wrote {cfg}")
    print(f"the app: http://localhost:{args.port}/environments/local/packages/wow-forever-market/index.html")
    if args.config_only:
        print(" ".join(f"{k}={v}" for k, v in env.items()), shlex.join(cmd))
        return
    os.execvpe("npx", cmd, {**os.environ, **env})


if __name__ == "__main__":
    main()
