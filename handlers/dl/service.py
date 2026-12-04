import asyncio
import html
import json
import logging
import os
import re
import subprocess
import threading
import time
import uuid

from telegram import InputMediaPhoto, InputMediaVideo
from telegram.error import RetryAfter
from utils.rich_stream import send_rich_media_group

from .anichin.main import anichin_download, is_anichin_url
from .asiangirl.main import asiangirl_download, is_asiangirl_url
from .bdsmlust.main import bdsmlust_download, is_bdsmlust_url
from .bunkr.main import bunkr_download, is_bunkr_url
from .constants import MAX_TG_SIZE, TMP_DIR
from .cosplaytele.main import cosplaytele_download, is_cosplaytele_url
from .cosxplay.main import cosxplay_download, is_cosxplay_url
from .darknessporn.main import darknessporn_download, is_darknessporn_url
from .dispatch import Route, dispatch
from .drakorid.main import drakorid_download, is_drakorid_url
from .facebook.main import facebook_download, is_facebook_url
from .femdomvc.main import femdomvc_download, is_femdomvc_url
from .heavyr.main import heavyr_download, is_heavyr_url
from .instagram.main import instagram_api_download, is_instagram_url
from .moviebox.main import is_moviebox_url, moviebox_download
from .mtproto_uploader import try_send_video_via_mtproto
from .nekopoi.main import is_nekopoi_url, nekopoi_download
from .pawchive.main import is_pawchive_url, pawchive_download
from .pinterest.main import is_pinterest_url, pinterest_download
from .punishworld.main import is_punishworld_url, punishworld_download
from .pyrogram_uploader import try_send_video_via_pyrogram
from .reddit.main import is_reddit_url, reddit_download
from .remux import make_video_thumbnail, video_meta
from .retrotube.main import is_retrotube_url, retrotube_download
from .simontok.main import is_simontok_url, simontok_download
from .spankbang.main import is_spankbang_url, spankbang_download
from .stages import stage
from .thisvid.main import is_thisvid_url, thisvid_download
from .threads.main import is_threads_url, threads_download
from .twitter.main import is_x_url, twitter_download
from .utils import detect_media_type, sanitize_filename
from .youtube.main import download_youtube_post, is_youtube_post_url, is_youtube_url
from .ytdlp import gallerydl_fallback, ytdlp_download
log = logging.getLogger(__name__)

_BOT_FIRST_NAME_CACHE = None

_ALBUM_CHUNK_SIZE = 10
_ALBUM_CHUNK_COOLDOWN = 5
_RICH_ALBUM_VIDEO_MAX_BYTES = MAX_TG_SIZE
_UPLOAD_ENGINE_DEFAULT = os.getenv("UPLOAD_ENGINE", "pyrofork").strip()
_UPLOAD_ENGINE_STATE_FILE = os.getenv("UPLOAD_ENGINE_STATE_FILE", "data/upload_engine.json")
_UPLOAD_ENGINE_CACHE = None
_UPLOAD_ENGINE_NAMES = {"0": "telethon", "1": "pyrofork"}
_UPLOAD_ENGINE_ALIASES = {"0": "0", "telethon": "0", "mtproto": "0", "1": "1", "pyrofork": "1", "pyrogram": "1", "pyro": "1"}
_engine_lock = threading.Lock()

PLATFORM_ROUTES = (
    Route(is_instagram_url, instagram_api_download, "instagram", soft=True),
    Route(is_pinterest_url, pinterest_download, "pinterest"),
    Route(is_facebook_url, facebook_download, "facebook"),
    Route(is_reddit_url, reddit_download, "reddit"),
    Route(is_x_url, twitter_download, "twitter"),
    Route(is_threads_url, threads_download, "threads"),
    Route(is_retrotube_url, retrotube_download, "retrotube"),
    Route(is_pawchive_url, pawchive_download, "pawchive"),
    Route(is_cosxplay_url, cosxplay_download, "cosxplay"),
    Route(is_nekopoi_url, nekopoi_download, "nekopoi"),
    Route(is_punishworld_url, punishworld_download, "punishworld"),
    Route(is_simontok_url, simontok_download, "simontok"),
    Route(is_bunkr_url, bunkr_download, "bunkr"),
    Route(is_darknessporn_url, darknessporn_download, "darknessporn"),
    Route(is_drakorid_url, drakorid_download, "drakorid"),
    Route(is_anichin_url, anichin_download, "anichin"),
    Route(is_moviebox_url, moviebox_download, "moviebox"),
    Route(is_femdomvc_url, femdomvc_download, "femdomvc"),
    Route(is_asiangirl_url, asiangirl_download, "asiangirl"),
    Route(is_bdsmlust_url, bdsmlust_download, "bdsmlust"),
    Route(is_heavyr_url, heavyr_download, "heavyr"),
    Route(is_cosplaytele_url, cosplaytele_download, "cosplaytele"),
    Route(is_spankbang_url, spankbang_download, "spankbang"),
    Route(is_thisvid_url, thisvid_download, "thisvid"),
    Route(is_youtube_post_url, download_youtube_post, "youtube_post"),
)


def _normalize_upload_engine(value: str | int | None) -> str:
    raw = str(value if value is not None else _UPLOAD_ENGINE_DEFAULT).strip().lower()
    return _UPLOAD_ENGINE_ALIASES.get(raw, _UPLOAD_ENGINE_ALIASES.get(_UPLOAD_ENGINE_DEFAULT.strip().lower(), "1"))


def _load_upload_engine() -> str:
    global _UPLOAD_ENGINE_CACHE
    if _UPLOAD_ENGINE_CACHE is not None:
        return _UPLOAD_ENGINE_CACHE
    engine = _normalize_upload_engine(_UPLOAD_ENGINE_DEFAULT)
    try:
        if os.path.exists(_UPLOAD_ENGINE_STATE_FILE):
            with open(_UPLOAD_ENGINE_STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            engine = _normalize_upload_engine(data.get("engine", engine))
    except Exception as e:
        log.warning("Failed to load upload engine state | file=%s err=%r", _UPLOAD_ENGINE_STATE_FILE, e)
    _UPLOAD_ENGINE_CACHE = engine
    return engine


def get_upload_engine() -> str:
    return _load_upload_engine()


def get_upload_engine_name() -> str:
    return _UPLOAD_ENGINE_NAMES.get(get_upload_engine(), "pyrofork")


def set_upload_engine(value: str) -> str:
    global _UPLOAD_ENGINE_CACHE
    engine = _normalize_upload_engine(value)
    with _engine_lock:
        _UPLOAD_ENGINE_CACHE = engine
        try:
            os.makedirs(os.path.dirname(_UPLOAD_ENGINE_STATE_FILE) or ".", exist_ok=True)
            tmp = f"{_UPLOAD_ENGINE_STATE_FILE}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"engine": engine, "name": _UPLOAD_ENGINE_NAMES.get(engine, "pyrofork"), "updated_at": int(time.time())}, f)
            os.replace(tmp, _UPLOAD_ENGINE_STATE_FILE)
            log.info("Upload engine state saved | engine=%s name=%s", engine, _UPLOAD_ENGINE_NAMES.get(engine, "pyrofork"))
        except Exception as e:
            log.warning("Failed to save upload engine state | file=%s err=%r", _UPLOAD_ENGINE_STATE_FILE, e)
    return engine
async def _try_send_video_via_upload_engine(bot, chat_id, status_msg_id, file_path, caption, reply_to=None, message_thread_id=None, duration=None, width=None, height=None, thumb_path=None, has_spoiler=False):
    if not status_msg_id:
        log.debug("Silent mode detected, using custom upload engine without progress updates")
    engine = get_upload_engine()
    try:
        if engine == "1":
            return await try_send_video_via_pyrogram(
                bot=bot,
                chat_id=chat_id,
                status_msg_id=status_msg_id,
                file_path=file_path,
                caption=caption,
                reply_to=reply_to,
                message_thread_id=message_thread_id,
                duration=duration,
                width=width,
                height=height,
                thumb_path=thumb_path,
                has_spoiler=has_spoiler,
            )
        if engine == "0":
            return await try_send_video_via_mtproto(
                bot=bot,
                chat_id=chat_id,
                status_msg_id=status_msg_id,
                file_path=file_path,
                caption=caption,
                reply_to=reply_to,
                message_thread_id=message_thread_id,
                duration=duration,
                width=width,
                height=height,
                thumb_path=thumb_path,
                has_spoiler=has_spoiler,
            )
        log.warning("Unsupported upload engine ignored | value=%s", engine)
        return False
    except Exception as e:
        log.warning("Upload engine failed, fallback to PTB | engine=%s name=%s file=%s err=%r", engine, _UPLOAD_ENGINE_NAMES.get(engine, "unknown"), os.path.basename(file_path or ""), e)
        return False


async def reencode_mp3(src_path: str, cover_path: str | None = None, title: str = "", artist: str = "") -> str:
    fixed_path = f"{TMP_DIR}/{uuid.uuid4().hex}.mp3"

    def _run():
        result = subprocess.run(
            ["ffmpeg", "-y", "-i", src_path, "-vn", "-acodec", "libmp3lame", "-ab", "192k", "-ar", "44100", fixed_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=300,
        )
        if result.returncode != 0:
            raise RuntimeError(f"FFmpeg re-encode failed with exit code {result.returncode}")
        if not os.path.exists(fixed_path) or os.path.getsize(fixed_path) <= 0:
            raise RuntimeError("FFmpeg re-encode failed")
        _embed_audio_metadata(fixed_path, cover_path, title, artist)
        return fixed_path
    return await asyncio.to_thread(_run)


def _embed_audio_metadata(path: str, cover_path: str | None, title: str, artist: str):
    try:
        from mutagen.id3 import APIC, ID3, TIT2, TPE1, error as id3_error
        from mutagen.mp3 import MP3
    except Exception as e:
        log.debug("mutagen unavailable, skipping ID3 embed | err=%r", e)
        return
    try:
        audio = MP3(path, ID3=ID3)
        try:
            audio.add_tags()
        except id3_error:
            pass
        if title:
            audio.tags.add(TIT2(encoding=3, text=[title[:120]]))
        if artist:
            audio.tags.add(TPE1(encoding=3, text=[artist[:80]]))
        if cover_path and os.path.exists(cover_path) and os.path.getsize(cover_path) > 0:
            thumb_out = f"{TMP_DIR}/{uuid.uuid4().hex}_cover.jpg"
            try:
                subprocess.run(
                    ["ffmpeg", "-y", "-i", cover_path, "-vf", "scale='min(320,iw)':-2", "-q:v", "4", thumb_out],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30,
                )
                data = None
                if os.path.exists(thumb_out) and os.path.getsize(thumb_out) > 0:
                    with open(thumb_out, "rb") as fh:
                        data = fh.read()
                if data:
                    audio.tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=data))
            finally:
                _delete_file_silent(thumb_out)
        audio.save(v2_version=3)
        log.info(
            "MP3 metadata embedded | file=%s title=%r artist=%r cover=%s",
            os.path.basename(path), title, artist, bool(cover_path),
        )
    except Exception as e:
        log.warning("Failed to embed MP3 metadata | file=%s err=%r", os.path.basename(path), e)


def _delete_file_silent(path: str | None):
    if not path:
        return
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


async def _ensure_photo_size(file_path: str) -> str:
    if not file_path or not os.path.exists(file_path) or os.path.getsize(file_path) < 10000000:
        return file_path

    log.info("Photo exceeds 10MB limit, compressing | file=%s", os.path.basename(file_path))
    stem, ext = os.path.splitext(file_path)
    target_path = file_path if ext.lower() in (".jpg", ".jpeg") else f"{stem}.jpg"
    tmp_path = f"{stem}_compressed.jpg"

    def _run():
        cmd = [
            "ffmpeg", "-y", "-i", file_path,
            "-vf", "scale='min(3840,iw)':'min(3840,ih)':force_original_aspect_ratio=decrease",
            "-q:v", "4", tmp_path,
        ]
        result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
        if result.returncode != 0:
            _delete_file_silent(tmp_path)
            log.warning("Photo compression failed, keeping original | file=%s rc=%s", os.path.basename(file_path), result.returncode)

    await asyncio.to_thread(_run)

    if os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 0:
        await asyncio.to_thread(os.replace, tmp_path, target_path)
        if target_path != file_path:
            await asyncio.to_thread(_delete_file_silent, file_path)
        return target_path
    return file_path


def _clean_caption_from_path(path: str) -> str:
    raw_name = os.path.splitext(os.path.basename(path))[0]
    parts = raw_name.split("_", 1)
    if len(parts) == 2 and len(parts[0]) >= 10 and all(c in "0123456789abcdef" for c in parts[0].lower()):
        text = parts[1]
    else:
        text = raw_name
    return text.strip() or "Media"


def _build_safe_caption(title: str, bot_name: str, max_len: int = 1024) -> str:
    clean_title = (title or "Media").strip()
    safe_bot = html.escape(bot_name or "Bot")
    suffix = f"\n\n🪄 <i>Powered by {safe_bot}</i>"
    prefix = "<blockquote expandable>🎬 "
    closing = "</blockquote>"
    full = f"{prefix}{html.escape(clean_title)}{closing}{suffix}"
    if len(full) <= max_len:
        return full
    allowed = max_len - len(prefix) - len(closing) - len(suffix) - 3
    if allowed < 1:
        allowed = 1
    short_title = clean_title[:allowed].rstrip() + "..."
    return f"{prefix}{html.escape(short_title)}{closing}{suffix}"


def _build_safe_photo_caption(title: str, bot_name: str, max_len: int = 1024) -> str:
    clean_title = (title or "Image").strip()
    safe_bot = html.escape(bot_name or "Bot")
    suffix = f"\n\n🪄 <i>Powered by {safe_bot}</i>"
    prefix = "<blockquote expandable>🖼️ "
    closing = "</blockquote>"
    full = f"{prefix}{html.escape(clean_title)}{closing}{suffix}"
    if len(full) <= max_len:
        return full
    allowed = max_len - len(prefix) - len(closing) - len(suffix) - 3
    if allowed < 1:
        allowed = 1
    short_title = clean_title[:allowed].rstrip() + "..."
    return f"{prefix}{html.escape(short_title)}{closing}{suffix}"


def _is_reply_not_found_error(exc: Exception) -> bool:
    text = (str(exc) or "").lower()
    keys = ("replied message not found", "message to be replied not found", "reply message not found", "reply_to_message_id")
    return any(k in text for k in keys)


async def _get_bot_name(bot) -> str:
    global _BOT_FIRST_NAME_CACHE

    if _BOT_FIRST_NAME_CACHE:
        return _BOT_FIRST_NAME_CACHE

    try:
        me = await bot.get_me()
        _BOT_FIRST_NAME_CACHE = me.first_name or "Bot"
    except Exception as e:
        log.warning("Failed to resolve bot name | err=%r", e)
        _BOT_FIRST_NAME_CACHE = "Bot"

    return _BOT_FIRST_NAME_CACHE


async def _safe_edit_status(bot, chat_id, message_id, text: str):
    if not message_id:
        return
    try:
        await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, parse_mode="HTML")
    except RetryAfter as e:
        retry_after = max(int(getattr(e, "retry_after", 3)), 1)
        log.warning("RetryAfter while editing status skipped | chat_id=%s wait=%s", chat_id, retry_after)
    except Exception as e:
        if "message is not modified" in (str(e) or "").lower():
            return
        log.warning("Failed to edit status message | chat_id=%s message_id=%s err=%s", chat_id, message_id, e)


async def _set_uploading_status(bot, chat_id, status_msg_id, kind: str):
    label = {
        "audio": "🎵 <b>Uploading audio...</b>",
        "video": "🎬 <b>Uploading video...</b>",
        "photo": "🖼️ <b>Uploading photo...</b>",
        "album": "🖼️ <b>Uploading album...</b>",
    }.get(kind, "<b>Uploading...</b>")
    action = {
        "audio": "upload_audio",
        "video": "upload_video",
        "photo": "upload_photo",
        "album": "upload_photo",
    }.get(kind, "typing")

    if status_msg_id:
        await _safe_edit_status(bot=bot, chat_id=chat_id, message_id=status_msg_id, text=label)

    try:
        await bot.send_chat_action(chat_id=chat_id, action=action)
    except RetryAfter as e:
        retry_after = max(int(getattr(e, "retry_after", 3)), 1)
        log.warning("RetryAfter while sending chat action | chat_id=%s wait=%s", chat_id, retry_after)
        await asyncio.sleep(retry_after + 1)
    except Exception as e:
        log.warning("Failed to send chat action | chat_id=%s action=%s err=%s", chat_id, action, e)


def _safe_seek(handle, label: str, chat_id):
    if not handle or not hasattr(handle, "seek"):
        return
    try:
        handle.seek(0)
    except Exception as e:
        log.warning("Failed to seek %s file handle | chat_id=%s err=%r", label, chat_id, e)


def _safe_close(handle, label: str, chat_id):
    if not handle:
        return
    try:
        handle.close()
    except Exception as e:
        log.warning("Failed to close %s file handle | chat_id=%s err=%r", label, chat_id, e)


async def _delete_file(path: str | None, label: str):
    if not path:
        return
    try:
        if os.path.exists(path):
            os.remove(path)
            log.info("Delete %s file %s successfully", label, os.path.basename(path))
    except Exception as e:
        log.warning("Failed to delete %s file | path=%s err=%r", label, path, e)


async def _send_media_group_with_fallback(bot, chat_id, media, reply_to=None, message_thread_id=None):
    while True:
        try:
            started = time.monotonic()
            result = await bot.send_media_group(chat_id=chat_id, media=media, reply_to_message_id=reply_to, message_thread_id=message_thread_id)
            log.info("Telegram send done | chat_id=%s func=send_media_group elapsed=%.2fs", chat_id, time.monotonic() - started)
            return result
        except RetryAfter as e:
            retry_after = max(int(getattr(e, "retry_after", 3)), 1)
            log.warning("RetryAfter send_media_group | chat_id=%s wait=%s", chat_id, retry_after)
            await asyncio.sleep(retry_after + 1)
        except Exception as e:
            if reply_to and _is_reply_not_found_error(e):
                reply_to = None
                continue
            log.exception("Failed to send media group | chat_id=%s", chat_id)
            raise


async def _send_photo_with_fallback(bot, chat_id, photo, caption, reply_to=None, message_thread_id=None, has_spoiler=False):
    kwargs = {
        "chat_id": chat_id,
        "photo": photo,
        "caption": caption,
        "parse_mode": "HTML",
        "reply_to_message_id": reply_to,
        "message_thread_id": message_thread_id,
        "disable_notification": True,
    }
    if has_spoiler:
        kwargs["has_spoiler"] = True
    while True:
        try:
            started = time.monotonic()
            result = await bot.send_photo(**kwargs)
            log.info("Telegram send done | chat_id=%s func=send_photo elapsed=%.2fs", chat_id, time.monotonic() - started)
            return result
        except RetryAfter as e:
            retry_after = max(int(getattr(e, "retry_after", 3)), 1)
            log.warning("RetryAfter send_photo | chat_id=%s wait=%s", chat_id, retry_after)
            await asyncio.sleep(retry_after + 1)
        except Exception as e:
            if kwargs.get("reply_to_message_id") and _is_reply_not_found_error(e):
                kwargs.pop("reply_to_message_id", None)
                continue
            log.exception("Failed to send photo | chat_id=%s", chat_id)
            raise


async def _send_video_with_fallback(bot, chat_id, video, caption, reply_to=None, message_thread_id=None, supports_streaming=True, duration=None, width=None, height=None, thumbnail=None, has_spoiler=False):
    kwargs = {
        "chat_id": chat_id,
        "video": video,
        "caption": caption,
        "parse_mode": "HTML",
        "supports_streaming": supports_streaming,
        "reply_to_message_id": reply_to,
        "message_thread_id": message_thread_id,
        "disable_notification": True,
    }
    if has_spoiler:
        kwargs["has_spoiler"] = True
    if duration:
        kwargs["duration"] = int(duration)
    if width:
        kwargs["width"] = int(width)
    if height:
        kwargs["height"] = int(height)
    if thumbnail:
        kwargs["thumbnail"] = thumbnail
    while True:
        try:
            started = time.monotonic()
            result = await bot.send_video(**kwargs)
            log.info("Telegram send done | chat_id=%s func=send_video elapsed=%.2fs", chat_id, time.monotonic() - started)
            return result
        except RetryAfter as e:
            retry_after = max(int(getattr(e, "retry_after", 3)), 1)
            log.warning("RetryAfter send_video | chat_id=%s wait=%s", chat_id, retry_after)
            await asyncio.sleep(retry_after + 1)
        except Exception as e:
            if kwargs.get("reply_to_message_id") and _is_reply_not_found_error(e):
                _safe_seek(video, "video", chat_id)
                _safe_seek(thumbnail, "thumbnail", chat_id)
                kwargs.pop("reply_to_message_id", None)
                continue
            log.exception("Failed to send video | chat_id=%s", chat_id)
            raise


async def _send_animation_with_fallback(bot, chat_id, animation, caption, reply_to=None, message_thread_id=None, duration=None, width=None, height=None, thumbnail=None, has_spoiler=False):
    kwargs = {
        "chat_id": chat_id,
        "animation": animation,
        "caption": caption,
        "parse_mode": "HTML",
        "reply_to_message_id": reply_to,
        "message_thread_id": message_thread_id,
        "disable_notification": True,
    }
    if has_spoiler:
        kwargs["has_spoiler"] = True
    if duration:
        kwargs["duration"] = int(duration)
    if width:
        kwargs["width"] = int(width)
    if height:
        kwargs["height"] = int(height)
    if thumbnail:
        kwargs["thumbnail"] = thumbnail
    while True:
        try:
            started = time.monotonic()
            result = await bot.send_animation(**kwargs)
            log.info("Telegram send done | chat_id=%s func=send_animation elapsed=%.2fs", chat_id, time.monotonic() - started)
            return result
        except RetryAfter as e:
            retry_after = max(int(getattr(e, "retry_after", 3)), 1)
            log.warning("RetryAfter send_animation | chat_id=%s wait=%s", chat_id, retry_after)
            await asyncio.sleep(retry_after + 1)
        except Exception as e:
            if kwargs.get("reply_to_message_id") and _is_reply_not_found_error(e):
                _safe_seek(animation, "animation", chat_id)
                _safe_seek(thumbnail, "thumbnail", chat_id)
                kwargs.pop("reply_to_message_id", None)
                continue
            log.exception("Failed to send animation | chat_id=%s", chat_id)
            raise


async def _send_audio_with_fallback(bot, chat_id, audio, title, performer, filename, reply_to=None, message_thread_id=None, thumbnail=None):
    kwargs = {
        "chat_id": chat_id,
        "audio": audio,
        "title": title,
        "performer": performer,
        "filename": filename,
        "reply_to_message_id": reply_to,
        "message_thread_id": message_thread_id,
        "disable_notification": True,
    }
    if thumbnail:
        kwargs["thumbnail"] = thumbnail
    while True:
        try:
            started = time.monotonic()
            result = await bot.send_audio(**kwargs)
            log.info("Telegram send done | chat_id=%s func=send_audio elapsed=%.2fs", chat_id, time.monotonic() - started)
            return result
        except RetryAfter as e:
            retry_after = max(int(getattr(e, "retry_after", 3)), 1)
            log.warning("RetryAfter send_audio | chat_id=%s wait=%s", chat_id, retry_after)
            await asyncio.sleep(retry_after + 1)
        except Exception as e:
            if kwargs.get("reply_to_message_id") and _is_reply_not_found_error(e):
                kwargs.pop("reply_to_message_id", None)
                continue
            log.exception("Failed to send audio | chat_id=%s", chat_id)
            raise


async def _cleanup_album_files(items: list[dict]):
    for item in items:
        await _delete_file(item.get("path"), "download")
        if item.get("thumb"):
            await _delete_file(item.get("thumb"), "thumbnail")


async def _cleanup_single_file(path: str | None):
    await _delete_file(path, "download")


async def _send_media_group_result(bot, chat_id, reply_to, result: dict, message_thread_id=None, has_spoiler=False):
    items = result.get("items") or []
    if not items:
        raise RuntimeError("Album result is empty")
    if has_spoiler or any(bool(item.get("has_spoiler")) for item in items):
        log.info(
            "Album sent with spoiler | chat_id=%s items=%s",
            chat_id, len(items),
        )
    title = (result.get("title") or "Media").strip() or "Media"
    bot_name = await _get_bot_name(bot)
    caption = _build_safe_photo_caption(title, bot_name)
    chunks = [items[i:i + _ALBUM_CHUNK_SIZE] for i in range(0, len(items), _ALBUM_CHUNK_SIZE)]
    for idx, chunk in enumerate(chunks):
        media = []
        handles = []
        try:
            for i, item in enumerate(chunk):
                file_path = item.get("path")
                media_url = str(item.get("url") or "").strip()
                media_type = str(item.get("type") or "").strip().lower()
                item_spoiler = has_spoiler or bool(item.get("has_spoiler"))
                is_first = idx == 0 and i == 0
                item_caption = caption if is_first else None
                item_parse_mode = "HTML" if is_first else None
                if file_path and os.path.exists(file_path):
                    detected = detect_media_type(file_path)
                    if file_path.lower().endswith(".gif"):
                        log.warning("Skipping unconverted GIF in album | chat_id=%s path=%s", chat_id, os.path.basename(file_path))
                        continue
                    if detected == "photo":
                        file_path = await _ensure_photo_size(file_path)
                        item["path"] = file_path
                    fh = open(file_path, "rb")
                    handles.append((fh, os.path.basename(file_path)))
                    if detected == "video":
                        vid_kwargs = {
                            "media": fh,
                            "caption": item_caption,
                            "parse_mode": item_parse_mode,
                            "supports_streaming": True,
                        }
                        if item_spoiler:
                            vid_kwargs["has_spoiler"] = True
                        meta = item.get("meta") or {}
                        if meta.get("duration"):
                            vid_kwargs["duration"] = int(meta["duration"])
                        if meta.get("width"):
                            vid_kwargs["width"] = int(meta["width"])
                        if meta.get("height"):
                            vid_kwargs["height"] = int(meta["height"])

                        thumb_path = item.get("thumb")
                        if thumb_path and os.path.exists(thumb_path):
                            thumb_fh = open(thumb_path, "rb")
                            handles.append((thumb_fh, os.path.basename(thumb_path)))
                            vid_kwargs["thumbnail"] = thumb_fh

                        media.append(InputMediaVideo(**vid_kwargs))
                    else:
                        photo_kwargs = {"media": fh, "caption": item_caption, "parse_mode": item_parse_mode}
                        if item_spoiler:
                            photo_kwargs["has_spoiler"] = True
                        media.append(InputMediaPhoto(**photo_kwargs))
                    continue
                if media_url:
                    if media_type == "video":
                        vid_kwargs = {"media": media_url, "caption": item_caption, "parse_mode": item_parse_mode, "supports_streaming": True}
                        if item_spoiler:
                            vid_kwargs["has_spoiler"] = True
                        media.append(InputMediaVideo(**vid_kwargs))
                    else:
                        photo_kwargs = {"media": media_url, "caption": item_caption, "parse_mode": item_parse_mode}
                        if item_spoiler:
                            photo_kwargs["has_spoiler"] = True
                        media.append(InputMediaPhoto(**photo_kwargs))
                    continue
                log.warning("Skipping media group item because file/url is missing | chat_id=%s item=%s", chat_id, item)
            if not media:
                log.warning("No valid media items to send in chunk | chat_id=%s chunk_index=%s", chat_id, idx)
                continue
            await _send_media_group_with_fallback(bot=bot, chat_id=chat_id, media=media, reply_to=reply_to if idx == 0 else None, message_thread_id=message_thread_id)
            if idx < len(chunks) - 1 and _ALBUM_CHUNK_COOLDOWN > 0:
                await asyncio.sleep(_ALBUM_CHUNK_COOLDOWN)
        finally:
            for fh, name in handles:
                _safe_close(fh, f"album media {name}", chat_id)
def _rich_slideshow_label(fmt_key: str, source: str) -> str:
    key = (fmt_key or "").strip().lower()
    src = (source or "").strip().lower()
    if key in ("slideshow_images", "slideshow_video") or src == "tiktok":
        return "TikTok Slideshow"
    if src in ("instagram", "ig"):
        return "Instagram"
    if src in ("x", "twitter"):
        return "X / Twitter"
    if src == "threads":
        return "Threads"
    if src == "reddit":
        return "Reddit"
    if src == "pinterest":
        return "Pinterest"
    if src == "facebook":
        return "Facebook"
    if src in ("pixiv", "gallery-dl", "gallerydl"):
        return "Pixiv"
    if src:
        return src.capitalize()
    return "Media"


async def _try_send_rich_media_group(bot, chat_id, reply_to, result: dict, fmt_key: str, message_thread_id=None, has_spoiler=False) -> bool:
    items = result.get("items") or []
    if len(items) < 2:
        return False
    prepared: list[dict] = []
    for it in items:
        p = it.get("path")
        if not p or not os.path.exists(p):
            return False
        kind = detect_media_type(p)
        if kind not in ("photo", "video"):
            return False
        if kind == "video" and os.path.getsize(p) > _RICH_ALBUM_VIDEO_MAX_BYTES:
            log.info(
                "Rich media group skipped | chat_id=%s reason=video_too_large size=%s limit=%s",
                chat_id, os.path.getsize(p), _RICH_ALBUM_VIDEO_MAX_BYTES,
            )
            return False
        if kind == "photo":
            p = await _ensure_photo_size(p)
            it["path"] = p
        entry = {"path": p, "type": kind, "thumb": it.get("thumb"), "meta": dict(it.get("meta") or {})}
        if has_spoiler or bool(it.get("has_spoiler")):
            entry["has_spoiler"] = True
        prepared.append(entry)

    videos = [e for e in prepared if e["type"] == "video"]
    missing = [e for e in videos if not (e["meta"].get("width") and e["meta"].get("height"))]
    if missing:
        metas = await asyncio.gather(
            *(asyncio.to_thread(video_meta, e["path"]) for e in missing),
            return_exceptions=True,
        )
        for entry, meta in zip(missing, metas):
            if isinstance(meta, dict):
                for key in ("duration", "width", "height"):
                    if meta.get(key) and not entry["meta"].get(key):
                        entry["meta"][key] = meta[key]

    title = (result.get("title") or "").strip()
    source = str(result.get("source") or "").strip()
    bot_name = await _get_bot_name(bot)
    credit = f"🪄 Powered by {bot_name or 'Bot'}"
    caption = title or _rich_slideshow_label(fmt_key, source)

    chunks = [prepared[i:i + _ALBUM_CHUNK_SIZE] for i in range(0, len(prepared), _ALBUM_CHUNK_SIZE)]
    for idx, chunk in enumerate(chunks):
        try:
            await send_rich_media_group(
                bot=bot,
                chat_id=chat_id,
                items=chunk,
                caption=caption,
                credit=credit,
                message_thread_id=message_thread_id,
                reply_to_message_id=reply_to if idx == 0 else None,
            )
        except Exception as e:
            log.warning(
                "Rich media group failed | chat_id=%s chunk=%s/%s err=%r",
                chat_id, idx + 1, len(chunks), e,
            )
            if idx == 0:
                return False
            await _send_media_group_result(
                bot=bot,
                chat_id=chat_id,
                reply_to=reply_to,
                result={"items": items[idx * _ALBUM_CHUNK_SIZE:], "title": title},
                message_thread_id=message_thread_id,
                has_spoiler=has_spoiler,
            )
            return True
        if idx < len(chunks) - 1 and _ALBUM_CHUNK_COOLDOWN > 0:
            await asyncio.sleep(_ALBUM_CHUNK_COOLDOWN)
    log.info(
        "Rich media group sent successfully | chat_id=%s count=%s photos=%s videos=%s chunks=%s source=%s",
        chat_id, len(prepared),
        sum(1 for e in prepared if e["type"] == "photo"),
        sum(1 for e in prepared if e["type"] == "video"),
        len(chunks), source or fmt_key,
    )
    return True


async def send_downloaded_media(bot, chat_id, reply_to, status_msg_id, path, fmt_key, message_thread_id=None, has_spoiler=False):
    if isinstance(path, dict) and path.get("items"):
        all_items = path.get("items") or []
        album_items = [it for it in all_items if it.get("type") != "animation"]
        anim_items = [it for it in all_items if it.get("type") == "animation"]

        split_videos = []
        kept = []
        for it in album_items:
            p = it.get("path")
            if (it.get("type") or "").lower() == "video" and p and os.path.exists(p) and os.path.getsize(p) > _RICH_ALBUM_VIDEO_MAX_BYTES:
                split_videos.append(it)
                continue
            kept.append(it)
        album_items = kept

        if len(album_items) == 1:
            it = album_items[0]
            single_payload = {
                "path": it.get("path"),
                "title": path.get("title"),
                "thumb": it.get("thumb"),
                "meta": it.get("meta"),
            }
            await send_downloaded_media(
                bot=bot, chat_id=chat_id, reply_to=reply_to,
                status_msg_id=status_msg_id, path=single_payload,
                fmt_key=fmt_key, message_thread_id=message_thread_id,
                has_spoiler=has_spoiler or bool(it.get("has_spoiler")),
            )
        elif len(album_items) > 1:
            path = {**path, "items": album_items}
            await _set_uploading_status(bot, chat_id, status_msg_id, "album")
            try:
                sent = await _try_send_rich_media_group(
                    bot=bot, chat_id=chat_id, reply_to=reply_to,
                    result=path, fmt_key=fmt_key, message_thread_id=message_thread_id,
                    has_spoiler=has_spoiler,
                )
                if not sent:
                    await _send_media_group_result(bot=bot, chat_id=chat_id, reply_to=reply_to, result=path, message_thread_id=message_thread_id, has_spoiler=has_spoiler)
            finally:
                await _cleanup_album_files(album_items)

        for it in split_videos:
            video_path = it.get("path")
            if not video_path or not os.path.exists(video_path):
                continue
            try:
                await send_downloaded_media(
                    bot=bot, chat_id=chat_id, reply_to=reply_to,
                    status_msg_id=status_msg_id,
                    path={"path": video_path, "title": path.get("title"), "thumb": it.get("thumb"), "meta": it.get("meta")},
                    fmt_key="video", message_thread_id=message_thread_id,
                    has_spoiler=has_spoiler or bool(it.get("has_spoiler")),
                )
            except Exception as e:
                log.warning("Separate video send failed | path=%s err=%r", video_path, e)
                await _delete_file(video_path, "separate video")

        if anim_items:
            bot_name = await _get_bot_name(bot)
            title = (path.get("title") or "Animation").strip() or "Animation"
            caption = _build_safe_caption(title, bot_name)
            for anim in anim_items:
                anim_path = anim.get("path")
                if not anim_path or not os.path.exists(anim_path):
                    continue
                thumb_path = anim.get("thumb")
                meta = anim.get("meta") or {}
                anim_fh = None
                thumb_fh = None
                try:
                    await _set_uploading_status(bot, chat_id, status_msg_id, "video")
                    anim_fh = open(anim_path, "rb")
                    if thumb_path and os.path.exists(thumb_path):
                        thumb_fh = open(thumb_path, "rb")
                    await _send_animation_with_fallback(
                        bot=bot,
                        chat_id=chat_id,
                        animation=anim_fh,
                        caption=caption,
                        reply_to=reply_to,
                        message_thread_id=message_thread_id,
                        duration=meta.get("duration"),
                        width=meta.get("width"),
                        height=meta.get("height"),
                        thumbnail=thumb_fh,
                        has_spoiler=has_spoiler,
                    )
                finally:
                    _safe_close(anim_fh, "animation", chat_id)
                    _safe_close(thumb_fh, "animation thumb", chat_id)
                    await _delete_file(anim_path, "animation")
                    if thumb_path:
                        await _delete_file(thumb_path, "animation thumb")
        return

    meta = path if isinstance(path, dict) else {"path": path, "title": None}
    file_path = meta.get("path")
    original_title = (meta.get("title") or "").strip()
    if not file_path or not os.path.exists(file_path):
        raise RuntimeError("Download failed")
    if os.path.getsize(file_path) > MAX_TG_SIZE:
        raise RuntimeError("File exceeds 2GB. Please choose a lower resolution.")
    bot_name = await _get_bot_name(bot)
    caption_text = original_title or _clean_caption_from_path(file_path)
    media_type = detect_media_type(file_path)
    fixed_audio = None
    try:
        if fmt_key == "mp3":
            await _set_uploading_status(bot, chat_id, status_msg_id, "audio")
            cover_path = meta.get("thumb") if isinstance(meta, dict) else None
            artist_name = (meta.get("artist") if isinstance(meta, dict) else "") or bot_name
            log.info("Sending audio | title=%r performer=%r cover=%s", caption_text[:60], artist_name, bool(cover_path and os.path.exists(cover_path)))
            fixed_audio = await reencode_mp3(
                file_path,
                cover_path=cover_path if cover_path and os.path.exists(cover_path) else None,
                title=caption_text,
                artist=artist_name,
            )
            thumb_fh = None
            try:
                if cover_path and os.path.exists(cover_path):
                    thumb_fh = open(cover_path, "rb")
                await _send_audio_with_fallback(bot=bot, chat_id=chat_id, audio=fixed_audio, title=caption_text[:64], performer=artist_name, filename=f"{sanitize_filename(caption_text, 50)}.mp3", reply_to=reply_to, message_thread_id=message_thread_id, thumbnail=thumb_fh)
            finally:
                _safe_close(thumb_fh, "audio cover", chat_id)
                if cover_path:
                    await _delete_file(cover_path, "audio cover")
            return
        if media_type == "photo":
            await _set_uploading_status(bot, chat_id, status_msg_id, "photo")
            file_path = await _ensure_photo_size(file_path)
            await _send_photo_with_fallback(bot=bot, chat_id=chat_id, photo=file_path, caption=_build_safe_photo_caption(caption_text, bot_name), reply_to=reply_to, message_thread_id=message_thread_id, has_spoiler=has_spoiler)
            return
        if media_type == "video":
            await _set_uploading_status(bot, chat_id, status_msg_id, "video")
            thumb_path = None
            video_fh = None
            thumb_fh = None
            try:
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
                caption = _build_safe_caption(caption_text, bot_name)
                if isinstance(meta, dict) and meta.get("is_animation"):
                    video_fh = open(file_path, "rb")
                    thumb_fh = open(thumb_path, "rb") if thumb_path and os.path.exists(thumb_path) else None
                    await _send_animation_with_fallback(
                        bot=bot,
                        chat_id=chat_id,
                        animation=video_fh,
                        caption=caption,
                        reply_to=reply_to,
                        message_thread_id=message_thread_id,
                        duration=meta_video.get("duration"),
                        width=meta_video.get("width"),
                        height=meta_video.get("height"),
                        thumbnail=thumb_fh,
                        has_spoiler=has_spoiler,
                    )
                    return
                sent = await _try_send_video_via_upload_engine(
                    bot=bot,
                    chat_id=chat_id,
                    status_msg_id=status_msg_id,
                    file_path=file_path,
                    caption=caption,
                    reply_to=reply_to,
                    message_thread_id=message_thread_id,
                    duration=meta_video.get("duration"),
                    width=meta_video.get("width"),
                    height=meta_video.get("height"),
                    thumb_path=thumb_path,
                    has_spoiler=has_spoiler,
                )
                if sent:
                    return
                video_fh = open(file_path, "rb")
                thumb_fh = open(thumb_path, "rb") if thumb_path and os.path.exists(thumb_path) else None
                await _send_video_with_fallback(
                    bot=bot,
                    chat_id=chat_id,
                    video=video_fh,
                    caption=caption,
                    reply_to=reply_to,
                    message_thread_id=message_thread_id,
                    supports_streaming=True,
                    duration=meta_video.get("duration"),
                    width=meta_video.get("width"),
                    height=meta_video.get("height"),
                    thumbnail=thumb_fh,
                    has_spoiler=has_spoiler,
                )
            finally:
                _safe_close(video_fh, "video", chat_id)
                _safe_close(thumb_fh, "thumbnail", chat_id)
                await _delete_file(thumb_path, "thumbnail")
            return
        raise RuntimeError("Media not supported")
    finally:
        if fixed_audio:
            await _delete_file(fixed_audio, "temp audio")
        await _cleanup_single_file(file_path)


async def download_non_tiktok(raw_url, fmt_key, bot, chat_id, status_msg_id, format_id: str | None, has_audio: bool, engine: str | None = None, metadata_ready: bool = False, known_size: int = 0, user_id: int | None = None, chat_type: str = "", strict_adult: bool = False):
    kwargs = {
        "raw_url": raw_url,
        "fmt_key": fmt_key,
        "bot": bot,
        "chat_id": chat_id,
        "status_msg_id": status_msg_id,
        "format_id": format_id,
        "has_audio": has_audio,
        "engine": engine,
        "metadata_ready": metadata_ready,
        "known_size": known_size,
        "user_id": user_id,
        "chat_type": chat_type,
        "strict_adult": strict_adult,
    }

    soft_errors = []

    def _instagram_soft_failure(route, url, exc):
        soft_errors.append((route.label, exc))
        log.warning("Scraper failed, trying fallback | platform=%s stage=scrape url=%s err=%r", route.label, url, exc)

    result = await dispatch(raw_url, PLATFORM_ROUTES, kwargs, on_soft_failure=_instagram_soft_failure)
    if result is not None:
        return result

    if re.search(r'(?:pixiv\.net|pixiv\.me)', raw_url, re.I):
        log.info("Pixiv URL detected, routing directly to gallery-dl | url=%s", raw_url)
        try:
            job_id = uuid.uuid4().hex[:10]
            return await gallerydl_fallback(
                url=raw_url,
                job_id=job_id,
                bot=bot,
                chat_id=chat_id,
                status_msg_id=status_msg_id,
                status_text="<b>Downloading from Pixiv...</b>"
            )
        except Exception as e:
            raise RuntimeError(f"Gallery-dl Pixiv download failed: {e}")

    if is_youtube_url(raw_url):
        if (engine or "").strip().lower() not in ("", "ytdlp"):
            log.warning("Unsupported YouTube engine ignored | url=%s engine=%s", raw_url, engine)
        t0 = time.monotonic()
        result = await ytdlp_download(raw_url, fmt_key, bot, chat_id, status_msg_id, format_id=format_id, has_audio=has_audio, known_size=known_size)
        stage("scrape+download:youtube", t0, job=raw_url)
        file_path = result.get("path") if isinstance(result, dict) else result
        if not file_path:
            raise RuntimeError("yt-dlp returned no file")
        return result

    t0 = time.monotonic()
    try:
        result = await ytdlp_download(raw_url, fmt_key, bot, chat_id, status_msg_id, format_id=format_id, has_audio=has_audio, known_size=known_size)
    except Exception as ytdlp_err:
        if soft_errors:
            plat, orig_err = soft_errors[-1]
            log.warning("Fallback failed | platform=%s stage=fallback url=%s orig_err=%r fallback_err=%r", plat, raw_url, orig_err, ytdlp_err)
            raise RuntimeError(f"{plat.capitalize()} download failed: {orig_err}") from ytdlp_err
        raise
    stage("scrape+download:ytdlp", t0, job=raw_url)
    return result

async def send_batch_downloaded_media(bot, chat_id, reply_to, status_msg_id, results: list, message_thread_id=None, has_spoiler=False):
    album_items: list[dict] = []
    anim_items: list[dict] = []
    audio_entries: list[dict] = []

    for res in results:
        if not res:
            continue
        if isinstance(res, dict) and res.get("items"):
            for it in res.get("items") or []:
                p = it.get("path")
                if p and os.path.exists(p):
                    if it.get("type") == "animation":
                        entry = {"path": p, "type": "animation"}
                        if it.get("thumb"):
                            entry["thumb"] = it.get("thumb")
                        if it.get("meta"):
                            entry["meta"] = it.get("meta")
                        if it.get("has_spoiler"):
                            entry["has_spoiler"] = True
                        anim_items.append(entry)
                        continue
                    entry = {"path": p, "type": detect_media_type(p)}
                    if it.get("thumb"):
                        entry["thumb"] = it.get("thumb")
                    if it.get("meta"):
                        entry["meta"] = it.get("meta")
                    if it.get("has_spoiler"):
                        entry["has_spoiler"] = True
                    album_items.append(entry)
            continue
        meta = res if isinstance(res, dict) else {"path": res, "title": None}
        p = meta.get("path")
        if not p or not os.path.exists(p):
            continue
        if str(meta.get("kind") or "").lower() == "audio" or (detect_media_type(p) == "unknown" and p.lower().endswith((".mp3", ".flac"))):
            audio_entries.append(meta)
        elif meta.get("type") == "animation" or meta.get("is_animation"):
            entry = {"path": p, "type": "animation", "thumb": meta.get("thumb"), "meta": meta.get("meta")}
            if meta.get("has_spoiler"):
                entry["has_spoiler"] = True
            anim_items.append(entry)
        else:
            entry = {"path": p, "type": detect_media_type(p)}
            if meta.get("thumb"):
                entry["thumb"] = meta.get("thumb")
            if meta.get("meta"):
                entry["meta"] = meta.get("meta")
            if meta.get("has_spoiler"):
                entry["has_spoiler"] = True
            album_items.append(entry)

    log.info("Batch send | chat_id=%s album=%s anim=%s audio=%s", chat_id, len(album_items), len(anim_items), len(audio_entries))

    if album_items:
        payload = {"items": album_items, "title": "Batch Download"}
        try:
            sent = await _try_send_rich_media_group(
                bot=bot, chat_id=chat_id, reply_to=reply_to, result=payload,
                fmt_key="mp4", message_thread_id=message_thread_id, has_spoiler=has_spoiler,
            )
            if not sent:
                await _send_media_group_result(bot=bot, chat_id=chat_id, reply_to=reply_to, result=payload, message_thread_id=message_thread_id, has_spoiler=has_spoiler)
        except Exception as e:
            log.warning("Batch album send failed, sending individually | chat_id=%s err=%r", chat_id, e)
            for it in album_items:
                try:
                    await send_downloaded_media(
                        bot=bot, chat_id=chat_id, reply_to=reply_to, status_msg_id=None,
                        path={"path": it["path"], "title": None, "thumb": it.get("thumb"), "meta": it.get("meta")},
                        fmt_key="mp4", message_thread_id=message_thread_id,
                        has_spoiler=has_spoiler or bool(it.get("has_spoiler")),
                    )
                except Exception as e2:
                    log.warning("Batch item send failed | path=%s err=%r", it["path"], e2)
        finally:
            await _cleanup_album_files(album_items)

    for anim in anim_items:
        try:
            await send_downloaded_media(
                bot=bot, chat_id=chat_id, reply_to=reply_to, status_msg_id=status_msg_id,
                path={"items": [anim], "title": "Batch Download"},
                fmt_key="mp4", message_thread_id=message_thread_id,
                has_spoiler=has_spoiler or bool(anim.get("has_spoiler")),
            )
        except Exception as e:
            log.warning("Batch animation send failed | path=%s err=%r", anim.get("path"), e)
            await _cleanup_album_files([anim])

    for meta in audio_entries:
        p = meta.get("path")
        try:
            await _set_uploading_status(bot, chat_id, status_msg_id, "audio")
            cover = meta.get("thumb")
            artist = (meta.get("artist") or "") or await _get_bot_name(bot)
            title = meta.get("title") or _clean_caption_from_path(p) or "Audio"
            fixed = await reencode_mp3(p, cover_path=cover if cover and os.path.exists(cover) else None, title=title, artist=artist)
            thumb_fh = None
            try:
                if cover and os.path.exists(cover):
                    thumb_fh = open(cover, "rb")
                await _send_audio_with_fallback(
                    bot=bot, chat_id=chat_id, audio=fixed, title=title[:64], performer=artist,
                    filename=f"{sanitize_filename(title, 50)}.mp3", reply_to=reply_to,
                    message_thread_id=message_thread_id, thumbnail=thumb_fh,
                )
            finally:
                _safe_close(thumb_fh, "audio cover", chat_id)
            await _delete_file(fixed, "temp audio")
            if cover:
                await _delete_file(cover, "audio cover")
        except Exception as e:
            log.warning("Batch audio send failed | path=%s err=%r", p, e)
        finally:
            await _cleanup_single_file(p)
