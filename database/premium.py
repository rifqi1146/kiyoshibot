import os
import sqlite3
import time

from utils.config import OWNER_ID

CACA_DB_PATH = "data/caca.sqlite3"
_PREMIUM_USERS: dict[int, float | None] = {}

def _db():
    os.makedirs("data", exist_ok=True)
    con = sqlite3.connect(CACA_DB_PATH, timeout=30.0)
    con.execute("PRAGMA journal_mode=WAL;")
    con.execute("PRAGMA synchronous=NORMAL;")
    con.execute("PRAGMA busy_timeout=30000;")
    return con

def _ensure_schema(con):
    con.execute("""
        CREATE TABLE IF NOT EXISTS premium_users (
            user_id INTEGER PRIMARY KEY,
            added_at REAL NOT NULL
        )
    """)
    try:
        con.execute("ALTER TABLE premium_users ADD COLUMN expires_at REAL")
    except sqlite3.OperationalError:
        pass

def _active(expires_at, now: float) -> bool:
    return expires_at is None or float(expires_at) > now

def init_premium_db():
    global _PREMIUM_USERS
    con = _db()
    try:
        _ensure_schema(con)
        con.commit()
        rows = con.execute("SELECT user_id, expires_at FROM premium_users").fetchall()
        now = time.time()
        _PREMIUM_USERS = {
            int(r[0]): (float(r[1]) if r[1] is not None else None)
            for r in rows
            if r and r[0] is not None and _active(r[1], now)
        }
    finally:
        con.close()

def _table_exists() -> bool:
    con = _db()
    try:
        cur = con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='premium_users' LIMIT 1")
        return cur.fetchone() is not None
    finally:
        con.close()

def init_if_needed():
    if not _PREMIUM_USERS:
        init_premium_db()

def premium_add(user_id: int, days: int | None = None):
    uid = int(user_id)
    if uid in OWNER_ID:
        return
    init_if_needed()
    now = time.time()
    expires_at = None if days is None else now + int(days) * 86400
    con = _db()
    try:
        _ensure_schema(con)
        current = con.execute("SELECT expires_at FROM premium_users WHERE user_id=?", (uid,)).fetchone()
        if expires_at is not None and current and current[0] is not None:
            expires_at = max(float(current[0]), expires_at)
        elif current and current[0] is None and expires_at is not None:
            expires_at = None
        con.execute(
            "INSERT INTO premium_users (user_id, added_at, expires_at) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET expires_at=excluded.expires_at",
            (uid, float(now), expires_at),
        )
        con.commit()
        _PREMIUM_USERS[uid] = expires_at
    finally:
        con.close()

def premium_del(user_id: int):
    uid = int(user_id)
    init_if_needed()
    if uid in OWNER_ID:
        return
    con = _db()
    try:
        _ensure_schema(con)
        con.execute("DELETE FROM premium_users WHERE user_id=?", (uid,))
        con.commit()
        _PREMIUM_USERS.pop(uid, None)
    finally:
        con.close()

def premium_expiry(user_id: int) -> float | None:
    uid = int(user_id)
    if uid in OWNER_ID:
        return None
    init_if_needed()
    return _PREMIUM_USERS.get(uid)

def premium_list() -> list[int]:
    init_if_needed()
    now = time.time()
    con = _db()
    try:
        _ensure_schema(con)
        rows = con.execute("SELECT user_id, expires_at FROM premium_users ORDER BY added_at DESC").fetchall()
        db_ids = [
            int(r[0]) for r in rows
            if r and r[0] is not None and int(r[0]) not in OWNER_ID and _active(r[1], now)
        ]
        return list(dict.fromkeys([*OWNER_ID, *db_ids]))
    finally:
        con.close()

def premium_load_set() -> set[int]:
    init_if_needed()
    con = _db()
    try:
        _ensure_schema(con)
        rows = con.execute("SELECT user_id, expires_at FROM premium_users").fetchall()
        now = time.time()
        db_ids = {int(r[0]) for r in rows if r and r[0] is not None and _active(r[1], now)}
        return db_ids | {int(x) for x in OWNER_ID}
    finally:
        con.close()

def is_premium(user_id: int, cache=None) -> bool:
    uid = int(user_id)
    if uid in OWNER_ID:
        return True
    init_if_needed()
    expires_at = None
    if isinstance(cache, dict) and uid in cache:
        expires_at = cache[uid]
    elif uid in _PREMIUM_USERS:
        expires_at = _PREMIUM_USERS[uid]
    else:
        return False
    return _active(expires_at, time.time())

def init():
    init_premium_db()

def add(uid: int, days: int | None = None):
    premium_add(uid, days)

def remove(uid: int):
    premium_del(uid)

def list_users() -> list[int]:
    return premium_list()

def check(uid: int) -> bool:
    init_if_needed()
    return is_premium(uid)

def cache_set() -> set[int]:
    return premium_load_set()

def load_set() -> set[int]:
    return premium_load_set()
