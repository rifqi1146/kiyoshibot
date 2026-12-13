from telegram import Update
from telegram.ext import MessageHandler, ChatMemberHandler, TypeHandler, ContextTypes, filters

from handlers.blacklist import blacklist_message_gate
from handlers.broadcast import broadcast_cmd
from handlers.caca import caca_cmd
from handlers.vps.account_cmd import account_input_handler
from handlers.vps.firewall import firewall_input_handler
from handlers.ai.billing import aibill_text_handler
from handlers.collector import collect_chat
from handlers.delete import reply_del_handler
from handlers.dl.router import auto_dl_detect
from handlers.prefix_dollar import dollar_router
from handlers.susunkata import susunkata_answer_handler
from handlers.welcome import welcome_handler, welcome_chat_member_handler
from utils.caca_memory import get_last_anchor as caca_db_get_last_anchor
from utils.caca_memory import has_last_message_id as caca_db_has_last_message_id
from utils.logger import log_commands
from utils.recent_messages import remember as remember_recent_message
from utils.stop_draft import stopped_generation_handler
from utils.user_collector import user_collector
from handlers.ask.ask import ask_cmd as ai_cmd
from utils.ai_memory import get_last_anchor as ai_db_get_last_anchor
from utils.ai_memory import has_last_message_id as ai_db_has_last_message_id
from handlers.groq import groq_query
from utils.groq_memory import get_last_anchor as groq_db_get_last_anchor
from utils.groq_memory import has_last_message_id as groq_db_has_last_message_id
from handlers.asahotak import asahotak_answer_handler

AI_REPLY_FILTER = (
    filters.REPLY
    & (
        filters.TEXT
        | filters.CAPTION
        | filters.PHOTO
        | filters.Document.ALL
        | filters.Sticker.ALL
    )
    & ~filters.COMMAND
)

BROADCAST_CAPTION_FILTER = (
    filters.CAPTION
    & (filters.PHOTO | filters.VIDEO)
    & filters.CaptionRegex(r"(?i)^/broadcast(?:@[A-Za-z0-9_]+)?(?:\s|$)")
)

CACA_CAPTION_FILTER = (
    filters.CAPTION
    & (filters.PHOTO | filters.Document.ALL | filters.Sticker.ALL)
    & filters.CaptionRegex(r"(?i)^/(?:caca|chai|sayang)\b")
)

ASK_CAPTION_FILTER = (
    filters.CAPTION
    & filters.Document.ALL
    & filters.CaptionRegex(r"(?i)^/ask(?:@[A-Za-z0-9_]+)?(?:\s|$)")
)

async def ai_reply_router(update, context):
    msg = update.message
    if not msg or not msg.reply_to_message or not msg.from_user:
        return

    target = msg.reply_to_message
    target_user = getattr(target, "from_user", None)
    if not target_user or not getattr(target_user, "is_bot", False):
        return

    bot_id = getattr(getattr(context, "bot", None), "id", None)
    if bot_id and target_user.id != bot_id:
        return

    user_id = msg.from_user.id
    reply_mid = target.message_id
    chat_id = getattr(msg, "chat_id", None)

    groq_mid, groq_chat = await groq_db_get_last_anchor(user_id)
    if groq_mid == reply_mid and (groq_chat is None or groq_chat == chat_id):
        return await groq_query(update, context)

    caca_mid, caca_chat = await caca_db_get_last_anchor(user_id)
    if caca_mid == reply_mid and (caca_chat is None or caca_chat == chat_id):
        return await caca_cmd(update, context)

    ai_mid, ai_chat = await ai_db_get_last_anchor(user_id)
    if ai_mid == reply_mid and (ai_chat is None or ai_chat == chat_id):
        return await ai_cmd(update, context)

    if await groq_db_has_last_message_id(reply_mid, chat_id):
        return await msg.reply_text(
            "😒 Who are you?\n"
            "I haven't talked to you yet.\n"
            "Use /groq first.",
            parse_mode="HTML"
        )

    if await ai_db_has_last_message_id(reply_mid, chat_id):
        return await msg.reply_text(
            "😒 Who are you?\n"
            "I haven't talked to you yet.\n"
            "Use /ask first.",
            parse_mode="HTML"
        )

    if await caca_db_has_last_message_id(reply_mid, chat_id):
        return await msg.reply_text(
            "😒 Who are you?\n"
            "I haven't talked to you yet.\n"
            "Use /caca first.",
            parse_mode="HTML"
        )
    return

async def recent_message_recorder(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if msg and msg.chat_id:
        remember_recent_message(msg.chat_id, msg)
        reply = getattr(msg, "reply_to_message", None)
        if reply:
            remember_recent_message(msg.chat_id, reply)


def register_messages(app):
    app.add_handler(
        MessageHandler(filters.ALL, blacklist_message_gate),
        group=-100,
    )
    app.add_handler(
        MessageHandler(BROADCAST_CAPTION_FILTER, broadcast_cmd),
        group=-97,
    )
    app.add_handler(
        MessageHandler(filters.TEXT | filters.CAPTION, aibill_text_handler),
        group=-96,
    )
    app.add_handler(
        MessageHandler(filters.TEXT | filters.CAPTION, account_input_handler),
        group=-96,
    )
    app.add_handler(
        MessageHandler(filters.TEXT | filters.CAPTION, firewall_input_handler),
        group=-89,
    )
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, auto_dl_detect),
        group=-90,
    )

    app.add_handler(
        MessageHandler(filters.REPLY & filters.TEXT & ~filters.COMMAND, asahotak_answer_handler),
        group=-4,
    )
    app.add_handler(
        MessageHandler(filters.REPLY & filters.TEXT & ~filters.COMMAND, susunkata_answer_handler),
        group=-3,
    )
    app.add_handler(
        MessageHandler(AI_REPLY_FILTER, ai_reply_router),
        group=-2,
    )
    app.add_handler(
        MessageHandler(CACA_CAPTION_FILTER, caca_cmd),
        group=-2,
    )
    app.add_handler(
        MessageHandler(ASK_CAPTION_FILTER, ai_cmd),
        group=-2,
    )
    app.add_handler(
        MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, welcome_handler),
        group=2,
    )
    app.add_handler(
        ChatMemberHandler(welcome_chat_member_handler, ChatMemberHandler.CHAT_MEMBER),
        group=2,
    )
    app.add_handler(
        MessageHandler(filters.TEXT & filters.REPLY, reply_del_handler),
        group=3,
    )
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, dollar_router),
        group=4,
    )
    app.add_handler(
        MessageHandler(filters.ALL, collect_chat, block=False),
        group=50,
    )
    app.add_handler(
        MessageHandler(filters.ALL & ~filters.COMMAND, user_collector, block=False),
        group=51,
    )
    app.add_handler(
        MessageHandler(filters.ALL, recent_message_recorder, block=False),
        group=52,
    )
    app.add_handler(
        MessageHandler(filters.ALL, log_commands, block=False),
        group=100,
    )
    app.add_handler(
        TypeHandler(Update, stopped_generation_handler),
        group=101,
    )
