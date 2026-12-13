import asyncio
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import time

from utils.libsql import client, schema
from utils.libsql import config as cfgmod

log = logging.getLogger(__name__)


def invalidate_pools():
    try:
        from database.db import invalidate_all
        return invalidate_all()
    except Exception as e:
        log.warning("libSQL pool invalidate failed | err=%r", e)
        return 0


async def _read_manifest(cfg, ns):
    meta = cfgmod.meta_table(ns)
    _, rows = await client.query(
        cfg,
        f"SELECT value FROM {schema.quote(meta)} WHERE key = ?",
        [f"{ns}:active"],
    )
    slot = rows[0][0] if rows and rows[0] and rows[0][0] else None
    if not slot:
        raise RuntimeError("no active libSQL snapshot found")
    _, manifest_rows = await client.query(
        cfg,
        f"SELECT value FROM {schema.quote(meta)} WHERE key = ?",
        [f"{ns}:{slot}:manifest"],
    )
    if not manifest_rows or not manifest_rows[0][0]:
        raise RuntimeError("libSQL snapshot manifest missing")
    return slot, json.loads(manifest_rows[0][0])


async def _pull_one_file(cfg, ns, slot, stem, file_manifest):
    prefix = cfgmod.slot_prefix(ns, slot, stem)
    filename = file_manifest["filename"]
    _, objects = await client.query(
        cfg,
        "SELECT type, name, sql FROM sqlite_master "
        "WHERE sql IS NOT NULL AND name LIKE ? ESCAPE '\\' "
        "ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 ELSE 2 END, rowid",
        [cfgmod.like_escape(prefix) + "%"],
    )
    if not objects:
        if file_manifest.get("tables"):
            raise RuntimeError(f"no cloud objects for {stem} slot {slot}")
        fd, tmp = tempfile.mkstemp(suffix=".sqlite3")
        os.close(fd)
        con = sqlite3.connect(tmp, timeout=30)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE IF NOT EXISTS _libsql_empty (id INTEGER PRIMARY KEY)")
        con.execute("DROP TABLE _libsql_empty")
        con.commit()
        con.close()
        return tmp, filename
    cloud_to_orig = {}
    for typ, name, _ in objects:
        if typ == "index" and name.startswith(prefix + "idx__"):
            cloud_to_orig[name] = name[len(prefix) + len("idx__"):]
        elif name.startswith(prefix):
            cloud_to_orig[name] = name[len(prefix):]

    fd, tmp = tempfile.mkstemp(suffix=".sqlite3")
    os.close(fd)
    con = sqlite3.connect(tmp, timeout=30)
    try:
        con.execute("PRAGMA busy_timeout=30000")
        for typ, name, sql in objects:
            orig_name = cloud_to_orig.get(
                name,
                name[len(prefix):] if name.startswith(prefix) else name,
            )
            new_sql = schema.reverse_schema(sql, cloud_to_orig)
            new_sql = schema.replace_identifier(
                new_sql, schema.pattern_for(typ), orig_name
            )
            con.execute(new_sql)
        manifest_tables = file_manifest.get("tables") or {}
        for typ, name, _ in objects:
            if typ != "table":
                continue
            orig = cloud_to_orig.get(name, name[len(prefix):])
            cols = [row[1] for row in con.execute(f"PRAGMA table_info({schema.quote(orig)})").fetchall()]
            if not cols:
                continue
            _, rows = await client.query(cfg, f"SELECT * FROM {schema.quote(name)}", timeout=120)
            expected = manifest_tables.get(orig)
            if expected is not None and len(rows) != int(expected):
                raise RuntimeError(
                    f"row count mismatch {filename}:{orig} cloud={len(rows)} manifest={expected}"
                )
            if rows:
                col_sql = ", ".join(schema.quote(col) for col in cols)
                placeholders = ", ".join("?" for _ in cols)
                con.executemany(
                    f"INSERT INTO {schema.quote(orig)} ({col_sql}) VALUES ({placeholders})",
                    [tuple(row) for row in rows],
                )
        if con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'"
        ).fetchone():
            _, seq_rows = await client.query(
                cfg,
                "SELECT name, seq FROM sqlite_sequence WHERE name LIKE ? ESCAPE '\\'",
                [cfgmod.like_escape(prefix) + "%"],
            )
            for seq_name, seq_val in seq_rows:
                if isinstance(seq_name, str) and seq_name.startswith(prefix):
                    orig_seq_name = seq_name[len(prefix):]
                    con.execute(
                        "DELETE FROM sqlite_sequence WHERE name = ?",
                        (orig_seq_name,),
                    )
                    con.execute(
                        "INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)",
                        (orig_seq_name, int(seq_val)),
                    )
        con.commit()
    except Exception:
        con.close()
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    con.close()
    return tmp, filename


async def pull_all(data_dir=cfgmod.DATA_DIR, namespace=None, only_missing=False):
    cfg = cfgmod.settings()
    if cfg is None:
        raise RuntimeError("LIBSQL_URL/LIBSQL_TOKEN not configured")
    ns = cfgmod.namespace(namespace)
    slot, manifest = await _read_manifest(cfg, ns)

    staged = []
    restored = []
    skipped = []
    try:
        for stem, file_manifest in manifest.items():
            dest_path = os.path.join(data_dir, file_manifest["filename"])
            if only_missing and schema.user_row_count(dest_path) > 0:
                skipped.append(file_manifest["filename"])
                continue
            tmp, filename = await _pull_one_file(cfg, ns, slot, stem, file_manifest)
            staged.append((tmp, filename))
        backup_dir = None
        if staged and not only_missing:
            backup_dir = os.path.join(
                data_dir,
                f".pre-libsql-{int(time.time())}-{os.getpid()}-{id(staged) % 100000}",
            )
            os.makedirs(backup_dir, exist_ok=True)
        for tmp, filename in staged:
            dest_path = os.path.join(data_dir, filename)
            if backup_dir and os.path.exists(dest_path):
                shutil.move(dest_path, os.path.join(backup_dir, filename))
                for suffix in ("-wal", "-shm"):
                    side = dest_path + suffix
                    if os.path.exists(side):
                        shutil.move(side, os.path.join(backup_dir, filename + suffix))
            elif only_missing and os.path.exists(dest_path) and schema.user_row_count(dest_path) == 0:
                for stale in (dest_path, dest_path + "-wal", dest_path + "-shm"):
                    try:
                        os.remove(stale)
                    except OSError:
                        pass
            os.makedirs(os.path.dirname(dest_path) or ".", exist_ok=True)
            os.replace(tmp, dest_path)
            restored.append(filename)
    except Exception:
        for tmp, _ in staged:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        raise
    invalidate_pools()
    log.info("libSQL pull done | ns=%s slot=%s restored=%s skipped=%s", ns, slot, restored, skipped)
    return {"namespace": ns, "slot": slot, "restored": restored, "skipped": skipped}


async def restore_missing(data_dir=cfgmod.DATA_DIR, namespace=None):
    if cfgmod.settings() is None:
        return {"restored": [], "skipped": [], "reason": "not_configured"}
    return await pull_all(data_dir=data_dir, namespace=namespace, only_missing=True)


async def is_stale(namespace=None, max_age_sec=cfgmod.STALE_AGE_SEC):
    cfg = cfgmod.settings()
    if cfg is None:
        return False
    ns = cfgmod.namespace(namespace)
    meta = cfgmod.meta_table(ns)
    try:
        _, rows = await client.query(
            cfg,
            f"SELECT value FROM {schema.quote(meta)} WHERE key = ?",
            [f"{ns}:active"],
        )
        slot = rows[0][0] if rows and rows[0] and rows[0][0] else None
        if not slot:
            return True
        _, prows = await client.query(
            cfg,
            f"SELECT value FROM {schema.quote(meta)} WHERE key = ?",
            [f"{ns}:{slot}:pushed_at"],
        )
        if not prows or not prows[0][0]:
            return True
        return (int(time.time()) - int(prows[0][0])) > int(max_age_sec)
    except Exception:
        return False


def _local_has_state(data_dir):
    return any(schema.user_row_count(path) > 0 for path, _, _ in schema.list_data_files(data_dir))


async def boot_sync(data_dir=cfgmod.DATA_DIR, namespace=None):
    if not cfgmod.enabled():
        return {"skipped": "disabled"}
    try:
        stale = await is_stale(namespace=namespace)
        result = await pull_all(data_dir=data_dir, namespace=namespace, only_missing=True)
        log.info(
            "libSQL boot restore | restored=%s skipped=%s cloud_stale=%s",
            result.get("restored"), result.get("skipped"), stale,
        )
        return result
    except Exception as e:
        log.warning("libSQL boot sync failed | err=%r", e)
        return {"error": repr(e)}


async def push_on_shutdown(timeout_sec=90):
    if not cfgmod.enabled():
        return {"skipped": "disabled"}
    try:
        from utils.libsql.push import push_all
        return await asyncio.wait_for(push_all(), timeout=timeout_sec)
    except asyncio.TimeoutError:
        log.warning("libSQL shutdown push timed out after %ss", timeout_sec)
        return {"error": "timeout"}
    except Exception as e:
        log.warning("libSQL shutdown push failed | err=%r", e)
        return {"error": repr(e)}
