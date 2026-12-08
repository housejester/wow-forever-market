"""A small client for Credible's database table API (tables and loads), and for
querying a published model.

Auth: CRED_TOKEN in the environment is a group access token (sent as
`ApiKey <token>`); without it, `cred token` supplies the signed-in person's token
(sent as `Bearer <token>`). Where: CRED_CELL (default staging), CRED_ORG and
CRED_ENV, or the arguments.

The load flow follows the control plane's API (createDatabaseTableLoad): describe
the files, PUT each to its signed URL with the headers given, commit the load with
status UPLOADED, then read it until it is SUCCEEDED or FAILED.
"""

import base64
import hashlib
import json
import os
import pathlib
import subprocess
import time
import urllib.error
import urllib.request

HOSTS = {"staging": "staging", "dev": "dev", "production": ""}


class ApiError(RuntimeError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Credible:
    def __init__(self, org=None, env=None, cell=None, cred="cred", token=None):
        self.cell = cell or os.environ.get("CRED_CELL", "staging")
        self.org = org or os.environ["CRED_ORG"]
        self.env = env or os.environ["CRED_ENV"]
        prefix = HOSTS[self.cell]
        self.admin = f"https://{prefix + '-' if prefix else ''}admin.credibledata.com/api/v0"
        self.data = f"https://{self.org}.{prefix + '-' if prefix else ''}data.credibledata.com/api/v0"
        token = token or os.environ.get("CRED_TOKEN")
        if token:
            self.auth = f"ApiKey {token}"
        else:
            out = subprocess.run([*cred.split(), "--cell", self.cell, "token"], capture_output=True, text=True,
                                 stdin=subprocess.DEVNULL, check=True)
            self.auth = f"Bearer {out.stdout.strip()}"

    def _call(self, method, url, body=None, ok=(200, 201, 204)):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"Authorization": self.auth, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read().decode(errors="replace")
            if e.code in ok:
                return e.code, json.loads(raw) if raw else None
            raise ApiError(e.code, f"{method} {url} -> HTTP {e.code}: {raw[:500]}") from None

    def _tables(self, database):
        return f"{self.admin}/organizations/{self.org}/environments/{self.env}/databases/{database}/tables"

    def put_table(self, database, table, key=None, cursor=None):
        """Create a table, or confirm one with the same definition (200).

        Needed for a keyed table. A keyless table needs none: load() makes it, or
        PUTs it on a control plane that predates making it with the first load."""
        body = {}
        if key:
            body["key"] = list(key)
        if cursor:
            body["cursor"] = cursor
        status, _ = self._call("PUT", f"{self._tables(database)}/{table}", body)
        return status

    def load(self, database, table, files, mode, max_replaced_rows=None, max_deleted_rows=None, timeout_s=1800):
        """Upload the files as one load and wait for it. Returns the finished load."""
        files = [pathlib.Path(f) for f in files]
        described = []
        for f in files:
            b = f.read_bytes()
            described.append({"name": f.name, "sizeBytes": len(b), "sha256": hashlib.sha256(b).hexdigest(),
                              "contentMd5": base64.b64encode(hashlib.md5(b).digest()).decode()})
        body = {"mode": mode, "files": described}
        if max_replaced_rows is not None:
            body["maxReplacedRows"] = int(max_replaced_rows)
        if max_deleted_rows is not None:
            body["maxDeletedRows"] = int(max_deleted_rows)
        try:
            _, load = self._call("POST", f"{self._tables(database)}/{table}/loads", body)
        except ApiError as e:
            # A control plane that makes a keyless table with its first load (#8201)
            # answers this POST for a new table; an older one answers 404 until the
            # table is PUT. Keyed tables are always PUT first (put_table with a key).
            if e.status != 404:
                raise
            self.put_table(database, table)
            _, load = self._call("POST", f"{self._tables(database)}/{table}/loads", body)
        load_url = f"{self._tables(database)}/{table}/loads/{load['id']}"
        uploads = {u["file"]: u for u in load.get("uploads", [])}
        try:
            for f in files:
                u = uploads[f.name]
                req = urllib.request.Request(u["url"], data=f.read_bytes(), method=u.get("method", "PUT"),
                                             headers=dict(u.get("headers") or {}))
                with urllib.request.urlopen(req, timeout=600) as r:
                    if not 200 <= r.status < 300:
                        raise RuntimeError(f"upload of {f.name} answered HTTP {r.status}")
        except Exception:
            self._call("PATCH", load_url, {"status": "CANCELLED"}, ok=(200, 400, 409))
            raise
        self._call("PATCH", load_url, {"status": "UPLOADED"})
        deadline = time.time() + timeout_s
        while True:
            _, done = self._call("GET", load_url)
            if done["status"] in ("SUCCEEDED", "FAILED", "CANCELLED"):
                break
            if time.time() > deadline:
                raise RuntimeError(f"load of {table} still {done['status']} after {timeout_s} s")
            time.sleep(3)
        if done["status"] != "SUCCEEDED":
            raise RuntimeError(f"load of {table} {done['status']}: {done.get('error')} ({done.get('errorCode')})")
        return done

    def query(self, package, model, malloy):
        url = f"{self.data}/environments/{self.env}/packages/{package}/models/{model}/query"
        _, r = self._call("POST", url, {"query": malloy, "compactJson": True})
        res = r.get("result")
        return json.loads(res) if isinstance(res, str) else res
