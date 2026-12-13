import base64
import logging

import aiohttp

log = logging.getLogger(__name__)

BATCH_MAX_STMTS = 200
BATCH_MAX_BYTES = 3 * 1024 * 1024


async def pipeline(cfg, requests, baton=None, timeout=120):
    url, token = cfg
    payload = {"requests": requests}
    if baton:
        payload["baton"] = baton
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    client_timeout = aiohttp.ClientTimeout(total=timeout, sock_connect=15, sock_read=timeout)
    async with aiohttp.ClientSession(timeout=client_timeout) as session:
        async with session.post(f"{url}/v2/pipeline", json=payload, headers=headers) as resp:
            body = await resp.json(content_type=None)
            if resp.status >= 400:
                msg = str(body.get("error") or body.get("message") or body)[:300]
                raise RuntimeError(f"libSQL HTTP {resp.status}: {msg}")
    results = body.get("results") or []
    for i, result in enumerate(results):
        if result.get("type") == "error":
            err = result.get("error") or {}
            msg = str(err.get("message") or err)[:300]
            raise RuntimeError(f"libSQL stmt {i} failed: {msg}")
    return body.get("baton"), results


def decode_value(cell):
    if cell is None:
        return None
    kind = cell.get("type")
    if kind == "null":
        return None
    if kind == "blob":
        raw = cell.get("base64") or ""
        if isinstance(raw, bytes):
            raw = raw.decode("ascii")
        padded = raw + "=" * (-len(raw) % 4)
        return base64.b64decode(padded)
    value = cell.get("value")
    if value is None:
        if kind in ("integer", "float"):
            raise RuntimeError("libSQL returned numeric cell without value (possible non-finite)")
        return None
    if kind == "integer":
        return int(value)
    if kind == "float":
        return float(value)
    if kind == "text":
        return value
    raise RuntimeError(f"unknown libSQL value type {kind!r}")


def encode_value(value):
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "integer", "value": "1" if value else "0"}
    if isinstance(value, int):
        return {"type": "integer", "value": str(value)}
    if isinstance(value, float):
        return {"type": "float", "value": value}
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"type": "blob", "base64": base64.b64encode(bytes(value)).decode("ascii")}
    return {"type": "text", "value": str(value)}


def stmt_size(stmt):
    size = len(stmt.get("sql") or "")
    for arg in stmt.get("args") or []:
        size += len(str(arg.get("value") or arg.get("base64") or ""))
    return size


async def run_transaction(cfg, statements, timeout=300):
    baton = None
    wrapped = (
        [{"sql": "PRAGMA foreign_keys=OFF"}, {"sql": "BEGIN"}]
        + list(statements)
        + [{"sql": "COMMIT"}, {"sql": "PRAGMA foreign_keys=ON"}]
    )
    batch = []
    batch_bytes = 0

    async def flush(items):
        nonlocal baton
        if not items:
            return
        reqs = [{"type": "execute", "stmt": stmt} for stmt in items]
        baton, _ = await pipeline(cfg, reqs, baton=baton, timeout=timeout)

    try:
        for stmt in wrapped:
            size = stmt_size(stmt)
            if batch and (len(batch) >= BATCH_MAX_STMTS or batch_bytes + size > BATCH_MAX_BYTES):
                await flush(batch)
                batch = []
                batch_bytes = 0
            batch.append(stmt)
            batch_bytes += size
        await flush(batch)
    except Exception:
        if baton:
            try:
                await pipeline(cfg, [{"type": "close"}], baton=baton, timeout=15)
            except Exception:
                pass
        raise
    if baton:
        try:
            await pipeline(cfg, [{"type": "close"}], baton=baton, timeout=15)
        except Exception:
            pass


async def query(cfg, sql, args=None, timeout=60):
    stmt = {"sql": sql}
    if args is not None:
        stmt["args"] = [encode_value(arg) for arg in args]
    _, results = await pipeline(
        cfg,
        [{"type": "execute", "stmt": stmt}, {"type": "close"}],
        timeout=timeout,
    )
    result = ((results[0].get("response") or {}).get("result") or {})
    cols = [col.get("name") for col in (result.get("cols") or [])]
    rows = [[decode_value(cell) for cell in row] for row in (result.get("rows") or [])]
    return cols, rows
