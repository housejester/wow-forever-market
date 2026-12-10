"""The forever database as a DuckLake on this machine, for running the app with no Credible.

sync.py --local DIR writes here instead of to a Credible environment: the same tables, under
the same names, loaded the same way (a keyed table merges, the rest are replaced). The lake is a
Postgres catalog (FOREVER_CATALOG, a libpq connection string; LOCAL.md starts one in Docker)
and its Parquet files in DIR/data/. The Publisher serves a DuckLake through its `ducklake`
connection, which takes a Postgres catalog, and Postgres lets the sync and the Publisher use the
lake at once. scripts/local_publisher.py serves it.

DuckLake's catalog format follows DuckDB's version, so write it with the DuckDB the Publisher
reads it with: Publisher 0.23 runs DuckDB 1.5.5 (pip install duckdb==1.5.5).
"""

import os
import pathlib

import duckdb

# LOCAL.md's Docker container: Postgres on localhost:5433, database forever. Local only.
DEFAULT_CATALOG = "host=127.0.0.1 port=5433 dbname=forever user=postgres password=forever"

# What sync.py asks of its target, answered from the lake's own tables: the model queries a
# Credible environment would run, as SQL. A table not loaded yet answers no rows, so a first
# run fetches everything.
READS = {
    "run: items -> { select: item_id, name, fetch_status; limit: 100000 }":
        "select item_id, name, fetch_status from forever.history.items",
    "run: tsm_history -> { aggregate: latest_day is snapshot_date.max() }":
        "select max(snapshot_date) as latest_day from forever.history.tsm_region",
    "run: recipes -> { aggregate: loaded_build is build.max() }":
        "select max(build) as loaded_build from forever.main.recipes",
}


def catalog_dsn() -> str:
    return os.environ.get("FOREVER_CATALOG") or DEFAULT_CATALOG


def catalog_fields(dsn: str) -> dict:
    """A libpq key=value string as its fields (host, port, dbname, user, password)."""
    return dict(part.split("=", 1) for part in dsn.split())


def data_path(root: pathlib.Path) -> pathlib.Path:
    return pathlib.Path(root).expanduser().resolve() / "data"


class LocalLake:
    """A stand-in for credible.Credible: put_table, load and query, on a local DuckLake."""

    def __init__(self, root: pathlib.Path):
        data = data_path(root)
        data.mkdir(parents=True, exist_ok=True)
        self.root = data.parent
        self.cell, self.org, self.env = "local", "local", str(self.root)
        self.con = duckdb.connect()
        for s in ("INSTALL ducklake", "INSTALL postgres", "LOAD ducklake", "LOAD postgres"):
            self.con.execute(s)
        # No inlining: every row goes to Parquet under DIR/data, as the Publisher writes.
        self.con.execute(f"ATTACH 'ducklake:postgres:{catalog_dsn()}' AS forever "
                         f"(DATA_PATH '{data}/', DATA_INLINING_ROW_LIMIT 0)")
        self.con.execute("CREATE SCHEMA IF NOT EXISTS forever.history")
        self.keys = {}

    @staticmethod
    def _name(table: str) -> str:
        schema, _, name = table.rpartition(".")
        return f"forever.{schema or 'main'}.{name}"

    def _exists(self, table: str) -> bool:
        schema, _, name = table.rpartition(".")
        return bool(self.con.execute(
            "select 1 from duckdb_tables() where database_name = 'forever' and schema_name = ? and table_name = ?",
            [schema or "main", name]).fetchone())

    def put_table(self, database, table, key=None, cursor=None):
        self.keys[table] = list(key or [])

    def load(self, database, table, files, mode, max_replaced_rows=None, max_deleted_rows=None, timeout_s=None):
        src = "read_parquet([" + ", ".join(f"'{pathlib.Path(f).resolve()}'" for f in files) + "], union_by_name = true)"
        name, keys = self._name(table), self.keys.get(table) or []
        self.con.execute("BEGIN")
        try:
            if mode == "replace" or not self._exists(table):
                self.con.execute(f"CREATE OR REPLACE TABLE {name} AS SELECT * FROM {src}")
            elif mode == "merge" and keys:
                on = " and ".join(f"t.{k} is not distinct from s.{k}" for k in keys)
                self.con.execute(f"CREATE OR REPLACE TEMP TABLE incoming AS SELECT * FROM {src}")
                self.con.execute(f"DELETE FROM {name} t USING (SELECT DISTINCT {', '.join(keys)} FROM incoming) s WHERE {on}")
                self.con.execute(f"INSERT INTO {name} BY NAME SELECT * FROM incoming")
            else:
                self.con.execute(f"INSERT INTO {name} BY NAME SELECT * FROM {src}")
            self.con.execute("COMMIT")
        except Exception:
            self.con.execute("ROLLBACK")
            raise
        return {"status": "LOADED"}

    def query(self, package, model, malloy):
        sql = READS.get(malloy)
        if sql is None:
            raise RuntimeError(f"no local answer for {malloy!r}")
        try:
            cur = self.con.execute(sql)
        except duckdb.CatalogException:
            return []
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    def compact(self):
        """Merge the small files hourly loads leave, and drop what no snapshot reads."""
        self.con.execute("CALL ducklake_merge_adjacent_files('forever')")
        self.con.execute("CALL ducklake_expire_snapshots('forever', older_than => now() - INTERVAL 1 DAY)")
        self.con.execute("CALL ducklake_cleanup_old_files('forever', cleanup_all => true)")
