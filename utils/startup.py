import asyncio
import logging

from handlers.asupan import (
    send_asupan_once,
    load_asupan_groups,
    load_autodel_groups,
)
from utils.config import LOG_CHAT_ID
from utils import ai_memory, groq_memory
from handlers import welcome
from handlers.nsfw import nsfw_db_init
from handlers.backup import start_auto_backup, stop_auto_backup
from database import premium
from handlers import caca
from handlers.dl.sweeper import start_downloads_sweeper
from utils import scrapling_browser

log = logging.getLogger(__name__)


def _log_background_result(task: asyncio.Task, name: str):
    try:
        task.result()
    except asyncio.CancelledError:
        log.debug("%s cancelled", name)
    except Exception as e:
        log.exception("%s failed | err=%r", name, e)


def _create_background_task(app, coro, name: str):
    if getattr(app, "running", False):
        task = app.create_task(coro)
    else:
        try:
            task = asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            task = asyncio.create_task(coro)
    tasks = app.bot_data.setdefault("_background_tasks", set())
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    task.add_done_callback(lambda t: _log_background_result(t, name))
    return task

async def _startup_asupan(app):
    await asyncio.sleep(2)
    if not LOG_CHAT_ID:
        log.warning("Startup asupan skipped: LOG_CHAT_ID kosong")
        return
    await send_asupan_once(app.bot)
    log.info("✓ Asupan startup sent")


async def startup_tasks(app):
    try:
        from utils import libsql
        result = await libsql.boot_sync()
        log.info("libSQL boot sync | %s", result)
    except Exception:
        log.exception("libSQL boot sync failed")
    try:
        from database.asupan_db import init_asupan_storage
        init_asupan_storage()
        log.info("✓ Asupan DB initialized")
    except Exception:
        log.exception("Asupan DB init failed")
    try:
        nsfw_db_init()
        log.info("✓ NSFW DB initialized")
    except Exception:
        log.exception("NSFW DB init failed")
    try:
        welcome.init_welcome_db()
        log.info("✓ Welcome DB initialized")
    except Exception:
        log.exception("Welcome DB init failed")
    try:
        load_asupan_groups()
        log.info("✓ Asupan groups loaded")
    except Exception:
        log.exception("Asupan groups load failed")
    try:
        load_autodel_groups()
        log.info("✓ Autodel groups loaded")
    except Exception:
        log.exception("Autodel groups load failed")
    try:
        welcome.WELCOME_ENABLED_CHATS = welcome.load_welcome_chats()
        log.info("✓ Welcome-enabled chats loaded: %s", len(welcome.WELCOME_ENABLED_CHATS))
    except Exception:
        log.exception("Welcome chats load failed")
        welcome.WELCOME_ENABLED_CHATS = set()
    try:
        welcome.VERIFIED_USERS = welcome.load_verified()
        log.info("✓ Verified users cache loaded for %s chats", len(welcome.VERIFIED_USERS))
    except Exception:
        log.exception("Verified users load failed")
        welcome.VERIFIED_USERS = {}
    try:
        await welcome.restore_pending_verifications(app)
        log.info("✓ Pending welcome verifications restored")
    except Exception:
        log.exception("Welcome verify restore failed")
    try:
        premium.init()
        log.info("✓ Premium cache initialized")
    except Exception:
        log.exception("Premium init failed")
    try:
        caca.init_background()
        log.info("✓ Caca background initialized")
    except Exception:
        log.exception("Caca init failed")
    try:
        await ai_memory.init()
        await ai_memory.cleanup()
        log.info("✓ AI memory DB initialized")
    except Exception:
        log.exception("AI memory DB init failed")
    try:
        await groq_memory.init()
        await groq_memory.cleanup()
        log.info("✓ Groq memory DB initialized")
    except Exception:
        log.exception("Groq memory DB init failed")
    try:
        start_auto_backup(app)
        log.info("✓ Auto backup scheduler initialized")
    except Exception:
        log.exception("Auto backup init failed")
    try:
        from utils.libsql import start_sync
        start_sync(app)
        log.info("✓ libSQL sync scheduler initialized")
    except Exception:
        log.exception("libSQL sync init failed")
    _create_background_task(app, _startup_asupan(app), "Startup asupan")
    _create_background_task(app, start_downloads_sweeper(), "Downloads sweeper")

    async def _warmup():
        await asyncio.to_thread(scrapling_browser.warmup_browser)
        log.info("✓ Scrapling browser warmed up")

    _create_background_task(app, _warmup(), "Scrapling warmup")

    async def _warmup_tiktokapi():
        from handlers.asupan import tiktoksource
        if not tiktoksource.configured():
            log.info("tiktok search disabled, using tikwm")
            return
        ok = await tiktoksource.warmup()
        log.info("✓ tiktok search source %s", "ready" if ok else "NOT ready")

    _create_background_task(app, _warmup_tiktokapi(), "tiktokapi warmup")

    async def _warmup_instagram():
        from handlers.dl.instagram import warmup_instagram_session
        ok = await warmup_instagram_session()
        log.info("✓ Instagram session %s", "ready" if ok else "NOT ready")

    _create_background_task(app, _warmup_instagram(), "Instagram warmup")
    try:
        from database import vps_db
        vps_db.init_db()
        from handlers.vps import start_vps_sweeper
        from handlers.vps import accounts as vps_accounts
        vps_accounts.load_base_state()
        start_vps_sweeper(app)
        log.info("✓ VPS DB & sweeper initialized")
    except Exception:
        log.exception("VPS initialization failed")
    log.info("✓ Startup background tasks scheduled")


async def shutdown_background_tasks(app):
    try:
        await stop_auto_backup(app)
    except Exception:
        log.exception("Failed to stop auto backup task")
    try:
        from utils.libsql import stop_sync
        await stop_sync(app)
    except Exception:
        log.exception("Failed to stop libSQL sync task")
    tasks = list(app.bot_data.get("_background_tasks", ()))
    for task in tasks:
        if task and not task.done():
            task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    try:
        from handlers.asupan import fetcher as asupan_fetcher
        refill_task = getattr(asupan_fetcher, "_DEFAULT_REFILL_TASK", None)
        if refill_task and not refill_task.done():
            refill_task.cancel()
            try:
                await refill_task
            except asyncio.CancelledError:
                pass
        asupan_fetcher._DEFAULT_REFILL_TASK = None
    except Exception:
        log.exception("Failed to stop asupan refill task")