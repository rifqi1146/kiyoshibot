import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from database import premium
from handlers.payment import qris
from utils import kiyoshipay
from utils.config import OWNER_ID, PREMIUM_PRICE

log = logging.getLogger(__name__)

PRODUCT = "premium"
DEEPLINK_ARG = "buypremium"

async def buypremium_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return

    if chat.type in ("group", "supergroup") or int(chat.id) < 0:
        return await msg.reply_text(
            "<b>Buy Premium</b>\n\n"
            "To create your private QRIS invoice safely, continue in the bot's direct message.\n\n"
            "Tap the button below to start.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    "Buy Premium via QRIS",
                    callback_data=f"qris:open:{PRODUCT}:{user.id}",
                )]
            ]),
            disable_web_page_preview=True,
        )

    await _start(update, context, user_id=user.id, chat_id=chat.id)

async def buypremium_pm_direct(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat:
        return
    await _start(update, context, user_id=user.id, chat_id=chat.id)

async def _start(update: Update, context: ContextTypes.DEFAULT_TYPE, *, user_id: int, chat_id: int):
    msg = update.effective_message
    if not msg:
        return

    if premium.is_premium(user_id):
        extra = " (Owner)" if int(user_id) in OWNER_ID else ""
        return await msg.reply_text(
            f"<b>Your account is already PREMIUM{extra}.</b>\n\n"
            "You already have unlimited access to every feature.\n"
            "Use /premiumbenefit to see the full list.",
            parse_mode="HTML",
        )

    await qris.create_invoice(
        update, context,
        product=PRODUCT,
        price=kiyoshipay.MIN_AMOUNT if PREMIUM_PRICE < kiyoshipay.MIN_AMOUNT else PREMIUM_PRICE,
        user_id=user_id,
        chat_id=chat_id,
    )
