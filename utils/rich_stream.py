import asyncio
import html as html_lib
import logging
import os
import time
from typing import AsyncIterator
from telegram import Bot

from .rich_common import is_message_not_modified, post_rich_multipart
from .text import convert_bullets, strip_code_wrapper

log = logging.getLogger(__name__)

DEFAULT_DRAFT_INTERVAL = 0.8
DEFAULT_THINKING_HINT = "Thinking..."
MAX_DRAFT_CHARS = 30000


def draft_thinking_md(hint: str | None = None) -> str:
    hint = html_lib.escape(hint or DEFAULT_THINKING_HINT)
    return f"<tg-thinking>{hint}</tg-thinking>"


def draft_html(text: str, hint: str | None = None) -> str:
    body = strip_code_wrapper(text or "")
    if not body:
        return draft_thinking_md(hint)
    return f"{body}\n\n{draft_thinking_md(hint)}"


def draft_markdown(text: str, hint: str | None = None) -> str:
    body = convert_bullets((text or "").strip())
    if not body:
        return draft_thinking_md(hint)
    if body.count("```") % 2 == 1:
        return body
    return f"{body}\n\n{draft_thinking_md(hint)}"


async def send_draft(
    bot: Bot,
    chat_id: int,
    draft_id: int,
    rich_markdown: str,
    message_thread_id: int | None = None,
    can_stop: bool = True,
    is_rtl: bool = False,
    rich_html: str | None = None,
) -> None:
    rich_message: dict = {"html": rich_html} if rich_html else {"markdown": rich_markdown}
    if is_rtl:
        rich_message["is_rtl"] = True
    payload: dict = {
        "chat_id": chat_id,
        "draft_id": draft_id,
        "rich_message": rich_message,
        "can_stop": can_stop,
    }
    if message_thread_id:
        payload["message_thread_id"] = message_thread_id
    await bot.do_api_request("sendRichMessageDraft", payload)


async def stream_to_draft(
    bot: Bot,
    chat_id: int,
    draft_id: int,
    text_iter: AsyncIterator[str],
    message_thread_id: int | None = None,
    interval: float = DEFAULT_DRAFT_INTERVAL,
    can_stop: bool = True,
    is_rtl: bool = False,
    thinking_hint: str | None = None,
    stop_event: asyncio.Event | None = None,
    max_chars: int = MAX_DRAFT_CHARS,
    html_mode: bool = False,
) -> str:
    build = draft_html if html_mode else draft_markdown
    try:
        await send_draft(
            bot, chat_id, draft_id, draft_thinking_md(thinking_hint),
            message_thread_id, can_stop, is_rtl,
        )
    except Exception as e:
        raise RuntimeError(f"Rich draft not supported in this chat: {e}")

    from utils.web_tools import RESET

    acc = ""
    last_sent = time.monotonic()
    stop_event = stop_event or asyncio.Event()
    async for delta in text_iter:
        if stop_event.is_set():
            break
        if delta is RESET:
            acc = ""
            last_sent = 0.0
            continue
        if delta:
            acc = (acc + delta)[:max_chars]
        now = time.monotonic()
        if acc and now - last_sent >= interval:
            try:
                await send_draft(
                    bot, chat_id, draft_id,
                    build(acc, thinking_hint),
                    message_thread_id, can_stop, is_rtl,
                    rich_html=build(acc, thinking_hint) if html_mode else None,
                )
                last_sent = now
            except Exception as e:
                log.debug("send_draft failed during stream | err=%r", e)
    if acc:
        try:
            await send_draft(
                bot, chat_id, draft_id, build(acc, thinking_hint),
                message_thread_id, can_stop, is_rtl,
                rich_html=build(acc, thinking_hint) if html_mode else None,
            )
        except Exception as e:
            log.debug("send_draft final flush failed | err=%r", e)
    return acc


def _markup_to_dict(reply_markup):
    if reply_markup is None:
        return None
    if hasattr(reply_markup, "to_dict"):
        return reply_markup.to_dict()
    if isinstance(reply_markup, dict):
        return reply_markup
    return None


async def send_rich_message(
    bot: Bot,
    chat_id: int,
    rich_markdown: str,
    message_thread_id: int | None = None,
    reply_to_message_id: int | None = None,
    is_rtl: bool = False,
    reply_markup=None,
    rich_html: str | None = None,
):
    rich_message: dict = {"html": rich_html} if rich_html else {"markdown": rich_markdown}
    if is_rtl:
        rich_message["is_rtl"] = True
    payload: dict = {"chat_id": chat_id, "rich_message": rich_message}
    if message_thread_id:
        payload["message_thread_id"] = message_thread_id
    if reply_to_message_id:
        payload["reply_parameters"] = {"message_id": reply_to_message_id}
    markup = _markup_to_dict(reply_markup)
    if markup:
        payload["reply_markup"] = markup
    return await bot.do_api_request("sendRichMessage", payload)


async def edit_rich_message(
    bot: Bot,
    chat_id: int,
    message_id: int,
    rich_markdown: str,
    is_rtl: bool = False,
    reply_markup=None,
    rich_html: str | None = None,
):
    rich_message: dict = {"html": rich_html} if rich_html else {"markdown": rich_markdown}
    if is_rtl:
        rich_message["is_rtl"] = True
    payload: dict = {
        "chat_id": chat_id,
        "message_id": message_id,
        "rich_message": rich_message,
    }
    markup = _markup_to_dict(reply_markup)
    if markup:
        payload["reply_markup"] = markup
    try:
        return await bot.do_api_request("editMessageText", payload)
    except Exception as e:
        if is_message_not_modified(e):
            return None
        raise


def is_rich_message(message) -> bool:
    api_kwargs = getattr(message, "api_kwargs", None) or {}
    return "rich_message" in api_kwargs


DEFAULT_CAPTION_SUMMARY = "Show Caption"


def _caption_block(caption: str, summary: str | None = None, collapsible: bool = True) -> dict:
    if collapsible:
        return {
            "type": "details",
            "summary": (summary or DEFAULT_CAPTION_SUMMARY),
            "blocks": [{"type": "paragraph", "text": caption}],
            "is_open": False,
        }
    return {
        "type": "blockquote",
        "blocks": [{"type": "paragraph", "text": caption}],
    }


_VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".m4v")

_MAX_RICH_ATTACHMENTS = 50


def _media_block(
    kind: str,
    path: str | None,
    thumb: str | None,
    meta: dict,
    spoiler: bool,
    index: int,
    attach: list,
) -> dict:
    local = path if path and os.path.isfile(path) else None
    media: dict = {
        "type": kind,
        "media": f"attach://f{index}" if local else (path or ""),
    }
    if local:
        attach.append((f"f{index}", local))
    if kind == "video":
        if thumb and os.path.isfile(thumb):
            attach.append((f"t{index}", thumb))
            media["thumbnail"] = f"attach://t{index}"
        for key in ("width", "height", "duration"):
            try:
                val = int((meta or {}).get(key) or 0)
            except (TypeError, ValueError):
                val = 0
            if val > 0:
                media[key] = val
        media["supports_streaming"] = True
    if spoiler:
        media["has_spoiler"] = True
    return {"type": kind, kind: media}


def build_rich_media_group_blocks(
    items: list,
    caption: str | None = None,
    credit: str | None = None,
    heading: str | None = None,
    summary: str | None = None,
    layout: str = "slideshow",
    collapsible: bool = True,
) -> tuple[list[dict], list[tuple[str, str]]]:
    attach: list[tuple[str, str]] = []
    slides: list[dict] = []
    for index, raw in enumerate(items):
        item = raw if isinstance(raw, dict) else {"path": raw}
        path = item.get("path")
        kind = str(item.get("type") or "").strip().lower()
        if kind not in ("photo", "video"):
            ext = os.path.splitext(str(path or "").lower())[1]
            kind = "video" if ext in _VIDEO_EXTS else "photo"
        slides.append(
            _media_block(
                kind,
                path,
                item.get("thumb"),
                item.get("meta") or {},
                bool(item.get("has_spoiler")),
                index,
                attach,
            )
        )
    if not slides:
        raise RuntimeError("Rich media group is empty")
    if len(attach) > _MAX_RICH_ATTACHMENTS:
        raise RuntimeError(f"Rich media group exceeds {_MAX_RICH_ATTACHMENTS} attachments")
    if len(slides) > _MAX_RICH_ATTACHMENTS:
        raise RuntimeError(f"Rich media group exceeds {_MAX_RICH_ATTACHMENTS} items")

    layout_key = "collage" if str(layout or "").strip().lower() == "collage" else "slideshow"
    blocks: list[dict] = []
    if heading:
        blocks.append({"type": "heading", "text": heading, "size": 3})
    blocks.append({"type": layout_key, "blocks": slides})
    if caption:
        blocks.append(_caption_block(caption, summary=summary, collapsible=collapsible))
    if credit:
        blocks.append({"type": "footer", "text": credit})
    return blocks, attach


async def send_rich_media_group(
    bot: Bot,
    chat_id: int,
    items: list,
    caption: str | None = None,
    credit: str | None = None,
    heading: str | None = None,
    summary: str | None = None,
    layout: str = "slideshow",
    message_thread_id: int | None = None,
    reply_to_message_id: int | None = None,
    reply_markup=None,
):
    def build_payload(blocks: list[dict]) -> dict:
        payload: dict = {"chat_id": chat_id, "rich_message": {"blocks": blocks}}
        if message_thread_id:
            payload["message_thread_id"] = message_thread_id
        if reply_to_message_id:
            payload["reply_parameters"] = {"message_id": reply_to_message_id}
        markup = _markup_to_dict(reply_markup)
        if markup:
            payload["reply_markup"] = markup
        return payload

    blocks, attach = build_rich_media_group_blocks(
        items, caption=caption, credit=credit, heading=heading, summary=summary, layout=layout, collapsible=bool(caption)
    )
    try:
        return await post_rich_multipart(bot, build_payload(blocks), attach)
    except Exception as e:
        err = str(e).lower()
        if caption and ("unsupported" in err or "can't parse" in err):
            blocks, attach = build_rich_media_group_blocks(
                items, caption=caption, credit=credit, heading=heading, summary=summary, layout=layout, collapsible=False
            )
            return await post_rich_multipart(bot, build_payload(blocks), attach)
        raise


async def edit_inline_rich_media_group(
    bot: Bot,
    inline_message_id: str,
    items: list,
    caption: str | None = None,
    credit: str | None = None,
    heading: str | None = None,
    summary: str | None = None,
    layout: str = "slideshow",
    reply_markup=None,
):
    def build_payload(blocks: list[dict]) -> dict:
        payload: dict = {"inline_message_id": inline_message_id, "rich_message": {"blocks": blocks}}
        markup = _markup_to_dict(reply_markup)
        if markup:
            payload["reply_markup"] = markup
        return payload

    blocks, _ = build_rich_media_group_blocks(
        items, caption=caption, credit=credit, heading=heading, summary=summary, layout=layout, collapsible=bool(caption)
    )
    try:
        return await bot.do_api_request("editMessageText", build_payload(blocks))
    except Exception as e:
        if is_message_not_modified(e):
            return None
        err = str(e).lower()
        if caption and ("unsupported" in err or "can't parse" in err):
            blocks, _ = build_rich_media_group_blocks(
                items, caption=caption, credit=credit, heading=heading, summary=summary, layout=layout, collapsible=False
            )
            try:
                return await bot.do_api_request("editMessageText", build_payload(blocks))
            except Exception as e2:
                if is_message_not_modified(e2):
                    return None
                raise
        raise
