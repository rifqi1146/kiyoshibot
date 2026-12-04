import asyncio
import html
import logging
import os
import re
import time
import uuid

from database.download_db import is_premium_required, is_premium_user
from database.user_settings_db import get_user_settings
from handlers.blacklist import is_blacklisted
from handlers.join import is_joined_support_channel
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InlineQueryResultsButton,
    InputMediaAnimation,
    InputMediaAudio,
    InputMediaPhoto,
    InputMediaVideo,
    InputTextMessageContent,
    Update,
)
from telegram.error import RetryAfter
from telegram.ext import ContextTypes
from utils.config import LOG_CHAT_ID, OWNER_ID
from utils.menu_lock import guard_callback_owner
from utils.rich_msg import edit_inline_rich, edit_inline_rich_with_media
from utils.rich_stream import _MAX_RICH_ATTACHMENTS, edit_inline_rich_media_group
from .constants import MAX_TG_SIZE, PREMIUM_NO_NSFW_DOMAINS, PREMIUM_ONLY_DOMAINS
from .instagram import fetch_instagram_details, instagram_api_download, is_instagram_url
from .keyboards import res_keyboard, tiktok_slideshow_keyboard
from .nekopoi.main import is_nekopoi_url
from .pinterest import fetch_pinterest_details, is_pinterest_url, pinterest_scrape_download
from .probe import (
    get_resolutions_detailed,
    supports_anichin_resolution,
    supports_cosxplay_resolution,
    supports_darknessporn_resolution,
    supports_drakorid_resolution,
    supports_moviebox_resolution,
    supports_nekopoi_resolution,
    supports_resolution_picker,
    supports_spankbang_resolution,
    supports_thisvid_resolution,
    supports_ytdlp_resolution,
)
from .reddit import fetch_reddit_details, is_reddit_url, reddit_scrape_download
from .remux import make_video_thumbnail, prepare_download_result_for_send, video_meta
from .service import (
    _build_safe_caption,
    _build_safe_photo_caption,
    _clean_caption_from_path,
    _delete_file,
    _ensure_photo_size,
    _get_bot_name,
    _rich_slideshow_label,
    _safe_close,
    download_non_tiktok,
    reencode_mp3,
)
from .state import DL_CACHE, INLINE_CACHE
from .thisvid.main import is_thisvid_url
from .threads import fetch_threads_details, is_threads_url, threads_scrape_download
from .tiktok.main import fetch_tiktok_details, is_tiktok, tiktok_download
from .twitter import fetch_twitter_details, is_x_url, twitter_scrape_download
from .utils import (
    AdultContentNotAllowed,
    detect_media_type,
    extract_all_urls,
    is_invalid_video,
    sanitize_filename,
    validate_public_http_url,
)
from .youtube.main import is_youtube_shorts_url

log = logging.getLogger(__name__)
_INLINE_TTL = 1800.0
_INLINE_MAX = 2000


def _prune_inline_cache():
    if len(INLINE_CACHE) < 64:
        return
    now = time.time()
    for k in [k for k, v in list(INLINE_CACHE.items()) if now - float(v.get("ts") or 0) > _INLINE_TTL]:
        INLINE_CACHE.pop(k, None)
    if len(INLINE_CACHE) > _INLINE_MAX:
        ordered = sorted(INLINE_CACHE.items(), key=lambda kv: float(kv[1].get("ts") or 0))
        for k, _ in ordered[: len(INLINE_CACHE) - _INLINE_MAX]:
            INLINE_CACHE.pop(k, None)



def _inline_cancel_keyboard(inl_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Cancel", callback_data=f"inldl:{inl_id}:cancel")]
    ])


def _normalize_inline_chat_type(chat_type: str | None) -> str:
    ct = str(chat_type or "").strip().lower()
    if ct in ("", "sender", "private"):
        return "private"
    return ct


def _inline_premium_allowed(url: str, user_id: int, chat_type: str) -> tuple[bool, str]:
    if is_premium_required(url, PREMIUM_NO_NSFW_DOMAINS):
        if not is_premium_user(user_id):
            return False, "not_premium"
        return True, ""
    if not is_premium_required(url, PREMIUM_ONLY_DOMAINS):
        return True, ""
    if not is_premium_user(user_id):
        return False, "not_premium"
    if _normalize_inline_chat_type(chat_type) == "private":
        return True, ""
    return False, "not_nsfw_inline"


def _inline_block_message(reason: str, url: str = "") -> str:
    if url and is_premium_required(url, PREMIUM_NO_NSFW_DOMAINS):
        return "<b>Premium Required</b>\n\nThis feature or link is restricted to <b>Premium Users</b> only."
    if reason == "not_nsfw_inline":
        return "<b>NSFW inline downloads are only allowed in private chats.</b>"
    return "<b>Premium-only website</b>\n\nThis website is restricted to <b>Premium Users</b> only."


def _truncate_html_caption(plain_html: str, max_len: int = 1024) -> str:
    text = (plain_html or "").strip()
    if len(text) <= max_len:
        return text
    lines = text.splitlines()
    out = []
    used = 0
    for line in lines:
        add = len(line) + (1 if out else 0)
        if used + add > max_len - 4:
            break
        out.append(line)
        used += add
    if out:
        candidate = "\n".join(out)
        if len(candidate) <= max_len:
            return candidate
    plain = re.sub(r"<[^>]+>", "", text)
    plain = html.unescape(plain).strip()
    if len(plain) > max_len - 3:
        plain = plain[: max_len - 3].rstrip() + "..."
    return html.escape(plain)


async def _edit_inline_text(bot, inline_msg_id: str, text: str, reply_markup=None):
    if not inline_msg_id:
        return
    try:
        await bot.edit_message_text(
            inline_message_id=inline_msg_id,
            text=text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    except RetryAfter as e:
        wait = max(int(getattr(e, "retry_after", 3)), 1)
        await asyncio.sleep(wait + 1)
        try:
            await bot.edit_message_text(
                inline_message_id=inline_msg_id,
                text=text,
                parse_mode="HTML",
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
        except Exception:
            pass
    except Exception as e:
        if "message is not modified" not in str(e).lower():
            log.debug("Inline edit text failed | id=%s err=%r", inline_msg_id, e)


async def _upload_via_log_chat(bot, kind: str, file_path: str, caption: str = "", thumb_path: str | None = None, meta: dict | None = None, title: str = "", performer: str = "", filename: str = "", has_spoiler: bool = False) -> str:
    if not LOG_CHAT_ID:
        raise RuntimeError("LOG_CHAT_ID is not configured for inline upload")
    meta = meta or {}
    sent = None
    fh = open(file_path, "rb")
    thumb_fh = open(thumb_path, "rb") if thumb_path and os.path.exists(thumb_path) else None
    try:
        while True:
            try:
                if kind == "photo":
                    sent = await bot.send_photo(chat_id=LOG_CHAT_ID, photo=fh, caption=caption, parse_mode="HTML", disable_notification=True, has_spoiler=has_spoiler)
                    return sent.photo[-1].file_id
                if kind == "audio":
                    kwargs = {"chat_id": LOG_CHAT_ID, "audio": fh, "title": title[:64], "performer": performer, "filename": filename, "disable_notification": True}
                    if thumb_fh:
                        kwargs["thumbnail"] = thumb_fh
                    sent = await bot.send_audio(**kwargs)
                    return sent.audio.file_id
                if kind == "animation":
                    kwargs = {"chat_id": LOG_CHAT_ID, "animation": fh, "caption": caption, "parse_mode": "HTML", "disable_notification": True, "has_spoiler": has_spoiler}
                    if meta.get("duration"):
                        kwargs["duration"] = int(meta["duration"])
                    if meta.get("width"):
                        kwargs["width"] = int(meta["width"])
                    if meta.get("height"):
                        kwargs["height"] = int(meta["height"])
                    if thumb_fh:
                        kwargs["thumbnail"] = thumb_fh
                    sent = await bot.send_animation(**kwargs)
                    return sent.animation.file_id
                kwargs = {"chat_id": LOG_CHAT_ID, "video": fh, "caption": caption, "parse_mode": "HTML", "supports_streaming": True, "disable_notification": True, "has_spoiler": has_spoiler}
                if meta.get("duration"):
                    kwargs["duration"] = int(meta["duration"])
                if meta.get("width"):
                    kwargs["width"] = int(meta["width"])
                if meta.get("height"):
                    kwargs["height"] = int(meta["height"])
                if thumb_fh:
                    kwargs["thumbnail"] = thumb_fh
                sent = await bot.send_video(**kwargs)
                return sent.video.file_id
            except RetryAfter as e:
                wait = max(int(getattr(e, "retry_after", 3)), 1)
                await asyncio.sleep(wait + 1)
                try:
                    fh.seek(0)
                except OSError:
                    pass
                if thumb_fh:
                    try:
                        thumb_fh.seek(0)
                    except OSError:
                        pass
    finally:
        _safe_close(fh, f"inline log {kind}", LOG_CHAT_ID)
        _safe_close(thumb_fh, f"inline log {kind} thumb", LOG_CHAT_ID)
        if sent:
            try:
                await bot.delete_message(chat_id=LOG_CHAT_ID, message_id=sent.message_id)
            except Exception:
                pass

def _build_input_media(kind: str, media_ref, caption: str = "", meta: dict | None = None, thumb=None, has_spoiler: bool = False):
    meta = meta or {}
    if kind == "photo":
        return InputMediaPhoto(media=media_ref, caption=caption, parse_mode="HTML", has_spoiler=has_spoiler)
    if kind == "audio":
        kwargs = {"media": media_ref, "caption": caption, "parse_mode": "HTML"}
        if thumb:
            kwargs["thumbnail"] = thumb
        if meta.get("duration"):
            kwargs["duration"] = int(meta["duration"])
        if meta.get("title"):
            kwargs["title"] = str(meta["title"])[:64]
        if meta.get("performer"):
            kwargs["performer"] = str(meta["performer"])
        return InputMediaAudio(**kwargs)
    if kind == "animation":
        kwargs = {"media": media_ref, "caption": caption, "parse_mode": "HTML", "has_spoiler": has_spoiler}
        if meta.get("duration"):
            kwargs["duration"] = int(meta["duration"])
        if meta.get("width"):
            kwargs["width"] = int(meta["width"])
        if meta.get("height"):
            kwargs["height"] = int(meta["height"])
        if thumb:
            kwargs["thumbnail"] = thumb
        return InputMediaAnimation(**kwargs)
    kwargs = {"media": media_ref, "caption": caption, "parse_mode": "HTML", "supports_streaming": True, "has_spoiler": has_spoiler}
    if meta.get("duration"):
        kwargs["duration"] = int(meta["duration"])
    if meta.get("width"):
        kwargs["width"] = int(meta["width"])
    if meta.get("height"):
        kwargs["height"] = int(meta["height"])
    if thumb:
        kwargs["thumbnail"] = thumb
    return InputMediaVideo(**kwargs)


async def _upload_items_for_inline(bot, items: list[dict], has_spoiler: bool = False) -> list[dict]:
    uploaded = []
    for it in items:
        p = it.get("path")
        if not p or not os.path.exists(p):
            continue
        raw_kind = str(it.get("type") or "").strip().lower()
        kind = "animation" if raw_kind == "animation" else detect_media_type(p)
        if kind not in ("photo", "video", "animation"):
            continue
        if kind == "photo":
            p = await _ensure_photo_size(p)
            it["path"] = p
        item_meta = dict(it.get("meta") or {})
        thumb_path = it.get("thumb")
        if kind in ("video", "animation"):
            if not (item_meta.get("width") and item_meta.get("height")):
                probed = await asyncio.to_thread(video_meta, p)
                if isinstance(probed, dict):
                    item_meta.update({k: v for k, v in probed.items() if v and not item_meta.get(k)})
            if not thumb_path or not os.path.exists(thumb_path):
                thumb_path = await asyncio.to_thread(make_video_thumbnail, p)
                it["thumb"] = thumb_path
        item_spoiler = bool(has_spoiler or it.get("has_spoiler"))
        fid = await _upload_via_log_chat(bot, kind, p, caption="", thumb_path=thumb_path, meta=item_meta, has_spoiler=item_spoiler)
        uploaded.append({"type": kind, "file_id": fid, "path": fid, "has_spoiler": item_spoiler, "meta": item_meta})
    return uploaded


async def _deliver_inline_media(bot, inline_msg_id: str, path, fmt_key: str, inl_id: str, entry: dict, caption_override: str | None = None, has_spoiler: bool = False):
    bot_name = await _get_bot_name(bot)
    if isinstance(path, dict) and path.get("items"):
        all_items = [it for it in (path.get("items") or []) if isinstance(it, dict) and it.get("path") and os.path.exists(it.get("path"))]
        if not all_items:
            raise RuntimeError("Album result is empty")
        album_items = [it for it in all_items if it.get("type") != "animation"]
        anim_items = [it for it in all_items if it.get("type") == "animation"]
        if not album_items and anim_items:
            it = anim_items[0]
            single = {"path": it.get("path"), "title": path.get("title"), "thumb": it.get("thumb"), "meta": it.get("meta"), "is_animation": True}
            return await _deliver_inline_media(bot, inline_msg_id, single, fmt_key, inl_id, entry, caption_override=caption_override, has_spoiler=has_spoiler or bool(it.get("has_spoiler")))
        if len(album_items) == 1:
            it = album_items[0]
            single = {"path": it.get("path"), "title": path.get("title"), "thumb": it.get("thumb"), "meta": it.get("meta"), "is_animation": False}
            return await _deliver_inline_media(bot, inline_msg_id, single, fmt_key, inl_id, entry, caption_override=caption_override, has_spoiler=has_spoiler or bool(it.get("has_spoiler")))

        title = (path.get("title") or "").strip()
        source = str(path.get("source") or "").strip()
        rich_items = album_items[:_MAX_RICH_ATTACHMENTS]
        try:
            uploaded = await _upload_items_for_inline(bot, rich_items, has_spoiler=has_spoiler)
        finally:
            for it in all_items:
                await _delete_file(it.get("path"), "inline album")
                if it.get("thumb"):
                    await _delete_file(it.get("thumb"), "inline album thumb")

        if not uploaded:
            raise RuntimeError("No valid media items in album")

        caption = caption_override if caption_override is not None else (title or _rich_slideshow_label(fmt_key, source))
        credit = f"🪄 Powered by {bot_name or 'Bot'}"
        try:
            try:
                await edit_inline_rich_media_group(
                    bot=bot,
                    inline_message_id=inline_msg_id,
                    items=uploaded,
                    caption=caption,
                    credit=credit,
                )
                return
            except Exception as rich_err:
                if len(uploaded) > 10:
                    log.info("Inline rich album >10 retry with 10 items | id=%s err=%r", inl_id, rich_err)
                    await edit_inline_rich_media_group(
                        bot=bot,
                        inline_message_id=inline_msg_id,
                        items=uploaded[:10],
                        caption=caption,
                        credit=credit,
                    )
                    return
                raise
        except Exception as rich_err:
            log.warning("Inline rich album failed, falling back to first media item | id=%s err=%r", inl_id, rich_err)
            first = uploaded[0]
            fb_caption = caption_override if caption_override is not None else _build_safe_photo_caption(title or caption, bot_name)
            await bot.edit_message_media(
                inline_message_id=inline_msg_id,
                media=_build_input_media(first["type"], first["file_id"], caption=fb_caption, meta=first.get("meta"), has_spoiler=first["has_spoiler"]),
            )
            return

    meta = path if isinstance(path, dict) else {"path": path, "title": None}
    file_path = meta.get("path")
    if not file_path or not os.path.exists(file_path):
        raise RuntimeError("Download failed")
    if os.path.getsize(file_path) > MAX_TG_SIZE:
        raise RuntimeError("File exceeds 2GB. Please choose a lower resolution.")

    original_title = (meta.get("title") or "").strip()
    caption_text = original_title or _clean_caption_from_path(file_path)
    media_type = detect_media_type(file_path)
    fixed_audio = None
    thumb_path = None
    try:
        if fmt_key == "mp3":
            cover_path = meta.get("thumb") if isinstance(meta, dict) else None
            artist_name = (meta.get("artist") if isinstance(meta, dict) else "") or bot_name
            fixed_audio = await reencode_mp3(
                file_path,
                cover_path=cover_path if cover_path and os.path.exists(cover_path) else None,
                title=caption_text,
                artist=artist_name,
            )
            audio_meta = {"title": caption_text, "performer": artist_name}
            caption = caption_override if caption_override is not None else ""
            try:
                fid = await _upload_via_log_chat(
                    bot, "audio", fixed_audio, caption=caption, thumb_path=cover_path,
                    title=caption_text, performer=artist_name, filename=f"{sanitize_filename(caption_text, 50)}.mp3",
                )
                await bot.edit_message_media(
                    inline_message_id=inline_msg_id,
                    media=_build_input_media("audio", fid, caption=caption, meta=audio_meta),
                )
            finally:
                if cover_path:
                    await _delete_file(cover_path, "inline audio cover")
            return

        if media_type == "photo":
            file_path = await _ensure_photo_size(file_path)
            caption = caption_override if caption_override is not None else _build_safe_photo_caption(caption_text, bot_name)
            fid = await _upload_via_log_chat(bot, "photo", file_path, caption=caption, has_spoiler=has_spoiler)
            await bot.edit_message_media(
                inline_message_id=inline_msg_id,
                media=_build_input_media("photo", fid, caption=caption, has_spoiler=has_spoiler),
            )
            return

        if media_type == "video":
            pre_thumb = meta.get("thumb") if isinstance(meta, dict) else None
            pre_meta = meta.get("meta") if isinstance(meta, dict) else None
            if pre_thumb and os.path.exists(pre_thumb):
                thumb_path = pre_thumb
                meta_video = pre_meta or await asyncio.to_thread(video_meta, file_path)
            else:
                meta_video, thumb_path = await asyncio.gather(
                    asyncio.to_thread(video_meta, file_path),
                    asyncio.to_thread(make_video_thumbnail, file_path),
                )
            kind = "animation" if isinstance(meta, dict) and meta.get("is_animation") else "video"
            caption = caption_override if caption_override is not None else _build_safe_caption(caption_text, bot_name)
            try:
                fid = await _upload_via_log_chat(bot, kind, file_path, caption=caption, thumb_path=thumb_path, meta=meta_video, has_spoiler=has_spoiler)
                await bot.edit_message_media(
                    inline_message_id=inline_msg_id,
                    media=_build_input_media(kind, fid, caption=caption, meta=meta_video, has_spoiler=has_spoiler),
                )
            finally:
                await _delete_file(thumb_path, "inline thumbnail")
            return

        raise RuntimeError("Media not supported")
    finally:
        if fixed_audio:
            await _delete_file(fixed_audio, "inline temp audio")
        await _delete_file(file_path, "inline download")

async def _run_inline_details(context: ContextTypes.DEFAULT_TYPE, inl_id: str, entry: dict):
    from .router import (
        _DL_GLOBAL_SEM,
        _adult_block_text,
        _cleanup_download_result,
        _get_user_sem,
        _normalize_details_media_items,
        _platform_label,
        TIKTOK_LOCK,
    )

    bot = context.bot
    inline_msg_id = entry["inline_message_id"]
    url = entry["url"]
    user_id = int(entry["user_id"])
    chat_type = _normalize_inline_chat_type(entry.get("chat_type"))
    platform = _platform_label(url)

    await _edit_inline_text(bot, inline_msg_id, f"<b>Inspecting {html.escape(platform)} metadata...</b>", reply_markup=_inline_cancel_keyboard(inl_id))
    has_media = True
    raw_data = None
    res = None
    try:
        try:
            if is_tiktok(url):
                raw_data, rich_html, plain_html = await fetch_tiktok_details(url)
            elif is_x_url(url):
                raw_data, rich_html, plain_html, has_media = await fetch_twitter_details(url, user_id=user_id, chat_id=0, chat_type=chat_type, strict_adult=True)
            elif is_reddit_url(url):
                raw_data, rich_html, plain_html, has_media = await fetch_reddit_details(url, user_id=user_id, chat_id=0, chat_type=chat_type, strict_adult=True)
            elif is_pinterest_url(url):
                raw_data, rich_html, plain_html, has_media = await fetch_pinterest_details(url)
            elif is_instagram_url(url):
                raw_data, rich_html, plain_html, has_media = await fetch_instagram_details(url)
            elif is_threads_url(url):
                raw_data, rich_html, plain_html, has_media = await fetch_threads_details(url)
            else:
                raise RuntimeError("Unsupported platform for --details")
        except AdultContentNotAllowed as e:
            return await _edit_inline_text(bot, inline_msg_id, _adult_block_text(e.reason))
        except Exception as e:
            log.warning("Inline details fetch failed | platform=%s stage=details url=%s err=%r", platform, url, e)
            return await _edit_inline_text(bot, inline_msg_id, f"<b>Failed to fetch {html.escape(platform)} details:</b> <code>{html.escape(str(e)[:500])}</code>")

        if entry.get("cancelled"):
            return

        if not has_media:
            return await edit_inline_rich(bot, inline_msg_id, rich_html=rich_html, plain_html=plain_html[:4096])

        await _edit_inline_text(bot, inline_msg_id, f"<b>Downloading {html.escape(platform)} media...</b>", reply_markup=_inline_cancel_keyboard(inl_id))
        fmt_key = "video"
        try:
            async with _DL_GLOBAL_SEM:
                sem = _get_user_sem(user_id)
                async with sem:
                    if is_tiktok(url):
                        image_post = (raw_data or {}).get("imagePost") or (raw_data or {}).get("image_post") or {}
                        is_slide = isinstance(image_post, dict) and bool(image_post.get("images"))
                        if is_slide:
                            slide_pref = str(get_user_settings(user_id).get("tiktok_slideshow") or "ask").lower()
                            fmt_key = "slideshow_video" if slide_pref == "video" else "slideshow_images"
                        else:
                            fmt_key = "mp4"
                        async with TIKTOK_LOCK:
                            res = await tiktok_download(url, bot, 0, None, fmt_key=fmt_key, metadata_ready=True)
                    elif is_instagram_url(url):
                        res = await instagram_api_download(url, "video", bot, 0, None, metadata_ready=True)
                    elif is_x_url(url):
                        res = await twitter_scrape_download(url, "video", bot, 0, None, metadata_ready=True, user_id=user_id, chat_type=chat_type, strict_adult=True, prefetched=raw_data)
                    elif is_reddit_url(url):
                        res = await reddit_scrape_download(url, "video", bot, 0, None, metadata_ready=True, user_id=user_id, chat_type=chat_type, strict_adult=True, prefetched=raw_data)
                    elif is_pinterest_url(url):
                        res = await pinterest_scrape_download(url, "video", bot, 0, None, metadata_ready=True, prefetched=raw_data)
                    elif is_threads_url(url):
                        res = await threads_scrape_download(url, "video", bot, 0, None, metadata_ready=True, prefetched=raw_data)
        except AdultContentNotAllowed as e:
            return await _edit_inline_text(bot, inline_msg_id, _adult_block_text(e.reason))
        except Exception as dl_err:
            log.warning("Inline details download failed, sending metadata only | url=%s err=%r", url, dl_err)
            await _cleanup_download_result(res)
            res = None
            note = html.escape(str(dl_err))
            rich_html = f"<aside>Media download failed: {note}</aside>" + rich_html
            plain_html = f"<i>Media download failed: {note}</i>\n\n" + plain_html

        if entry.get("cancelled"):
            return

        if not res:
            return await edit_inline_rich(bot, inline_msg_id, rich_html=rich_html, plain_html=plain_html[:4096])

        res = await prepare_download_result_for_send(res, fmt_key=fmt_key)
        media_items = await _normalize_details_media_items(res, has_spoiler=False)
        if not media_items:
            return await edit_inline_rich(bot, inline_msg_id, rich_html=rich_html, plain_html=plain_html[:4096])

        await _edit_inline_text(bot, inline_msg_id, f"<b>Uploading {html.escape(platform)} media...</b>")
        primary_items = media_items[:10]
        try:
            uploaded_items = await _upload_items_for_inline(bot, primary_items, has_spoiler=False)
            if not uploaded_items:
                raise RuntimeError("No valid media items uploaded for details")
            await edit_inline_rich_with_media(
                bot=bot,
                inline_message_id=inline_msg_id,
                items=uploaded_items,
                rich_html=rich_html,
                has_spoiler=False,
            )
        except Exception as rich_err:
            log.warning("edit_inline_rich_with_media failed, falling back to plain caption | url=%s err=%r", url, rich_err)
            caption = _truncate_html_caption(plain_html, 1024)
            await _deliver_inline_media(bot, inline_msg_id, res, fmt_key, inl_id, entry, caption_override=caption)
    except Exception as e:
        log.warning("Inline details failed | platform=%s stage=details_dl url=%s err=%r", platform, url, e)
        await _edit_inline_text(bot, inline_msg_id, f"<b>Download failed ({html.escape(platform)})</b>\n\n<code>{html.escape(str(e)[:1000])}</code>")
    finally:
        INLINE_CACHE.pop(inl_id, None)
        await _cleanup_download_result(res)

async def start_inline_dl(context: ContextTypes.DEFAULT_TYPE, inl_id: str, entry: dict, *, fmt_key: str | None = None, format_id: str | None = None, has_audio: bool = False, engine: str | None = None, known_size: int = 0, skip_picker: bool = False):
    from .router import (
        _DL_GLOBAL_SEM,
        _adult_block_text,
        _check_and_consume_limit,
        _cleanup_download_result,
        _engine_for_picked,
        _format_id_for_engine,
        _get_user_sem,
        _metadata_status,
        _pick_auto_resolution,
        _platform_label,
        TIKTOK_LOCK,
        YTDLP_SEM,
    )

    bot = context.bot
    inline_msg_id = entry["inline_message_id"]
    url = entry["url"]
    user_id = int(entry["user_id"])
    chat_type = _normalize_inline_chat_type(entry.get("chat_type"))
    platform = _platform_label(url)
    use_fmt = fmt_key or entry.get("fmt_key") or "video"

    if not skip_picker:
        wait_time = _check_and_consume_limit(user_id)
        if wait_time > 0:
            INLINE_CACHE.pop(inl_id, None)
            return await _edit_inline_text(bot, inline_msg_id, f"You are not a premium user. Please wait for a {wait_time}s cooldown.")
    if entry.get("is_details") and not skip_picker:
        return await _run_inline_details(context, inl_id, entry)

    if not skip_picker and use_fmt == "video" and not is_youtube_shorts_url(url) and supports_resolution_picker(url):
        matched_eng = None
        for check_fn, eng in (
            (supports_ytdlp_resolution, "ytdlp"),
            (supports_nekopoi_resolution, "nekopoi"),
            (supports_cosxplay_resolution, "cosxplay"),
            (supports_darknessporn_resolution, "darknessporn"),
            (supports_drakorid_resolution, "drakorid"),
            (supports_anichin_resolution, "anichin"),
            (supports_moviebox_resolution, "moviebox"),
            (supports_spankbang_resolution, "spankbang"),
            (supports_thisvid_resolution, "thisvid"),
        ):
            if check_fn(url):
                matched_eng = eng
                break
        if matched_eng:
            await _edit_inline_text(bot, inline_msg_id, _metadata_status(url), reply_markup=_inline_cancel_keyboard(inl_id))
            res_list, reason = await get_resolutions_detailed(url, engine=matched_eng)
            if entry.get("cancelled"):
                INLINE_CACHE.pop(inl_id, None)
                return
            if not res_list:
                INLINE_CACHE.pop(inl_id, None)
                msg = f"Unable to get resolutions.\n\n<code>{html.escape(str(reason))}</code>" if reason else "No valid resolutions available."
                return await _edit_inline_text(bot, inline_msg_id, msg)
            res_map = {}
            for r in res_list:
                h = int(r.get("height") or 0)
                fid = str(r.get("format_id") or "")
                if h and fid:
                    res_map[h] = {
                        "format_id": fid,
                        "has_audio": bool(r.get("has_audio")),
                        "filesize": int(r.get("filesize") or 0),
                        "total_size": int(r.get("total_size") or 0),
                        "server": r.get("server") or "",
                    }
            settings = get_user_settings(user_id)
            pref = int(settings.get("youtube_resolution") or 0)
            if pref > 720 and not is_premium_user(user_id):
                pref = 720
            if pref > 0:
                ph, picked = _pick_auto_resolution(res_map, pref)
                if ph and picked:
                    format_id = _format_id_for_engine(matched_eng, ph, picked)
                    has_audio = bool(picked.get("has_audio"))
                    engine = _engine_for_picked(matched_eng, picked)
                    known_size = int(picked.get("total_size") or 0)
                    skip_picker = True
            if not skip_picker:
                dl_id = uuid.uuid4().hex[:8]
                DL_CACHE[dl_id] = {
                    "url": url,
                    "user": user_id,
                    "chat_id": 0,
                    "chat_type": chat_type,
                    "inline_message_id": inline_msg_id,
                    "inline_id": inl_id,
                    "res_map": res_map,
                    "engine": matched_eng,
                    "ts": time.time(),
                }
                return await _edit_inline_text(bot, inline_msg_id, "<b>Select resolution</b>", reply_markup=res_keyboard(dl_id, res_list))

    waiting_picker = False
    await _edit_inline_text(bot, inline_msg_id, f"<b>Downloading {html.escape(platform)}...</b>", reply_markup=_inline_cancel_keyboard(inl_id))
    path = None
    current_stage = "scrape"
    try:
        async with _DL_GLOBAL_SEM:
            sem = _get_user_sem(user_id)
            async with sem:
                if is_tiktok(url):
                    async with TIKTOK_LOCK:
                        path = await tiktok_download(url, bot, 0, None, use_fmt, metadata_ready=True)
                        if isinstance(path, dict) and path.get("choice_required") == "tiktok_slideshow":
                            settings = get_user_settings(user_id)
                            auto_tt = str(settings.get("tiktok_slideshow") or "ask").lower()
                            if auto_tt != "ask":
                                fmt_map = {"images": "slideshow_images", "video": "slideshow_video", "audio": "mp3"}
                                mapped_fmt = fmt_map.get(auto_tt, "slideshow_video")
                                path = await tiktok_download(url, bot, 0, None, mapped_fmt, metadata_ready=True)
                                use_fmt = mapped_fmt
                            else:
                                dl_id = uuid.uuid4().hex[:8]
                                media = path.get("media") or {}
                                media["slideshow_choice_ready"] = True
                                DL_CACHE[dl_id] = {
                                    "url": url,
                                    "user": user_id,
                                    "chat_id": 0,
                                    "chat_type": chat_type,
                                    "inline_message_id": inline_msg_id,
                                    "inline_id": inl_id,
                                    "media": media,
                                    "ts": time.time(),
                                }
                                has_aud = bool(media.get("music_url") or media.get("music_urls"))
                                waiting_picker = True
                                return await _edit_inline_text(
                                    bot,
                                    inline_msg_id,
                                    "<b>TikTok Slideshow Detected</b>\n\nChoose output format:",
                                    reply_markup=tiktok_slideshow_keyboard(dl_id, has_audio=has_aud),
                                )
                        actual_path = path.get("path") if isinstance(path, dict) else path
                        result_kind = str((path or {}).get("kind") or "").lower() if isinstance(path, dict) else ""
                        should_val = use_fmt != "mp3" and result_kind != "audio" and not (isinstance(path, dict) and path.get("validated"))
                        if should_val and actual_path and await asyncio.to_thread(is_invalid_video, actual_path):
                            await _delete_file(actual_path, "invalid inline TikTok")
                            raise RuntimeError("Static video")
                else:
                    async with YTDLP_SEM:
                        path = await download_non_tiktok(
                            raw_url=url,
                            fmt_key=use_fmt,
                            bot=bot,
                            chat_id=0,
                            status_msg_id=None,
                            format_id=format_id,
                            has_audio=has_audio,
                            engine=engine,
                            metadata_ready=True,
                            known_size=known_size,
                            user_id=user_id,
                            chat_type=chat_type,
                            strict_adult=True,
                        )
        if entry.get("cancelled"):
            return
        current_stage = "prepare"
        path = await prepare_download_result_for_send(path, fmt_key=use_fmt)
        current_stage = "upload"
        await _edit_inline_text(bot, inline_msg_id, f"<b>Uploading {html.escape(platform)}...</b>")
        await _deliver_inline_media(bot, inline_msg_id, path, use_fmt, inl_id, entry)
        log.info("Inline download success | platform=%s url=%s user_id=%s", platform, url, user_id)
    except AdultContentNotAllowed as e:
        await _edit_inline_text(bot, inline_msg_id, _adult_block_text(e.reason))
    except Exception as e:
        err = str(e).strip() or repr(e)
        log.warning("Inline download failed | platform=%s stage=%s user_id=%s url=%s err=%r", platform, current_stage, user_id, url, e)
        public_err = html.escape(err[:1500])
        if "unsupported url" in err.lower():
            await _edit_inline_text(bot, inline_msg_id, f"<b>Unsupported URL</b>\n\n<code>{public_err}</code>")
        else:
            await _edit_inline_text(bot, inline_msg_id, f"<b>Download failed ({html.escape(platform)})</b>\n\n<code>{public_err}</code>")
    finally:
        if not waiting_picker:
            INLINE_CACHE.pop(inl_id, None)
        await _cleanup_download_result(path)

async def inline_dl_query(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from .router import _platform_label, _split_details_tokens, _supports_details

    iq = update.inline_query
    if not iq or not iq.from_user:
        return
    user = iq.from_user
    if is_blacklisted(user.id):
        await iq.answer([], cache_time=5, is_personal=True)
        return

    if int(user.id) not in OWNER_ID:
        joined = await is_joined_support_channel(user.id, context)
        if not joined:
            await iq.answer(
                [],
                cache_time=0,
                is_personal=True,
                button=InlineQueryResultsButton(text="Join Support Channel to use", start_parameter="inline_join"),
            )
            return

    _prune_inline_cache()
    query = (iq.query or "").strip()
    if not query:
        await iq.answer(
            [
                InlineQueryResultArticle(
                    id="help:empty",
                    title="Paste a video/photo link to download",
                    description="TikTok, Instagram, X, YouTube, Facebook, Reddit, Pinterest, Threads...",
                    input_message_content=InputTextMessageContent(
                        "Send <code>@bot &lt;url&gt;</code> in any chat to download media inline.",
                        parse_mode="HTML",
                    ),
                )
            ],
            cache_time=30,
            is_personal=True,
        )
        return

    is_details, cleaned_tokens = _split_details_tokens(query.split())
    prefer_mp3 = any(t.lower() in ("mp3", "audio", "--mp3", "--audio") for t in cleaned_tokens)
    urls = extract_all_urls(" ".join(cleaned_tokens), limit=1)
    if not urls:
        await iq.answer(
            [
                InlineQueryResultArticle(
                    id="help:nourl",
                    title="No valid URL found",
                    description="Paste a full https:// link after the bot username",
                    input_message_content=InputTextMessageContent("No valid URL provided.", parse_mode="HTML"),
                )
            ],
            cache_time=5,
            is_personal=True,
        )
        return

    try:
        url = validate_public_http_url(urls[0])
    except ValueError as e:
        await iq.answer(
            [
                InlineQueryResultArticle(
                    id="help:invalid",
                    title="Invalid URL",
                    description=str(e)[:120],
                    input_message_content=InputTextMessageContent(f"<b>Invalid URL:</b> <code>{html.escape(str(e))}</code>", parse_mode="HTML"),
                )
            ],
            cache_time=5,
            is_personal=True,
        )
        return

    chat_type = str(iq.chat_type or "private")
    ok, reason = _inline_premium_allowed(url, user.id, chat_type)
    if not ok:
        block_msg = _inline_block_message(reason, url=url)
        title = "Premium Required" if reason == "not_premium" else "Private Chat Only"
        desc = "Restricted to Premium Users only." if reason == "not_premium" else "NSFW inline downloads are only allowed in private chats."
        await iq.answer(
            [
                InlineQueryResultArticle(
                    id="help:blocked",
                    title=title,
                    description=desc,
                    input_message_content=InputTextMessageContent(block_msg, parse_mode="HTML"),
                )
            ],
            cache_time=5,
            is_personal=True,
        )
        return

    platform = _platform_label(url)
    inl_id = uuid.uuid4().hex[:10]
    INLINE_CACHE[inl_id] = {
        "url": url,
        "user": user.id,
        "user_id": user.id,
        "chat_type": chat_type,
        "ts": time.time(),
        "started": False,
        "cancelled": False,
        "inline_message_id": None,
        "fmt_key": "video",
        "is_details": False,
    }

    short_url = url if len(url) <= 64 else url[:61] + "..."
    kb = _inline_cancel_keyboard(inl_id)
    results = []

    video_art = InlineQueryResultArticle(
        id=f"v:{inl_id}",
        title=f"Download {platform} Video",
        description=short_url,
        input_message_content=InputTextMessageContent(f"<b>Preparing {html.escape(platform)} download...</b>", parse_mode="HTML"),
        reply_markup=kb,
    )
    results.append(video_art)

    if not (is_nekopoi_url(url) or is_thisvid_url(url)):
        audio_art = InlineQueryResultArticle(
            id=f"a:{inl_id}",
            title=f"Download {platform} Audio (MP3)",
            description=short_url,
            input_message_content=InputTextMessageContent(f"<b>Preparing {html.escape(platform)} audio...</b>", parse_mode="HTML"),
            reply_markup=kb,
        )
        if prefer_mp3:
            results.insert(0, audio_art)
        else:
            results.append(audio_art)

    if _supports_details(url):
        details_art = InlineQueryResultArticle(
            id=f"d:{inl_id}",
            title=f"Download {platform} + Details",
            description="Media with full post metadata caption",
            input_message_content=InputTextMessageContent(f"<b>Preparing {html.escape(platform)} details...</b>", parse_mode="HTML"),
            reply_markup=kb,
        )
        if is_details:
            results.insert(0, details_art)
        else:
            results.append(details_art)

    await iq.answer(results, cache_time=0, is_personal=True)


async def inline_dl_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chosen = update.chosen_inline_result
    if not chosen or not chosen.inline_message_id or not chosen.from_user:
        return
    rid = str(chosen.result_id or "")
    if ":" not in rid:
        return
    kind, inl_id = rid.split(":", 1)
    if kind not in ("v", "a", "d"):
        return
    entry = INLINE_CACHE.get(inl_id)
    if not entry or entry.get("started") or entry.get("cancelled"):
        return
    if int(chosen.from_user.id) != int(entry["user_id"]):
        return
    entry["started"] = True
    entry["inline_message_id"] = chosen.inline_message_id
    entry["fmt_key"] = "mp3" if kind == "a" else "video"
    entry["is_details"] = kind == "d"
    context.application.create_task(start_inline_dl(context, inl_id, entry))


async def inline_dl_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or not q.data:
        return
    parts = q.data.split(":", 3)
    if len(parts) < 3:
        return
    _, inl_id, action = parts[0], parts[1], parts[2]
    entry = INLINE_CACHE.get(inl_id)
    if not await guard_callback_owner(q, session_data=entry, alert_text="This download does not belong to you."):
        return
    if not entry:
        await q.answer("Request expired.", show_alert=True)
        if q.inline_message_id:
            await _edit_inline_text(context.bot, q.inline_message_id, "Request expired.")
        return

    if action == "cancel":
        entry["cancelled"] = True
        INLINE_CACHE.pop(inl_id, None)
        await q.answer("Cancelled.")
        if q.inline_message_id:
            await _edit_inline_text(context.bot, q.inline_message_id, "Cancelled.")
        return
    if action == "go":
        if entry.get("started"):
            return await q.answer("Download already in progress...")
        if int(q.from_user.id) not in OWNER_ID:
            joined = await is_joined_support_channel(q.from_user.id, context)
            if not joined:
                return await q.answer("Please join the support channel first.", show_alert=True)
        if not q.inline_message_id:
            return await q.answer()
        entry["started"] = True
        entry["inline_message_id"] = q.inline_message_id
        await q.answer("Starting download...")
        context.application.create_task(start_inline_dl(context, inl_id, entry))
