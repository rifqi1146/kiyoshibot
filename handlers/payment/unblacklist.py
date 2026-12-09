import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from database import blacklist_db
from handlers.payment import qris
from utils.config import RM_BLACKLIST_PRICE

log = logging.getLogger(__name__)

PRODUCT = "unblacklist"
DEEPLINK_ARG = "rmblacklistme"

async def rmblacklistme_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return

    if chat.type in ("group", "supergroup") or int(chat.id) < 0:
        return await msg.reply_text(
            "<b>Blacklist Removal</b>\n\n"
            "To pay for your blacklist removal safely, continue in the bot's direct message.\n\n"
            "Tap the button below to start.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    "Remove My Blacklist",
                    callback_data=f"qris:open:{PRODUCT}:{user.id}",
                )]
            ]),
            disable_web_page_preview=True,
        )

    await _start(update, context, user_id=user.id, chat_id=chat.id)

async def rmblacklistme_pm_direct(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat:
        return
    await _start(update, context, user_id=user.id, chat_id=chat.id)

async def _start(update: Update, context: ContextTypes.DEFAULT_TYPE, *, user_id: int, chat_id: int):
    msg = update.effective_message
    if not msg:
        return

    if not blacklist_db.is_blacklisted(user_id):
        return await msg.reply_text(
            "<b>You are not blacklisted.</b>\n\n"
            "This command only removes an active blacklist. You already have full access to the bot.",
            parse_mode="HTML",
        )

    await qris.create_invoice(
        update, context,
        product=PRODUCT,
        price=RM_BLACKLIST_PRICE,
        user_id=user_id,
        chat_id=chat_id,
    )
