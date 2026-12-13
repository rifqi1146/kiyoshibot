import logging
import os
import sys

from telegram import Update
from telegram.ext import ContextTypes

from utils.config import OWNER_ID

log = logging.getLogger(__name__)


async def restart_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or int(user.id) not in OWNER_ID:
        return

    await update.message.reply_text(
        "<b>Restarting bot...</b>",
        parse_mode="HTML"
    )

    try:
        from utils import libsql
        if libsql.enabled():
            result = await libsql.push_on_shutdown(timeout_sec=120)
            log.info("libSQL pre-restart push | %s", result)
    except Exception:
        log.exception("Failed to push data to libSQL before restart")

    sys.stdout.flush()
    sys.stderr.flush()

    os.execv(sys.executable, [sys.executable] + sys.argv)
