import asyncio
import json
import logging
import os
import time

from utils.libsql import client, schema
from utils.libsql import config as cfgmod

log = logging.getLogger(__name__)


def insert_stmt(table, cols, row):
    col_sql = ", ".join(schema.quote(col) for col in cols)
    vals = ", ".join(schema.sql_literal(value) for value in row)
    return {"sql": f"INSERT INTO {schema.quote(table)} ({col_sql}) VALUES ({vals})"}


async def _build_statements(ns, target, data_dir):
    cfg = cfgmod.settings()
    like_prefix = cfgmod.like_escape(f"{cfgmod._san(ns)}__{cfgmod._san(target)}__")
    _, existing = await client.query(
        cfg,
        "SELECT type, name FROM sqlite_master "
        "WHERE name LIKE ? ESCAPE '\\' "
        "ORDER BY CASE type WHEN 'view' THEN 0 WHEN 'trigger' THEN 1 WHEN 'index' THEN 2 ELSE 3 END",
        [like_prefix + "%"],
    )
    drop_sql = {"view": "DROP VIEW IF EXISTS", "trigger": "DROP TRIGGER IF EXISTS", "index": "DROP INDEX IF EXISTS"}
    statements = [
        {"sql": f"{drop_sql.get(etype, 'DROP TABLE IF EXISTS')} {schema.quote(ename)}"}
        for etype, ename in existing
    ]
    files = schema.list_data_files(data_dir)
    manifest = {}
    total_rows = 0
    for path, filename, stem in files:
        prefix = cfgmod.slot_prefix(ns, target, stem)
        tmp = await asyncio.to_thread(schema.snapshot_db, path)
        try:
            objects, table_cols, table_rows, sequences = await asyncio.to_thread(
                schema.read_snapshot, tmp
            )
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
        table_map = {}
        index_map = {}
        for typ, name, _, _ in objects:
            if typ == "table":
                table_map[name] = prefix + name
            elif typ == "index":
                index_map[name] = f"{prefix}idx__{name}"
        file_manifest = {"filename": filename, "tables": {}}
        for typ, name, _, sql in objects:
            if typ == "table":
                statements.append({"sql": schema.forward_schema(sql, "table", table_map[name], table_map, index_map)})
            elif typ == "index":
                statements.append({"sql": schema.forward_schema(sql, "index", index_map[name], table_map, index_map)})
            else:
                statements.append({"sql": schema.forward_schema(sql, typ, prefix + name, table_map, index_map)})
        for typ, tname, _, _ in objects:
            if typ != "table":
                continue
            cols = table_cols[tname]
            rows_data = table_rows[tname]
            file_manifest["tables"][tname] = len(rows_data)
            total_rows += len(rows_data)
            for row in rows_data:
                statements.append(insert_stmt(table_map[tname], cols, list(row)))
        for seq_name, seq_val in sequences:
            if seq_name in table_map:
                statements.append({
                    "sql": f"DELETE FROM {schema.quote('sqlite_sequence')} WHERE {schema.quote('name')} = ?",
                    "args": [client.encode_value(table_map[seq_name])],
                })
                statements.append({
                    "sql": f"INSERT INTO {schema.quote('sqlite_sequence')} "
                           f"({schema.quote('name')}, {schema.quote('seq')}) VALUES (?, ?)",
                    "args": [client.encode_value(table_map[seq_name]), client.encode_value(int(seq_val))],
                })
        manifest[stem] = file_manifest
    return statements, manifest, total_rows, len(files)


async def push_all(data_dir=cfgmod.DATA_DIR, namespace=None, timeout=300):
    cfg = cfgmod.settings()
    if cfg is None:
        raise RuntimeError("LIBSQL_URL/LIBSQL_TOKEN not configured")
    ns = cfgmod.namespace(namespace)
    meta = cfgmod.meta_table(ns)
    await client.run_transaction(cfg, [
        {"sql": f"CREATE TABLE IF NOT EXISTS {schema.quote(meta)} (key TEXT PRIMARY KEY, value TEXT)"},
    ], timeout=timeout)
    _, rows = await client.query(
        cfg,
        f"SELECT value FROM {schema.quote(meta)} WHERE key = ?",
        [f"{ns}:active"],
    )
    active = rows[0][0] if rows and rows[0] and rows[0][0] else "a"
    target = "b" if active == "a" else "a"
    statements, manifest, total_rows, file_count = await _build_statements(ns, target, data_dir)
    if file_count == 0:
        raise RuntimeError(f"no sqlite files found under {data_dir}")
    await client.run_transaction(cfg, statements, timeout=timeout)
    now = int(time.time())
    meta_stmts = [
        {
            "sql": f"INSERT OR REPLACE INTO {schema.quote(meta)} (key, value) VALUES (?, ?)",
            "args": [client.encode_value(f"{ns}:active"), client.encode_value(target)],
        },
        {
            "sql": f"INSERT OR REPLACE INTO {schema.quote(meta)} (key, value) VALUES (?, ?)",
            "args": [client.encode_value(f"{ns}:{target}:pushed_at"), client.encode_value(str(now))],
        },
        {
            "sql": f"INSERT OR REPLACE INTO {schema.quote(meta)} (key, value) VALUES (?, ?)",
            "args": [client.encode_value(f"{ns}:{target}:manifest"), client.encode_value(json.dumps(manifest))],
        },
    ]
    await client.run_transaction(cfg, meta_stmts, timeout=timeout)
    summary = {
        "namespace": ns,
        "slot": target,
        "files": file_count,
        "tables": sum(len(item["tables"]) for item in manifest.values()),
        "rows": total_rows,
        "pushed_at": now,
    }
    log.info(
        "libSQL push done | ns=%s slot=%s files=%s tables=%s rows=%s",
        ns, target, summary["files"], summary["tables"], total_rows,
    )
    return summary
