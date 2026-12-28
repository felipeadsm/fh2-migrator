"""Estado da migração em SQLite (WAL). Guarda inventário, progresso e medições — nunca credenciais."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
  key TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  kind TEXT NOT NULL,
  source_id TEXT NOT NULL,
  parent_id TEXT,
  name TEXT,
  rel_path TEXT,
  size INTEGER DEFAULT 0,
  meta TEXT,
  url TEXT,
  url_at REAL,
  dl_status TEXT DEFAULT 'pending',
  dl_error TEXT,
  local_path TEXT,
  sha256 TEXT,
  up_status TEXT DEFAULT 'pending',
  up_error TEXT,
  dest_id TEXT,
  updated_at REAL
);
CREATE INDEX IF NOT EXISTS ix_items_pk ON items(project, kind);
CREATE INDEX IF NOT EXISTS ix_items_dl ON items(dl_status, kind);
CREATE INDEX IF NOT EXISTS ix_items_up ON items(up_status, kind);
CREATE TABLE IF NOT EXISTS projects (
  source_uuid TEXT PRIMARY KEY, name TEXT, dest_uuid TEXT, meta TEXT
);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
"""

FILE_KINDS = ("media_file", "wayline", "model", "offline_map", "flight_areas_file", "track")
JSON_KINDS = ("project_meta", "devices", "map_groups", "flight_areas", "offline_map_info",
              "auto_record", "task")


class State:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.execute("PRAGMA secure_delete=ON")  # zera conteúdo sobrescrito (URLs assinadas não sobram no arquivo)
            self._db.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            try:
                self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                self._db.close()

    # ---- inventário -------------------------------------------------------
    def upsert_items(self, rows: Iterable[dict[str, Any]]) -> int:
        """Insere/atualiza inventário preservando o progresso (dl_/up_status)."""
        now = time.time()
        data = []
        for r in rows:
            data.append((
                f"{r['kind']}:{r['project']}:{r['source_id']}", r["project"], r["kind"], str(r["source_id"]),
                None if r.get("parent_id") is None else str(r["parent_id"]), r.get("name"), r.get("rel_path"),
                int(r.get("size") or 0), json.dumps(r.get("meta") or {}, ensure_ascii=False, default=str),
                r.get("url"), now if r.get("url") else None, now,
            ))
        with self._lock:
            self._db.execute("BEGIN")
            self._db.executemany(
                """INSERT INTO items(key,project,kind,source_id,parent_id,name,rel_path,size,meta,url,url_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(key) DO UPDATE SET parent_id=excluded.parent_id,name=excluded.name,
                     rel_path=excluded.rel_path,size=excluded.size,meta=excluded.meta,
                     url=COALESCE(excluded.url,items.url),url_at=COALESCE(excluded.url_at,items.url_at),
                     updated_at=excluded.updated_at""",
                data,
            )
            self._db.execute("COMMIT")
        return len(data)

    def set_url(self, key: str, url: str) -> None:
        with self._lock:
            self._db.execute("UPDATE items SET url=?, url_at=? WHERE key=?", (url, time.time(), key))

    def mark(self, key: str, **fields: Any) -> None:
        allowed = {"dl_status", "dl_error", "local_path", "sha256", "up_status", "up_error", "dest_id", "url"}
        sets = {k: v for k, v in fields.items() if k in allowed}
        if not sets:
            return
        cols = ", ".join(f"{k}=?" for k in sets)
        with self._lock:
            self._db.execute(f"UPDATE items SET {cols}, updated_at=? WHERE key=?", (*sets.values(), time.time(), key))

    def reset_failed(self, phase: str) -> int:
        col = "dl" if phase == "download" else "up"
        with self._lock:
            cur = self._db.execute(f"UPDATE items SET {col}_status='pending', {col}_error=NULL WHERE {col}_status='failed'")
            return cur.rowcount

    # ---- consultas --------------------------------------------------------
    def get(self, key: str) -> sqlite3.Row | None:
        with self._lock:
            return self._db.execute("SELECT * FROM items WHERE key=?", (key,)).fetchone()

    def find(self, project: str, kind: str, source_id: str) -> sqlite3.Row | None:
        return self.get(f"{kind}:{project}:{source_id}")

    def query(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def pending(self, phase: str, kinds: Iterable[str], project: str | None = None, limit: int = 500,
                after_rowid: int = 0) -> list[sqlite3.Row]:
        col = "dl_status" if phase == "download" else "up_status"
        kinds = tuple(kinds)
        q = f"SELECT rowid AS rid, * FROM items WHERE {col}='pending' AND kind IN ({','.join('?'*len(kinds))}) AND rowid>?"
        args: list[Any] = [*kinds, after_rowid]
        if project:
            q += " AND project=?"
            args.append(project)
        q += " ORDER BY rowid LIMIT ?"
        args.append(limit)
        return self.query(q, tuple(args))

    def totals(self, project: str | None = None) -> list[sqlite3.Row]:
        q = ("SELECT project, kind, COUNT(*) AS n, COALESCE(SUM(size),0) AS bytes,"
             " SUM(dl_status='done') AS dl_done, SUM(dl_status='failed') AS dl_failed,"
             " COALESCE(SUM(CASE WHEN dl_status='done' THEN size END),0) AS dl_bytes,"
             " SUM(up_status='done') AS up_done, SUM(up_status='failed') AS up_failed,"
             " COALESCE(SUM(CASE WHEN up_status='done' THEN size END),0) AS up_bytes,"
             " SUM(dl_status='excluded' OR up_status='excluded') AS excluded"
             " FROM items")
        args: tuple = ()
        if project:
            q += " WHERE project=?"
            args = (project,)
        q += " GROUP BY project, kind ORDER BY project, kind"
        return self.query(q, args)

    # ---- projetos / kv ----------------------------------------------------
    def set_project(self, source_uuid: str, name: str, dest_uuid: str | None = None, meta: dict | None = None) -> None:
        with self._lock:
            self._db.execute(
                """INSERT INTO projects(source_uuid,name,dest_uuid,meta) VALUES(?,?,?,?)
                   ON CONFLICT(source_uuid) DO UPDATE SET name=excluded.name,
                     dest_uuid=COALESCE(excluded.dest_uuid,projects.dest_uuid),
                     meta=COALESCE(excluded.meta,projects.meta)""",
                (source_uuid, name, dest_uuid, json.dumps(meta) if meta is not None else None),
            )

    def projects(self) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM projects ORDER BY name")

    def kv_set(self, k: str, v: Any) -> None:
        with self._lock:
            self._db.execute("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                             (k, json.dumps(v, default=str)))

    def kv_get(self, k: str, default: Any = None) -> Any:
        rows = self.query("SELECT v FROM kv WHERE k=?", (k,))
        return json.loads(rows[0]["v"]) if rows else default
