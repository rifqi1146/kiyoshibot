import math
import os
import re
import sqlite3
import tempfile

from utils.libsql.config import _san

CREATE_TABLE_RE = re.compile(
    r"^(\s*CREATE\s+(?:TEMP\s+|TEMPORARY\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?)"
    r"(\"(?:[^\"]|\"\")*\"|\[[^\]]*\]|`[^`]*`|[A-Za-z_][\w$]*)",
    re.I,
)
CREATE_INDEX_RE = re.compile(
    r"^(\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?)"
    r"(\"(?:[^\"]|\"\")*\"|\[[^\]]*\]|`[^`]*`|[A-Za-z_][\w$]*)",
    re.I,
)
CREATE_OBJ_RE = re.compile(
    r"^(\s*CREATE\s+(?:TEMP\s+|TEMPORARY\s+)?(?:VIEW|TRIGGER)\s+(?:IF\s+NOT\s+EXISTS\s+)?)"
    r"(\"(?:[^\"]|\"\")*\"|\[[^\]]*\]|`[^`]*`|[A-Za-z_][\w$]*)",
    re.I,
)


def quote(name):
    return '"' + str(name).replace('"', '""') + '"'


def replace_identifier(sql, pattern, new_name):
    def repl(match):
        return match.group(1) + quote(new_name)
    new_sql, count = pattern.subn(repl, sql, count=1)
    return new_sql if count else sql


def replace_bare(sql, mapping):
    if not mapping:
        return sql
    names = sorted(mapping.keys(), key=len, reverse=True)
    pattern = re.compile(
        r"(?<![\w$])(" + "|".join(re.escape(name) for name in names) + r")(?![\w$])"
    )
    return pattern.sub(lambda match: quote(mapping[match.group(1)]), sql)


def replace_quoted(sql, mapping):
    if not mapping:
        return sql
    for old, new in sorted(mapping.items(), key=lambda item: len(item[0]), reverse=True):
        sql = sql.replace(quote(old), quote(new))
        sql = sql.replace("[" + old + "]", quote(new))
        sql = sql.replace("`" + old + "`", quote(new))
    return sql


def forward_schema(sql, kind, own_new, table_map, index_map):
    if kind == "table":
        sql = replace_identifier(sql, CREATE_TABLE_RE, own_new)
    elif kind == "index":
        sql = replace_identifier(sql, CREATE_INDEX_RE, own_new)
    else:
        sql = replace_identifier(sql, CREATE_OBJ_RE, own_new)
    sql = replace_quoted(sql, table_map)
    sql = replace_quoted(sql, index_map)
    sql = replace_bare(sql, table_map)
    return sql


def reverse_schema(sql, cloud_to_orig):
    sql = replace_quoted(sql, cloud_to_orig)
    sql = replace_bare(sql, cloud_to_orig)
    return sql


def pattern_for(kind):
    if kind == "table":
        return CREATE_TABLE_RE
    if kind == "index":
        return CREATE_INDEX_RE
    return CREATE_OBJ_RE


def sql_literal(value):
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return "NULL"
        if math.isinf(value):
            return "9e999" if value > 0 else "-9e999"
        return repr(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "X'" + bytes(value).hex() + "'"
    return "'" + str(value).replace("'", "''") + "'"


def user_row_count(path):
    if not os.path.isfile(path):
        return 0
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    except Exception:
        return 0
    total = 0
    try:
        tables = [
            row[0]
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        for table in tables:
            try:
                total += con.execute(f"SELECT COUNT(*) FROM {quote(table)}").fetchone()[0]
            except Exception:
                continue
    finally:
        con.close()
    return total


def has_user_tables(path):
    if not os.path.isfile(path):
        return False
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
        try:
            row = con.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchone()
            return bool(row and row[0] > 0)
        finally:
            con.close()
    except Exception:
        return False


def list_data_files(data_dir):
    out = []
    if not os.path.isdir(data_dir):
        return out
    for name in sorted(os.listdir(data_dir)):
        full = os.path.join(data_dir, name)
        if not os.path.isfile(full):
            continue
        if name.endswith(".sqlite3") or name == "bot.db":
            stem = name[:-len(".sqlite3")] if name.endswith(".sqlite3") else "bot"
            out.append((full, name, _san(stem)))
    return out


def snapshot_db(path):
    fd, tmp = tempfile.mkstemp(suffix=".sqlite3")
    os.close(fd)
    src = sqlite3.connect(path, timeout=30)
    try:
        src.execute("PRAGMA busy_timeout=30000")
        dst = sqlite3.connect(tmp, timeout=30)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    return tmp


def read_snapshot(tmp):
    con = sqlite3.connect(tmp, timeout=30)
    try:
        con.execute("PRAGMA busy_timeout=30000")
        objects = con.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
            "ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 ELSE 2 END, rowid"
        ).fetchall()
        table_cols = {}
        table_rows = {}
        for typ, tname, _, _ in objects:
            if typ != "table":
                continue
            cols = [row[1] for row in con.execute(f"PRAGMA table_info({quote(tname)})").fetchall()]
            table_cols[tname] = cols
            col_sql = ", ".join(quote(col) for col in cols)
            table_rows[tname] = con.execute(f"SELECT {col_sql} FROM {quote(tname)}").fetchall()
        sequences = []
        if con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'"
        ).fetchone():
            sequences = con.execute("SELECT name, seq FROM sqlite_sequence").fetchall()
        return objects, table_cols, table_rows, sequences
    finally:
        con.close()
