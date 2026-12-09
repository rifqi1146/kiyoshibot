import time
import uuid
import asyncio
from collections import OrderedDict

from telegram import (
    InputMediaPhoto,
    InputMediaVideo,
    Update,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from telegram.ext import ApplicationHandlerStop, ContextTypes
from telegram.error import RetryAfter
from utils.config import OWNER_ID
from utils.recent_messages import get_media_group, remember as remember_recent_message
from database.db import db_session

BROADCAST_DB = "data/broadcast.sqlite3"
BROADCAST_PENDING = {}
_SEEN_MEDIA_GROUPS: "OrderedDict[tuple[int, str], float]" = OrderedDict()

ALBUM_WAIT_SEC = 2.5
ALBUM_STABLE_SEC = 0.35
ALBUM_MAX_ITEMS = 10


def _db_init():
    with db_session(BROADCAST_DB) as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS broadcast_users (
                chat_id INTEGER PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 1,
                updated_at REAL NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS broadcast_groups (
                chat_id INTEGER PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 1,
                updated_at REAL NOT NULL
            )
        """)
        con.commit()


def _get_targets_sync(mode: str) -> list[int]:
    with db_session(BROADCAST_DB) as con:
        if mode == "users":
            rows = con.execute(
                "SELECT chat_id FROM broadcast_users WHERE enabled=1"
            ).fetchall()
            return [int(r[0]) for r in rows if r and r[0] is not None]
        if mode == "groups":
            rows = con.execute(
                "SELECT chat_id FROM broadcast_groups WHERE enabled=1"
            ).fetchall()
            return [int(r[0]) for r in rows if r and r[0] is not None]
        rows = con.execute(
            "SELECT chat_id FROM broadcast_users WHERE enabled=1 "
            "UNION SELECT chat_id FROM broadcast_groups WHERE enabled=1"
        ).fetchall()
        return [int(r[0]) for r in rows if r and r[0] is not None]


async def _get_targets(mode: str) -> list[int]:
    return await asyncio.to_thread(_get_targets_sync, mode)


def _broadcast_keyboard(bid: str):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Send Users", callback_data=f"broadcast:send:users:{bid}"),
            InlineKeyboardButton("Send Groups", callback_data=f"broadcast:send:groups:{bid}"),
        ],
        [
            InlineKeyboardButton("Send All", callback_data=f"broadcast:send:all:{bid}"),
            InlineKeyboardButton("Cancel", callback_data=f"broadcast:cancel:{bid}"),
        ]
    ])


def _cleanup_pending(max_age: int = 3600):
    now = time.time()
    expired = [
        key for key, value in BROADCAST_PENDING.items()
        if now - float(value.get("ts", 0)) > max_age
    ]
    for key in expired:
        BROADCAST_PENDING.pop(key, None)


def _mode_label(mode: str) -> str:
    if mode == "users":
        return "Users Only"
    if mode == "groups":
        return "Groups Only"
    return "All Targets"


def _extract_broadcast_text(msg) -> str:
    raw_text = (msg.text or msg.caption or "").strip()

    if raw_text.lower().startswith("/broadcast"):
        parts = raw_text.split(None, 1)
        raw_text = parts[1] if len(parts) > 1 else ""
    elif getattr(msg, "caption", None):
        raw_text = msg.caption.strip()

    return raw_text.strip()


def _media_item(msg) -> dict | None:
    if getattr(msg, "photo", None):
        return {"type": "photo", "file_id": msg.photo[-1].file_id}
    if getattr(msg, "video", None):
        return {"type": "video", "file_id": msg.video.file_id}
    return None


async def _collect_album(chat_id: int, media_group_id: str | None) -> list:
    if not media_group_id:
        return []

    deadline = time.time() + ALBUM_WAIT_SEC
    last_count = 0
    stable_since = time.time()

    while time.time() < deadline:
        count = len(get_media_group(chat_id, media_group_id))
        if count != last_count:
            last_count = count
            stable_since = time.time()
        elif last_count and (time.time() - stable_since) >= ALBUM_STABLE_SEC:
            break
        await asyncio.sleep(0.15)

    return get_media_group(chat_id, media_group_id)[:ALBUM_MAX_ITEMS]


def _album_members(chat_id, media_group_id, source) -> list:
    members = get_media_group(chat_id, media_group_id)
    source_mid = getattr(source, "message_id", None)
    if source_mid is not None and not any(getattr(m, "message_id", None) == source_mid for m in members):
        members = [*members, source]
    members.sort(key=lambda m: getattr(m, "message_id", 0) or 0)
    return members[:ALBUM_MAX_ITEMS]


def _claim_media_group(chat_id: int, media_group_id: str | None) -> bool:
    if not media_group_id:
        return True
    key = (int(chat_id), str(media_group_id))
    now = time.time()
    while _SEEN_MEDIA_GROUPS and len(_SEEN_MEDIA_GROUPS) > 128:
        _SEEN_MEDIA_GROUPS.popitem(last=False)
    prev = _SEEN_MEDIA_GROUPS.get(key)
    if prev is not None and (now - prev) < 30:
        return False
    _SEEN_MEDIA_GROUPS[key] = now
    return True


def _inherited_caption(members: list) -> str:
    for m in members:
        cap = (getattr(m, "caption_html", None) or getattr(m, "caption", None) or "").strip()
        if cap:
            return cap
    return ""


async def _extract_broadcast_payload(msg):
    text = _extract_broadcast_text(msg)
    source = msg
    is_reply = False

    if not _media_item(msg) and getattr(msg, "reply_to_message", None):
        source = msg.reply_to_message
        is_reply = True

    group_id = getattr(source, "media_group_id", None)
    if group_id:
        if not is_reply:
            remember_recent_message(msg.chat_id, msg)
            await _collect_album(getattr(source, "chat_id", None), group_id)
        members = _album_members(getattr(source, "chat_id", None), group_id, source)
    else:
        members = [source]

    if not text and is_reply:
        text = _inherited_caption(members)

    items = [item for item in (_media_item(m) for m in members) if item]

    if len(items) >= 2:
        return {"kind": "album", "items": items, "text": text}

    single = items[0] if items else _media_item(source)
    if single:
        return {"kind": single["type"], "file_id": single["file_id"], "text": text}

    return {"kind": "text", "text": text}


def _album_media(items: list, text: str) -> list:
    media = []
    for idx, item in enumerate(items):
        caption = text if idx == 0 else None
        kwargs = {"media": item["file_id"]}
        if caption:
            kwargs["caption"] = caption
            kwargs["parse_mode"] = "HTML"
        if item["type"] == "video":
            media.append(InputMediaVideo(**kwargs))
        else:
            media.append(InputMediaPhoto(**kwargs))
    return media


async def _send_payload(bot, chat_id: int, payload: dict):
    kind = payload.get("kind", "text")
    text = payload.get("text", "") or ""

    if kind == "album":
        await bot.send_media_group(
            chat_id=chat_id,
            media=_album_media(payload["items"], text),
            disable_notification=True,
        )
        return

    if kind == "photo":
        await bot.send_photo(
            chat_id=chat_id,
            photo=payload["file_id"],
            caption=text or None,
            parse_mode="HTML",
            disable_notification=True,
        )
        return

    if kind == "video":
        await bot.send_video(
            chat_id=chat_id,
            video=payload["file_id"],
            caption=text or None,
            parse_mode="HTML",
            disable_notification=True,
        )
        return

    await bot.send_message(
        chat_id=chat_id,
        text=text,
        parse_mode="HTML",
        disable_web_page_preview=True,
        disable_notification=True,
    )


def _payload_summary(payload: dict) -> str:
    kind = payload.get("kind", "text")
    if kind == "album":
        return f"Album ({len(payload.get('items') or [])} media)"
    if kind == "photo":
        return "Photo"
    if kind == "video":
        return "Video"
    return "Text"


async def _edit_preview_message(message, payload: dict, mode: str | None = None, finished: tuple[int, int] | None = None):
    kind = payload.get("kind", "text")
    text = payload.get("text", "") or ""

    header = "<b>Broadcast Preview</b>"
    if mode:
        header = "<b>Broadcast started...</b>"
    if finished:
        sent, failed = finished
        header = (
            "<b>Broadcast finished</b>\n\n"
            f"<b>Target:</b> {_mode_label(mode)}\n"
            f"Sent: <b>{sent}</b>\n"
            f"Failed: <b>{failed}</b>"
        )

    if kind in ("photo", "video"):
        caption_parts = [header]
        if mode and not finished:
            caption_parts.append(f"<b>Target:</b> {_mode_label(mode)}")
        if text:
            caption_parts.append(text)
        if not mode and not finished:
            caption_parts.append("<i>This message has not been sent yet.</i>\n<i>Select target below.</i>")
        caption = "\n\n".join(caption_parts)

        await message.edit_caption(
            caption=caption,
            parse_mode="HTML",
            reply_markup=None if mode or finished else _broadcast_keyboard(payload["bid"]),
        )
        return

    text_parts = [header]
    if mode and not finished:
        text_parts.append(f"<b>Target:</b> {_mode_label(mode)}")
    if kind == "album":
        text_parts.append(f"<b>Attachment:</b> {_payload_summary(payload)}")
    if text:
        text_parts.append(text)
    if not mode and not finished:
        text_parts.append("<i>This message has not been sent yet.</i>\n<i>Select target below.</i>")

    final_text = "\n\n".join(text_parts)
    await message.edit_text(
        final_text,
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=None if mode or finished else _broadcast_keyboard(payload["bid"]),
    )


async def _send_preview(msg, payload: dict, bid: str):
    text = payload.get("text", "") or ""
    kind = payload["kind"]

    if kind == "album":
        await msg.reply_media_group(
            media=_album_media(payload["items"], text),
            disable_notification=True,
        )
        return await msg.reply_text(
            "<b>Broadcast Preview</b>\n\n"
            f"<b>Attachment:</b> {_payload_summary(payload)}\n\n"
            + (f"{text}\n\n" if text else "")
            + "<i>This message has not been sent yet.</i>\n"
            + "<i>Select target below.</i>",
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=_broadcast_keyboard(bid),
        )

    if kind in ("photo", "video"):
        sender = msg.reply_photo if kind == "photo" else msg.reply_video
        return await sender(
            **{kind: payload["file_id"]},
            caption=(
                "<b>Broadcast Preview</b>\n\n"
                + (f"{text}\n\n" if text else "")
                + "<i>This message has not been sent yet.</i>\n"
                + "<i>Select target below.</i>"
            ),
            parse_mode="HTML",
            reply_markup=_broadcast_keyboard(bid),
        )

    return await msg.reply_text(
        "<b>Broadcast Preview</b>\n\n"
        f"{text}\n\n"
        "<i>This message has not been sent yet.</i>\n"
        "<i>Select target below.</i>",
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=_broadcast_keyboard(bid),
    )


async def broadcast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg = update.message

    if not user or int(user.id) not in OWNER_ID:
        return

    if not msg:
        return

    caption_text = (getattr(msg, "caption", None) or "").strip()
    from_caption = bool(_media_item(msg) and caption_text.lower().startswith("/broadcast"))
    if from_caption and not _claim_media_group(msg.chat_id, getattr(msg, "media_group_id", None)):
        raise ApplicationHandlerStop

    payload = await _extract_broadcast_payload(msg)
    text = payload.get("text", "") or ""

    if payload["kind"] == "text" and not text:
        await msg.reply_text("Message is empty.")
        if from_caption:
            raise ApplicationHandlerStop
        return

    if payload["kind"] in ("photo", "video", "album") and len(text) > 1024:
        await msg.reply_text("Caption is too long (max 1024 characters for media).")
        if from_caption:
            raise ApplicationHandlerStop
        return

    _cleanup_pending()

    bid = uuid.uuid4().hex[:10]
    payload["bid"] = bid

    BROADCAST_PENDING[bid] = {
        "owner_id": user.id,
        "payload": payload,
        "ts": time.time(),
    }

    await _send_preview(msg, payload, bid)
    if from_caption:
        raise ApplicationHandlerStop


async def _edit_broadcast_status(message, text: str):
    try:
        return await message.edit_text(text, parse_mode="HTML")
    except Exception:
        try:
            return await message.edit_caption(caption=text, parse_mode="HTML")
        except Exception:
            return None


async def _deliver_broadcast(bot, targets: list[int], payload: dict) -> tuple[int, int]:
    sent = 0
    failed = 0
    for cid in targets:
        try:
            await _send_payload(bot, cid, payload)
            sent += 1
            await asyncio.sleep(0.7)
        except RetryAfter as e:
            await asyncio.sleep(float(getattr(e, "retry_after", 1)) + 1)
            try:
                await _send_payload(bot, cid, payload)
                sent += 1
            except Exception:
                failed += 1
        except Exception:
            failed += 1
            await asyncio.sleep(0.7)
    return sent, failed


async def _finish_broadcast_message(message, payload: dict, mode: str, sent: int, failed: int):
    kind = payload.get("kind", "text")
    text = payload.get("text", "") or ""
    summary = (
        "<b>Broadcast finished</b>\n\n"
        f"<b>Target:</b> {_mode_label(mode)}\n"
        f"Sent: <b>{sent}</b>\n"
        f"Failed: <b>{failed}</b>"
    )
    if kind == "album":
        summary += f"\n\n<b>Attachment:</b> {_payload_summary(payload)}"
        if text:
            summary += f"\n\n{text}"
    elif kind in ("photo", "video"):
        if text:
            summary += f"\n\n{text}"
    else:
        summary += f"\n\n<b>Message:</b>\n{text}"

    try:
        if kind in ("photo", "video"):
            await message.edit_caption(caption=summary, parse_mode="HTML")
        else:
            await message.edit_text(
                summary,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
    except Exception:
        pass


async def broadcast_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or not q.data:
        return

    parts = q.data.split(":")
    if len(parts) < 3 or parts[0] != "broadcast":
        return

    user = q.from_user

    if parts[1] == "cancel":
        if len(parts) != 3:
            return
        bid = parts[2]
        data = BROADCAST_PENDING.get(bid)
        if not data:
            await q.answer("Broadcast request expired.", show_alert=True)
            try:
                await q.edit_message_reply_markup(reply_markup=None)
            except Exception:
                pass
            return
        if not user or user.id != data["owner_id"] or int(user.id) not in OWNER_ID:
            return await q.answer("This is not your broadcast.", show_alert=True)
        BROADCAST_PENDING.pop(bid, None)
        await q.answer("Broadcast cancelled.")
        return await _edit_broadcast_status(q.message, "<b>Broadcast cancelled</b>")

    if len(parts) != 4 or parts[1] != "send":
        return await q.answer()

    mode, bid = parts[2], parts[3]
    if mode not in ("users", "groups", "all"):
        return await q.answer("Invalid target mode.", show_alert=True)

    data = BROADCAST_PENDING.get(bid)
    if not data:
        await q.answer("Broadcast request expired.", show_alert=True)
        try:
            await q.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        return

    if not user or user.id != data["owner_id"] or int(user.id) not in OWNER_ID:
        return await q.answer("This is not your broadcast.", show_alert=True)

    payload = data["payload"]
    targets = await _get_targets(mode)
    if not targets:
        BROADCAST_PENDING.pop(bid, None)
        await q.answer()
        return await _edit_broadcast_status(
            q.message,
            f"<b>Broadcast aborted</b>\n\nNo targets found for <b>{_mode_label(mode)}</b>.",
        )

    await q.answer(f"Starting broadcast to {_mode_label(mode)}...")
    await _edit_preview_message(q.message, payload, mode=mode)
    sent, failed = await _deliver_broadcast(context.bot, targets, payload)
    BROADCAST_PENDING.pop(bid, None)
    await _finish_broadcast_message(q.message, payload, mode, sent, failed)


try:
    _db_init()
except Exception:
    pass
