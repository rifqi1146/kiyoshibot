import asyncio
import logging
import time
import uuid
from telegram import Update
from telegram.ext import ContextTypes

from handlers.dl.router import (
    _metadata_status,
    _premium_link_allowed,
    _start_dl_task,
)
from utils.menu_lock import guard_callback_owner

from .constants import MAX_RESULTS, SITES
from .render import (
    build_categories_content,
    build_detail_content,
    build_menu_content,
    build_results_content,
    build_search_prompt_content,
    build_tags_content,
    menu_markup,
)
from .rich import edit_rich
from .scraper import (
    canonical_base,
    fetch_categories,
    fetch_detail,
    fetch_latest,
    fetch_paginated,
    fetch_tags,
)
from .state import SESSION_CACHE, purge_expired_cache

log = logging.getLogger(__name__)


def _new_session(site_key: str, user_id: int, chat_id: int, title: str, results: list, query: str = "", origin: dict | None = None) -> str:
    purge_expired_cache()
    sid = uuid.uuid4().hex[:8]
    SESSION_CACHE[sid] = {
        "site": site_key,
        "title": title,
        "query": query,
        "results": results,
        "page": 0,
        "ts": time.time(),
        "user_id": user_id,
        "chat_id": chat_id,
        "origin": origin or {},
    }
    return sid


async def _handle_close(q):
    try:
        await q.message.delete()
    except Exception:
        await q.edit_message_text("Closed.")
    return await q.answer()


async def _handle_menu(q, bot, chat_id: int, message_id: int, label: str, prefix: str):
    r_html, p_html = build_menu_content(label)
    await edit_rich(bot, chat_id, message_id, r_html, p_html, menu_markup(prefix))
    return await q.answer()


async def _handle_prompt(q, bot, chat_id: int, message_id: int, label: str, prefix: str):
    r_html, p_html, markup = build_search_prompt_content(label, prefix)
    await edit_rich(bot, chat_id, message_id, r_html, p_html, markup)
    return await q.answer()


async def _handle_cats(q, bot, chat_id: int, message_id: int, site: dict, label: str, prefix: str, arg1: str):
    page = int(arg1) if arg1.isdigit() else 0
    await q.answer("Loading categories...")
    await asyncio.to_thread(fetch_categories, site)
    r_html, p_html, markup = build_categories_content(label, prefix, page)
    await edit_rich(bot, chat_id, message_id, r_html, p_html, markup)


async def _handle_tags(q, bot, chat_id: int, message_id: int, site: dict, label: str, prefix: str, arg1: str):
    page = int(arg1) if arg1.isdigit() else 0
    await q.answer("Loading tags...")
    tags = await asyncio.to_thread(fetch_tags, site)
    if not tags:
        return await q.answer("Failed to load tags.", show_alert=True)
    r_html, p_html, markup = build_tags_content(label, prefix, page)
    await edit_rich(bot, chat_id, message_id, r_html, p_html, markup)


async def _handle_feed(
    q,
    bot,
    chat_id: int,
    message_id: int,
    site_key: str,
    site: dict,
    label: str,
    prefix: str,
    kind: str,
    loading_text: str,
    title_suffix: str,
):
    await q.answer(loading_text)
    results = await asyncio.to_thread(fetch_latest, site, kind, MAX_RESULTS)
    if not results:
        return await q.answer("No videos found.", show_alert=True)
    sid = _new_session(site_key, q.from_user.id, chat_id, f"{label} {title_suffix}", results)
    r_html, p_html, markup = build_results_content(label, prefix, sid, SESSION_CACHE[sid])
    await edit_rich(bot, chat_id, message_id, r_html, p_html, markup)


async def _handle_cat(q, bot, chat_id: int, message_id: int, site_key: str, site: dict, label: str, prefix: str, arg1: str, arg2: str):
    slug = arg1 or ""
    if not slug:
        return await q.answer("Invalid category.", show_alert=True)
    picker_page = int(arg2) if arg2.isdigit() else 0
    await q.answer(f"Loading {slug}...")
    results = await asyncio.to_thread(
        fetch_paginated, site, f"{canonical_base(site)}/category/{slug}/page/{{page}}/", MAX_RESULTS
    )
    if not results:
        return await q.answer("No videos found in this category.", show_alert=True)
    sid = _new_session(
        site_key,
        q.from_user.id,
        chat_id,
        f"{label} — {slug.replace('-', ' ').title()}",
        results,
        origin={"action": "cats", "page": picker_page},
    )
    r_html, p_html, markup = build_results_content(label, prefix, sid, SESSION_CACHE[sid])
    await edit_rich(bot, chat_id, message_id, r_html, p_html, markup)


async def _handle_tag(q, bot, chat_id: int, message_id: int, site_key: str, site: dict, label: str, prefix: str, arg1: str, arg2: str):
    slug = arg1 or ""
    if not slug:
        return await q.answer("Invalid tag.", show_alert=True)
    picker_page = int(arg2) if arg2.isdigit() else 0
    await q.answer(f"Loading {slug}...")
    results = await asyncio.to_thread(
        fetch_paginated, site, f"{canonical_base(site)}/tag/{slug}/page/{{page}}/", MAX_RESULTS
    )
    if not results:
        return await q.answer("No videos found for this tag.", show_alert=True)
    sid = _new_session(
        site_key,
        q.from_user.id,
        chat_id,
        f"{label} — {slug.replace('-', ' ')}",
        results,
        origin={"action": "tags", "page": picker_page},
    )
    r_html, p_html, markup = build_results_content(label, prefix, sid, SESSION_CACHE[sid])
    await edit_rich(bot, chat_id, message_id, r_html, p_html, markup)


async def _handle_nav(q, bot, chat_id: int, message_id: int, label: str, prefix: str, session_id: str, data: dict, arg2: str):
    data["page"] = int(arg2) if arg2.isdigit() else 0
    r_html, p_html, markup = build_results_content(label, prefix, session_id, data)
    await edit_rich(bot, chat_id, message_id, r_html, p_html, markup)
    return await q.answer()


async def _handle_back(q, bot, chat_id: int, message_id: int, label: str, prefix: str, session_id: str, data: dict):
    r_html, p_html, markup = build_results_content(label, prefix, session_id, data)
    await edit_rich(bot, chat_id, message_id, r_html, p_html, markup)
    return await q.answer()


async def _handle_info(q, bot, chat_id: int, message_id: int, site: dict, label: str, prefix: str, session_id: str, data: dict, arg2: str):
    idx = int(arg2) if arg2.isdigit() else -1
    results = data.get("results") or []
    if idx < 0 or idx >= len(results):
        return await q.answer("Invalid selection.", show_alert=True)

    target = results[idx]
    await q.answer("Loading details...")
    detail = await asyncio.to_thread(fetch_detail, site, target["url"])
    detail["url"] = target["url"]
    if not detail.get("title"):
        detail["title"] = target.get("title") or label
    data["details"] = detail

    r_html, p_html, markup = build_detail_content(label, prefix, detail, session_id, idx)
    await edit_rich(bot, chat_id, message_id, r_html, p_html, markup)


async def _handle_dl(q, context, chat_id: int, session_id: str, data: dict, arg2: str):
    idx = int(arg2) if arg2.isdigit() else -1
    results = data.get("results") or []
    if idx < 0 or idx >= len(results):
        return await q.answer("Invalid selection.", show_alert=True)

    url = results[idx]["url"]
    ok, _reason = _premium_link_allowed(url, q.from_user.id, chat_id, q.message.chat.type)
    if not ok:
        return await q.answer("Access denied.", show_alert=True)

    await q.answer("Downloading...")
    SESSION_CACHE.pop(session_id, None)

    try:
        await q.edit_message_text(text=_metadata_status(url), parse_mode="HTML")
    except Exception as e:
        log.debug("Failed to edit explorer message | err=%r", e)

    reply_to_id = q.message.reply_to_message.message_id if q.message.reply_to_message else None
    dl_data = {
        "url": url,
        "user": q.from_user.id,
        "chat_id": chat_id,
        "chat_type": q.message.chat.type,
        "reply_to": reply_to_id,
        "message_thread_id": getattr(q.message, "message_thread_id", None),
        "ts": time.time(),
        "msg_date": time.time(),
    }

    return await _start_dl_task(
        context=context,
        message=q.message,
        data=dl_data,
        fmt_key="video",
        status_ready=True,
    )


def _handle_callback_for(site_key: str):
    site = SITES[site_key]
    label = site["label"]
    prefix = site["prefix"]

    async def _handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
        q = update.callback_query
        if not q or not q.data:
            return

        parts = q.data.split(":")
        if len(parts) != 4 or parts[0] != prefix:
            return

        if not await guard_callback_owner(q):
            return

        _, action, arg1, arg2 = parts
        bot = getattr(context, "bot", None) or (q.get_bot() if hasattr(q, "get_bot") else None)
        chat_id = q.message.chat.id
        message_id = q.message.message_id

        if action == "close":
            return await _handle_close(q)
        if action == "menu":
            return await _handle_menu(q, bot, chat_id, message_id, label, prefix)
        if action == "prompt":
            return await _handle_prompt(q, bot, chat_id, message_id, label, prefix)
        if action == "cats":
            return await _handle_cats(q, bot, chat_id, message_id, site, label, prefix, arg1)
        if action == "tags":
            return await _handle_tags(q, bot, chat_id, message_id, site, label, prefix, arg1)
        if action == "latest":
            return await _handle_feed(q, bot, chat_id, message_id, site_key, site, label, prefix, "latest", "Loading latest...", "Latest")
        if action == "viewed":
            return await _handle_feed(q, bot, chat_id, message_id, site_key, site, label, prefix, "most-viewed", "Loading most viewed...", "Most Viewed")
        if action == "cat":
            return await _handle_cat(q, bot, chat_id, message_id, site_key, site, label, prefix, arg1, arg2)
        if action == "tag":
            return await _handle_tag(q, bot, chat_id, message_id, site_key, site, label, prefix, arg1, arg2)

        session_id = arg1
        data = SESSION_CACHE.get(session_id)
        if not data or data.get("site") != site_key:
            return await q.answer("Session expired. Please run the command again.", show_alert=True)

        if q.from_user.id != data.get("user_id"):
            return await q.answer("This session does not belong to you.", show_alert=True)

        if action == "nav":
            return await _handle_nav(q, bot, chat_id, message_id, label, prefix, session_id, data, arg2)
        if action == "back":
            return await _handle_back(q, bot, chat_id, message_id, label, prefix, session_id, data)
        if action == "info":
            return await _handle_info(q, bot, chat_id, message_id, site, label, prefix, session_id, data, arg2)
        if action == "dl":
            return await _handle_dl(q, context, chat_id, session_id, data, arg2)

    _handler.__name__ = f"{site_key}_explorer_callback"
    return _handler


becekku_callback = _handle_callback_for("becekku")
lendirqu_callback = _handle_callback_for("lendirqu")
