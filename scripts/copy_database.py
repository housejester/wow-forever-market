"""Copy the app's managed database from one Credible environment to another: every table,
with its key, its column types and its rows. Made to move staging's `forever` database
(jimmeh / wow-forever) to the community-apps environment in production; rerun with --since
to copy the hours collected since the last copy.

Rows are read through the source connection's SQL endpoint, which returns at most 100,000
rows a call, so each table is read in pages: one per value of its time column (snapshot_at,
data_at or snapshot_date), a value with more rows than PAGE_ROWS split again by a hash of
the key. Values come back as text and are cast to the table's own column types (from the
control plane's table description) in DuckDB, written to parquet under --out (a page already
written is not read again), and loaded into the target: a keyed table is created with the
same key and merged into, so a rerun rewrites the same rows and adds nothing twice; a table
without a key is replaced. Then each table's row count is checked against the source's.

Auth: each side's `cred token` for its cell (sign in with `cred login --cell <cell>`), or a
group access token in CRED_TOKEN_SOURCE / CRED_TOKEN_TARGET.

  python scripts/copy_database.py --to-cell production --to-org community --to-env community-apps
  python scripts/copy_database.py ... --since 2026-12-08T18:00:00Z     # the hours since
  python scripts/copy_database.py ... --tables history.items,houses    # just these
"""

import argparse
import json
import math
import os
import pathlib

import duckdb

from credible import Credible

PAGE_ROWS = 80_000
TIME_COLUMNS = ("snapshot_at", "data_at", "snapshot_date")


def side(cell, org, env, token_var, cred):
    saved = os.environ.pop("CRED_TOKEN", None)
    if os.environ.get(token_var):
        os.environ["CRED_TOKEN"] = os.environ[token_var]
    try:
        return Credible(org=org, env=env, cell=cell, cred=cred)
    finally:
        os.environ.pop("CRED_TOKEN", None)
        if saved is not None:
            os.environ["CRED_TOKEN"] = saved


def sql(c: Credible, connection: str, statement: str) -> list:
    _, r = c._call("POST", f"{c.data}/environments/{c.env}/connections/{connection}/sqlQuery", {"sqlStatement": statement})
    d = r.get("data")
    d = json.loads(d) if isinstance(d, str) else d
    return d.get("rows", []) if isinstance(d, dict) else d


def tables(c: Credible, database: str) -> list:
    out, offset = [], 0
    while True:
        _, r = c._call("GET", f"{c._tables(database)}?limit=200&offset={offset}")
        items = r.get("items", r.get("tables", r)) if isinstance(r, dict) else r
        out += [t["name"] if not t.get("schema") or t["schema"] == "main" else f"{t['schema']}.{t['name']}" for t in items]
        if len(items) < 200:
            return out
        offset += 200


def describe(c: Credible, database: str, table: str) -> dict:
    _, r = c._call("GET", f"{c._tables(database)}/{table}")
    return r


def literal(value: str, type_: str) -> str:
    return "CAST('" + str(value).replace("'", "''") + f"' AS {type_})"


def pages(src, database, table, cols, key, since):
    """WHERE clauses that cover the table, each under PAGE_ROWS rows."""
    tcol = next((c for c in TIME_COLUMNS if c in cols), None)
    keyhash = f"hash({', '.join(key or list(cols))})"
    if tcol is None:
        n = int(sql(src, database, f"select count(*) n from {table}")[0]["n"])
        k = max(1, math.ceil(n / PAGE_ROWS))
        return [f"{keyhash} % {k} = {i}" for i in range(k)] if k > 1 else ["true"]
    where = f"where {tcol} >= {literal(since, cols[tcol])}" if since else ""
    out = []
    for row in sql(src, database, f"select cast({tcol} as varchar) v, count(*) n from {table} {where} group by 1 order by 1"):
        if row["v"] is None:
            out.append(f"{tcol} is null"); continue
        base, n = f"{tcol} = {literal(row['v'], cols[tcol])}", int(row["n"])
        k = math.ceil(n / PAGE_ROWS)
        out += [base] if k <= 1 else [f"{base} and {keyhash} % {k} = {i}" for i in range(k)]
    return out


def copy_table(src, dst, database, table, out: pathlib.Path, since, dry):
    meta = describe(src, database, table)
    cols = {c["name"]: c["type"] for c in meta["columns"]}
    key = meta.get("key") or []
    where = pages(src, database, table, cols, key, since)
    print(f"{table}: {meta.get('rowCount')} rows, key {key or 'none'}, {len(where)} pages")
    tdir = out / table
    tdir.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    files = []
    for i, w in enumerate(where):
        f = tdir / f"{i:05d}.parquet"
        files.append(f)
        if f.exists():
            continue
        rows = sql(src, database, f"select * from {table} where {w}")
        if len(rows) >= 100_000:
            raise RuntimeError(f"{table}: page {w} hit the 100,000-row cap")
        j = tdir / f"{i:05d}.json"
        j.write_text("\n".join(json.dumps(r) for r in rows))
        casts = ", ".join(f'cast("{c}" as {t}) as "{c}"' for c, t in cols.items())
        varchar = "{" + ", ".join(f"'{c}': 'VARCHAR'" for c in cols) + "}"
        con.execute(f"copy (select {casts} from read_json('{j}', format='newline_delimited', columns={varchar})) to '{f}' (format parquet)")
        j.unlink()
    files = [f for f in files if con.execute(f"select count(*) from '{f}'").fetchone()[0] > 0]
    n = sum(con.execute(f"select count(*) from '{f}'").fetchone()[0] for f in files)
    if dry or not files:
        print(f"{table}: {n} rows read{' (dry run: not loaded)' if dry else ''}")
        return
    if key:
        # A keyed table merges, in batches of files: a rerun rewrites the same keys.
        dst.put_table(database, table, key=key)
        for b in range(0, len(files), 40):
            done = dst.load(database, table, files[b:b + 40], mode="merge")
            print(f"{table}: merged {len(files[b:b + 40])} files ({done.get('status')})")
    else:
        # A table without a key is replaced whole, from one file: the pages joined.
        one = tdir / "all.parquet"
        con.execute(f"copy (select * from read_parquet({[str(f) for f in files]})) to '{one}' (format parquet)")
        done = dst.load(database, table, [one], mode="replace")
        one.unlink()
        print(f"{table}: replaced from {len(files)} pages ({done.get('status')})")
    got = describe(dst, database, table).get("rowCount")
    want = meta.get("rowCount")
    print(f"{table}: target has {got} rows; source has {want}{'' if since or got == want else '  <-- MISMATCH'}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--database", default="forever")
    ap.add_argument("--from-cell", default="staging"); ap.add_argument("--from-org", default="jimmeh"); ap.add_argument("--from-env", default="wow-forever")
    ap.add_argument("--to-cell", required=True); ap.add_argument("--to-org", required=True); ap.add_argument("--to-env", required=True)
    ap.add_argument("--tables", help="comma-separated; default every table in the source database")
    ap.add_argument("--since", help="only rows whose time column is at or after this (a delta copy)")
    ap.add_argument("--out", type=pathlib.Path, default=pathlib.Path("../build/copy"))
    ap.add_argument("--dry-run", action="store_true", help="read and write the parquet files, load nothing")
    ap.add_argument("--cred", default="cred")
    args = ap.parse_args()
    src = side(args.from_cell, args.from_org, args.from_env, "CRED_TOKEN_SOURCE", args.cred)
    dst = side(args.to_cell, args.to_org, args.to_env, "CRED_TOKEN_TARGET", args.cred)
    names = args.tables.split(",") if args.tables else tables(src, args.database)
    print(f"copying {len(names)} tables of {args.database}: {args.from_cell}/{args.from_org}/{args.from_env} -> {args.to_cell}/{args.to_org}/{args.to_env}")
    for t in names:
        copy_table(src, dst, args.database, t, args.out / args.database, args.since, args.dry_run)


if __name__ == "__main__":
    main()
