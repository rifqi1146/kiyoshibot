import asyncio
import logging
import os

from utils.libsql import config

log = logging.getLogger(__name__)

MAX_CONSECUTIVE_FAILURES = 3


async def _sync_loop(app):
    failures = 0
    try:
        await asyncio.sleep(15)
        while True:
            try:
                from utils.libsql.push import push_all
                summary = await push_all(timeout=300)
                failures = 0
                log.info(
                    "libSQL auto-sync ok | files=%s rows=%s slot=%s",
                    summary["files"], summary["rows"], summary["slot"],
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                failures += 1
                log.warning(
                    "libSQL auto-sync failed (%s/%s) | err=%r",
                    failures, MAX_CONSECUTIVE_FAILURES, e,
                )
                if failures >= MAX_CONSECUTIVE_FAILURES:
                    try:
                        await app.bot.send_message(
                            chat_id=int(os.getenv("LOG_CHAT_ID") or 0),
                            text=f"libSQL auto-sync failing ({failures} consecutive): {e}",
                        )
                    except Exception:
                        pass
                    failures = 0
            await asyncio.sleep(config.interval_sec())
    except asyncio.CancelledError:
        log.info("libSQL sync loop cancelled")
        raise


def start_sync(app):
    if not config.enabled():
        log.info("libSQL sync disabled (not configured)")
        return None
    existing = app.bot_data.get("libsql_sync_task")
    if existing and not existing.done():
        return existing
    task = asyncio.create_task(_sync_loop(app))
    app.bot_data["libsql_sync_task"] = task
    log.info("libSQL sync loop started | interval=%ss", config.interval_sec())
    return task


async def stop_sync(app):
    task = app.bot_data.pop("libsql_sync_task", None)
    if task and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
