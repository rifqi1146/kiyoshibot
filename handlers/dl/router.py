import asyncio
import html
import logging
import os
import re
import time
import uuid

from database.download_db import is_premium_required, is_premium_user, load_auto_dl, save_auto_dl
from database.nsfw_db import is_nsfw_allowed, nsfw_db_init
from database.premium import init_premium_db
from database.spoiler_db import is_spoiler_enabled
from database.user_settings_db import get_user_settings
from handlers.join import require_join_or_block
from telegram import Update
from telegram.ext import ContextTypes
from utils.config import OWNER_ID
from utils.menu_lock import guard_callback_owner, register_message_owner
from utils.rich_msg import send_rich, send_rich_with_media

from .adult_gate import ADULT_BLOCK_NOT_PREMIUM
from .constants import AUTO_DOWNLOAD_DOMAINS, PREMIUM_NO_NSFW_DOMAINS, PREMIUM_ONLY_DOMAINS, TMP_DIR
from .instagram import fetch_instagram_details, instagram_api_download, is_instagram_url
from .keyboards import autodl_detect_keyboard, dl_keyboard, res_keyboard, tiktok_slideshow_keyboard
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
from .remux import prepare_download_result_for_send, video_meta
from .service import _ensure_photo_size, download_non_tiktok, send_batch_downloaded_media, send_downloaded_media
from .stages import stage
from .state import DL_CACHE
from .thisvid.main import is_thisvid_url
from .threads import fetch_threads_details, is_threads_url, threads_scrape_download
from .tiktok.main import fetch_tiktok_details, is_tiktok, tiktok_download
from .twitter import fetch_twitter_details, is_x_url, twitter_scrape_download
from .utils import (
    AdultContentNotAllowed,
    detect_media_type,
    extract_all_urls,
    host_from_url as _host,
    host_matches_domain as _host_match,
    is_invalid_video,
    normalize_url,
    validate_public_http_url,
)
from .youtube.main import is_youtube_shorts_url, is_youtube_url

log = logging.getLogger(__name__)
os.makedirs(TMP_DIR, exist_ok=True)
try:
    nsfw_db_init()
except Exception as e:
    log.warning("NSFW DB init from downloader router failed | err=%r", e)
TIKTOK_LOCK = asyncio.Semaphore(6)
YTDLP_SEM = asyncio.Semaphore(8)
_MAX_FLOOD_RETRY = 2
_DL_GLOBAL_SEM = asyncio.Semaphore(int(os.getenv("DL_GLOBAL_CONCURRENCY", "6")))

_DL_PER_USER = int(os.getenv("DL_PER_USER_CONCURRENCY", "2"))
_USER_DL_SEM: "dict[int, asyncio.Semaphore]" = {}

def _get_user_sem(user_id: int) -> asyncio.Semaphore:
    sem = _USER_DL_SEM.get(user_id)
    if sem is None:
        if len(_USER_DL_SEM) >= 2000:
            try:
                oldest = next(iter(_USER_DL_SEM))
                _USER_DL_SEM.pop(oldest, None)
            except StopIteration:
                pass
        sem = asyncio.Semaphore(_DL_PER_USER)
        _USER_DL_SEM[user_id] = sem
    return sem

DL_LIMIT_CACHE = {}

def _cleanup_dl_cache():
    now = time.time()
    expired = [k for k, v in list(DL_CACHE.items()) if now - v.get("ts", 0) > 300]
    for k in expired:
        DL_CACHE.pop(k, None)

def _cleanup_limit_cache():
    now = time.time()
    expired_users = [u for u, hist in list(DL_LIMIT_CACHE.items()) if not [t for t in hist if now - t < 60]]
    for u in expired_users:
        DL_LIMIT_CACHE.pop(u, None)

def prune_runtime_caches():
    _cleanup_dl_cache()
    _cleanup_limit_cache()

def _check_and_consume_limit(user_id: int, count: int = 1) -> int:
    now = time.time()

    prune_runtime_caches()

    if is_premium_user(user_id):
        return 0

    history = DL_LIMIT_CACHE.get(user_id, [])
    history = [ts for ts in history if now - ts < 60]
    if len(history) + count > 3:
        DL_LIMIT_CACHE[user_id] = history
        return max(1, 60 - int(now - history[0]))
    history.extend([now] * count)
    DL_LIMIT_CACHE[user_id] = history
    return 0


def _premium_link_allowed(url: str, user_id: int, chat_id: int, chat_type: str) -> tuple[bool, str]:
    if is_premium_required(url, PREMIUM_NO_NSFW_DOMAINS):
        if not is_premium_user(user_id):
            return False, "not_premium"
        return True, ""

    if not is_premium_required(url, PREMIUM_ONLY_DOMAINS):
        return True, ""

    if not is_premium_user(user_id):
        return False, "not_premium"

    if chat_type == "private":
        return True, ""

    try:
        if is_nsfw_allowed(chat_id, chat_type):
            return True, ""
    except Exception as e:
        log.warning("NSFW check failed | chat_id=%r chat_type=%r err=%r", chat_id, chat_type, e)

    return False, "not_nsfw"


def _premium_link_block_text(kind: str, reason: str, url: str = "") -> str:
    if url and is_premium_required(url, PREMIUM_NO_NSFW_DOMAINS):
        return "<b>Premium Required</b>\n\nThis feature or link is restricted to <b>Premium Users</b> only."

    head = "🔞 <b>Premium-only website</b>\n\n"
    if kind == "batch":
        head = "🔞 <b>One of these links is from a premium-only website</b>\n\n"

    if reason == "not_premium":
        return head + "This website is restricted to <b>Premium Users</b> only."

    return (
        head
        + "<b>NSFW is disabled in this group!</b>\n\n"
        + "Even as a premium user, you can only download from this site if:\n"
        + "• You use the bot in a <b>private chat</b>, or\n"
        + "• <b>NSFW</b> is enabled in this group (<code>/nsfw enable</code>)."
    )


def _adult_block_text(reason: str) -> str:
    head = "🔞 <b>Adult content detected</b>\n\n"
    if reason == ADULT_BLOCK_NOT_PREMIUM:
        return head + "This post is marked as <b>sensitive / adult</b> by the platform.\n\nDownloading it is restricted to <b>Premium Users</b> only."
    return (
        head
        + "<b>NSFW is disabled in this group!</b>\n\n"
        + "Even as a premium user, you can only download sensitive content if:\n"
        + "• You use the bot in a <b>private chat</b>, or\n"
        + "• <b>NSFW</b> is enabled in this group (<code>/nsfw enable</code>)."
    )


def is_supported_platform(url: str) -> bool:
    host = _host(url)
    if not host:
        return False
    return any(_host_match(host, d) for d in AUTO_DOWNLOAD_DOMAINS)


_DETAILS_FLAG_RE = re.compile(r"^(?:[-\u2012\u2013\u2014\u2015\u2212]{2,}|[\u2013\u2014\u2015])details$", re.I)
_DETAILS_SUFFIX_RE = re.compile(r"(?:[-\u2012\u2013\u2014\u2015\u2212]{2,}|[\u2013\u2014\u2015])details$", re.I)


def _split_details_tokens(tokens: list[str]) -> tuple[bool, list[str]]:
    is_details = False
    cleaned = []
    for tok in tokens:
        t = (tok or "").strip()
        if not t:
            continue
        if _DETAILS_FLAG_RE.match(t):
            is_details = True
            continue
        stripped = _DETAILS_SUFFIX_RE.sub("", t)
        if stripped != t:
            is_details = True
            if stripped:
                cleaned.append(stripped)
            continue
        cleaned.append(t)
    return is_details, cleaned


def _format_id_for_engine(engine: str | None, height: int, picked: dict) -> str:
    return str(picked.get("format_id") or "")


def _engine_for_picked(engine: str | None, picked: dict) -> str | None:
    if picked and picked.get("server"):
        return f"{engine or 'anichin'}_server"
    return engine


def _pick_auto_resolution(res_map: dict[int, dict], preferred_height: int):
    try:
        preferred_height = int(preferred_height or 0)
    except (TypeError, ValueError):
        preferred_height = 0
    if preferred_height <= 0 or not res_map:
        return None, None
    candidates = []
    for h, item in res_map.items():
        try:
            height = int(h)
        except (TypeError, ValueError):
            continue
        candidates.append((height, item))
    if not candidates:
        return None, None
    candidates.sort(key=lambda x: x[0], reverse=True)
    for height, item in candidates:
        if height == preferred_height:
            return height, item
    lower = [(height, item) for height, item in candidates if height <= preferred_height]
    if lower:
        lower.sort(key=lambda x: x[0], reverse=True)
        return lower[0]
    return candidates[0]


def _platform_label(url: str) -> str:
    host = _host(url)
    checks = (
        (("tiktok.com", "vt.tiktok.com", "vm.tiktok.com", "douyin.com"), "TikTok"),
        (("instagram.com", "instagr.am"), "Instagram"),
        (("youtube.com", "youtu.be", "music.youtube.com"), "YouTube"),
        (("facebook.com", "fb.watch", "m.facebook.com"), "Facebook"),
        (("x.com", "twitter.com", "vxtwitter.com", "fxtwitter.com"), "X"),
        (("reddit.com", "redd.it"), "Reddit"),
        (("threads.net", "threads.com"), "Threads"),
        (("pinterest.com", "pin.it"), "Pinterest"),
        (("pawchive.pw",), "Pawchive"),
        (("cosxplay.com",), "CosXplay"),
        (("nekopoi.care", "nekopoi.best"), "Nekopoi"),
        (("punishworld.com",), "PunishWorld"),
        (("simontok.study",), "Simontok"),
        (("bunkr.*", "bunkrr.*"), "Bunkr"),
        (("darknessporn.com",), "DarknessPorn"),
        (("femdomvc.com",), "FemdomVC"),
        (("asiangirl.porn",), "AsianGirlPorn"),
        (("bdsmlust.com",), "BDSMLust"),
        (("heavy-r.com",), "HeavyR"),
        (("cosplaytele.com",), "Cosplaytele"),
        (("drakorid.co",), "Drakor.id"),
        (("anichin.moe",), "Anichin"),
        (("officialmoviebox.com", "moviebox.ph", "moviebox.co"), "MovieBox"),
        (("spankbang.com", "spankbang.party"), "SpankBang"),
        (("thisvid.com",), "ThisVid"),
        ((
            "bokepcrot.*",
            "lendirqu.*",
            "bokepindoh.design", "bokepindoh.xxx",
            "bokepinfo.today", "bokepinfo.info",
            "indobocil.com",
            "lendirqu.surf", "bocilterbaru.surf", "rajabocil.surf",
            "abgindoterbaru.com", "kangencoli.com", "ksatriabokep.com", "pemburubokep.com",
            "becekku.*",
            "lordbokep.com", "bokepnoz.co", "bokepbrut.co", "bokepcluk.com",
            "bokepjret.net", "bokeplik.com", "bokeplot.com", "bokepmun.com",
            "bokeprit.in", "bokepsut.in", "bokeptod.pro", "bokepud.in", "growbokep.co",
            "videobokep.vip", "bokepindonesia.me", "viralbocil.lol",
        ), "RetroTube"),
    )
    for domains, label in checks:
        if any(_host_match(host, d) for d in domains):
            return label
    return "Media"


def _metadata_status(url: str) -> str:
    lbl = _platform_label(url)
    if lbl == "RetroTube":
        return "<b>Scraping website...</b>"
    return f"<b>Scraping {lbl} metadata...</b>"


async def _safe_delete_message(bot, chat_id, message_id, label: str = "message"):
    if not message_id:
        return
    try:
        await bot.delete_message(chat_id, message_id)
        log.debug("Deleted %s | chat_id=%s message_id=%s", label, chat_id, message_id)
    except Exception as e:
        log.debug("Failed to delete %s | chat_id=%s message_id=%s err=%r", label, chat_id, message_id, e)


async def _safe_edit_error(bot, chat_id, message_id, text: str):
    if not message_id:
        try:
            await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")
        except Exception:
            pass
        return
    try:
        await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, parse_mode="HTML")
    except Exception as e:
        log.warning("Failed to edit downloader error status | chat_id=%s message_id=%s err=%r", chat_id, message_id, e)


async def _remove_file(path: str | None, label: str):
    if not path:
        return
    try:
        if os.path.exists(path):
            os.remove(path)
            log.info("Deleted %s temp file | file=%s", label, os.path.basename(path))
    except Exception as e:
        log.warning("Failed to delete %s temp file | path=%s err=%r", label, path, e)


async def _cleanup_download_result(result):
    try:
        if isinstance(result, dict):
            items = result.get("items")
            if isinstance(items, list):
                for item in items or []:
                    if isinstance(item, dict):
                        await _remove_file(item.get("path"), "failed download item")
                        await _remove_file(item.get("thumb"), "failed download thumb")
            await _remove_file(result.get("path"), "failed download")
            await _remove_file(result.get("thumb"), "failed download thumb")
        elif isinstance(result, str):
            await _remove_file(result, "failed download")
    except Exception as e:
        log.warning("Failed to cleanup download result | err=%r", e)


async def _start_dl_task(context, message, data, fmt_key, format_id=None, has_audio=False, label=None, engine: str | None = None, status_ready: bool = False, known_size: int = 0):
    since_msg = time.time() - float(data.get("msg_date") or data.get("ts") or time.time())
    log.info(
        "Start download task | url=%s fmt_key=%s format_id=%s has_audio=%s engine=%s label=%s status_ready=%s since_msg=%.2fs",
        data.get("url"), fmt_key, format_id, has_audio, engine, label, status_ready, since_msg,
    )
    if not status_ready and message:
        await message.edit_text(_metadata_status(data["url"]), parse_mode="HTML")
        status_ready = True

    chat_id = data.get("chat_id")
    status_msg_id = message.message_id if message else None

    async def _spawn():
        uid = data.get("user")
        worker_kwargs = {
            "app": context.application,
            "chat_id": chat_id,
            "reply_to": data.get("reply_to"),
            "raw_url": data["url"],
            "fmt_key": fmt_key,
            "status_msg_id": status_msg_id,
            "format_id": format_id,
            "has_audio": has_audio,
            "engine": engine,
            "message_thread_id": data.get("message_thread_id", getattr(message, "message_thread_id", None) if message else None),
            "metadata_ready": status_ready,
            "user_id": uid,
            "known_size": known_size,
            "chat_type": data.get("chat_type", "private"),
            "msg_date": float(data.get("msg_date") or 0.0),
        }
        async with _DL_GLOBAL_SEM:
            sem = _get_user_sem(int(uid)) if uid else None
            if sem is not None:
                async with sem:
                    await _dl_worker(**worker_kwargs)
            else:
                await _dl_worker(**worker_kwargs)

    context.application.create_task(_spawn())


async def _show_resolution_picker(context, message, dl_id: str, data: dict, engine: str | None = None, status_ready: bool = False):
    if dl_id not in DL_CACHE:
        DL_CACHE[dl_id] = dict(data)
    url = data.get("url")
    t0 = time.monotonic()
    log.info(
        "Resolution picker start | url=%s engine=%s dl_id=%s",
        url, engine or "(auto)", dl_id,
    )
    res_list, reason = await get_resolutions_detailed(url, engine=engine)
    elapsed = time.monotonic() - t0
    if not res_list:
        DL_CACHE.pop(dl_id, None)
        log.warning(
            "Resolution picker empty | url=%s engine=%s elapsed=%.2fs reason=%s",
            url, engine or "(auto)", elapsed, reason or "(no reason returned)",
        )
        if reason:
            text = f"Unable to get resolutions.\n\n<code>{html.escape(str(reason))}</code>"
        else:
            text = "No valid resolutions available."
        if message:
            return await message.edit_text(text, parse_mode="HTML")
        return await context.bot.send_message(chat_id=data["chat_id"], text=text, parse_mode="HTML", reply_to_message_id=data["reply_to"])

    log.info(
        "Resolution picker ready | url=%s engine=%s elapsed=%.2fs variants=%s",
        url, engine or "(auto)", elapsed,
        [r.get("format_id") or r.get("height") for r in res_list],
    )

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

    settings = get_user_settings(data["user"])
    preferred_height = int(settings.get("youtube_resolution") or 0)

    silent_mode = bool(settings.get("silent_download", 0))

    if preferred_height > 720 and not is_premium_user(data["user"]):
        preferred_height = 720

    if preferred_height > 0:
        picked_height, picked = _pick_auto_resolution(res_map, preferred_height)
        if picked_height and picked:
            DL_CACHE.pop(dl_id, None)
            return await _start_dl_task(
                context=context,
                message=message,
                data=data,
                fmt_key="video",
                format_id=_format_id_for_engine(engine, picked_height, picked),
                has_audio=bool(picked.get("has_audio")),
                label=f"{picked_height}p",
                engine=_engine_for_picked(engine, picked),
                status_ready=status_ready,
                known_size=int(picked.get("total_size") or 0),
            )

    DL_CACHE[dl_id]["res_map"] = res_map
    if engine:
        DL_CACHE[dl_id]["engine"] = engine
    DL_CACHE[dl_id]["silent_picker"] = silent_mode

    if message:
        register_message_owner(data["chat_id"], message.message_id, data["user"])
        return await message.edit_text("<b>Select resolution</b>", reply_markup=res_keyboard(dl_id, res_list), parse_mode="HTML")
    sent = await context.bot.send_message(chat_id=data["chat_id"], text="<b>Select resolution</b>", reply_markup=res_keyboard(dl_id, res_list), parse_mode="HTML", reply_to_message_id=data["reply_to"])
    register_message_owner(data["chat_id"], sent.message_id, data["user"])
    return sent

async def _process_choice(context, message, dl_id: str, data: dict, choice: str, user_id: int, status_ready: bool = False):
    url = data["url"]
    if dl_id not in DL_CACHE:
        log.warning("DL_CACHE miss in _process_choice, re-seeding | dl_id=%s", dl_id)
        DL_CACHE[dl_id] = dict(data)
    if is_youtube_shorts_url(url):
        log.info("YouTube Shorts detected: skipping resolution picker, downloading best quality | url=%s", url)
    if is_thisvid_url(url):
        choice = "video"
    since_msg = time.time() - float(data.get("msg_date") or data.get("ts") or time.time())
    if choice == "video" and supports_resolution_picker(url):
        DL_CACHE[dl_id]["fmt_key"] = "video"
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
                if eng == "nekopoi":
                    log.info(
                        "Resolution probe start | engine=nekopoi url=%s since_msg=%.2fs",
                        url, since_msg,
                    )
                if not status_ready and message:
                    await message.edit_text(_metadata_status(url), parse_mode="HTML")
                    status_ready = True
                return await _show_resolution_picker(context, message, dl_id, data, engine=eng, status_ready=status_ready)
    return await _start_dl_task(context=context, message=message, data=data, fmt_key=choice, format_id=None, has_audio=False, status_ready=status_ready)


async def _is_admin_or_owner(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    chat = update.effective_chat
    if user and int(user.id) in OWNER_ID:
        return True
    if not user or not chat or chat.type not in ("group", "supergroup"):
        return False
    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
        return member.status in ("administrator", "creator")
    except Exception as e:
        log.debug("Failed to check admin status | chat_id=%s user_id=%s err=%r", getattr(chat, "id", None), getattr(user, "id", None), e)
        return False


async def autodl_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    msg = update.message
    if not chat or not msg or not msg.from_user:
        return
    user_id = msg.from_user.id
    if chat.type == "private":
        return
    if not await _is_admin_or_owner(update, context):
        return await msg.reply_text("<b>You are not an admin.</b>", parse_mode="HTML")
    groups = load_auto_dl()
    arg = context.args[0].lower() if context.args else ""
    if arg == "enable":
        groups.add(chat.id)
        save_auto_dl(groups)
        return await msg.reply_text("Auto-detect link <b>ENABLED</b> in this group.", parse_mode="HTML")
    if arg == "disable":
        groups.discard(chat.id)
        save_auto_dl(groups)
        return await msg.reply_text("Auto-detect link <b>DISABLED</b> in this group.", parse_mode="HTML")
    if arg == "status":
        if chat.id in groups:
            return await msg.reply_text("Auto-detect Status: <b>ENABLED</b>", parse_mode="HTML")
        return await msg.reply_text("Auto-detect Status: <b>DISABLED</b>", parse_mode="HTML")
    if arg == "list":
        if int(user_id) not in OWNER_ID:
            return
        if not groups:
            return await msg.reply_text("No groups with auto-detect enabled.", parse_mode="HTML")
        lines = ["<b>Groups with Auto-detect Enabled:</b>\n"]
        for gid in groups:
            try:
                c = await context.bot.get_chat(gid)
                title = html.escape(c.title or str(gid))
                lines.append(f"• {title}")
            except Exception as e:
                log.debug("Failed to get autodl group title | chat_id=%s err=%r", gid, e)
                lines.append(f"• <code>{gid}</code>")
        return await msg.reply_text("\n".join(lines), parse_mode="HTML")
    return await msg.reply_text(
        "<b>Usage:</b>\n"
        "<code>/autodl enable</code>\n"
        "<code>/autodl disable</code>\n"
        "<code>/autodl status</code>\n"
        "<code>/autodl list</code>",
        parse_mode="HTML",
    )


async def auto_dl_detect(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg or not msg.text or not update.effective_user:
        return
    chat = update.effective_chat
    if not chat:
        return
    if msg.text.strip().startswith("/"):
        return

    is_details, cleaned_tokens = _split_details_tokens((msg.text or "").strip().split())
    cleaned_text = " ".join(cleaned_tokens)

    batch_urls = [u for u in extract_all_urls(cleaned_text, limit=5) if is_supported_platform(u)]
    if is_details:
        any_urls = extract_all_urls(cleaned_text, limit=5)
        if not any_urls:
            return
        settings = get_user_settings(update.effective_user.id)
        if chat.type in ("group", "supergroup"):
            groups = load_auto_dl()
            if chat.id not in groups and not bool(settings.get("force_autodl")):
                return
        _silent = chat.type in ("group", "supergroup")
        if not await require_join_or_block(update, context, silent=_silent):
            return
        if len(batch_urls) > 1:
            return await msg.reply_text("Please provide a single link when using --details.")
        target_url = batch_urls[0] if batch_urls else any_urls[0]
        try:
            target_url = validate_public_http_url(target_url)
        except ValueError as e:
            return await msg.reply_text(f"<b>Invalid URL:</b> <code>{html.escape(str(e))}</code>", parse_mode="HTML")
        if not _supports_details(target_url):
            return await msg.reply_text("The --details flag is supported for TikTok, Instagram, X, Reddit, Pinterest, and Threads links.")
        user_id = update.effective_user.id
        ok, reason = _premium_link_allowed(target_url, user_id, chat.id, chat.type)
        if not ok:
            return await msg.reply_text(_premium_link_block_text("single", reason, url=target_url), parse_mode="HTML")
        wait_time = _check_and_consume_limit(user_id)
        if wait_time > 0:
            return await msg.reply_text(f"You are not a premium user. Please wait for a {wait_time}s cooldown.")
        return await _handle_details(context=context, msg=msg, url=target_url, user_id=user_id)
    if len(batch_urls) > 1:
        settings = get_user_settings(update.effective_user.id)
        if chat.type in ("group", "supergroup"):
            groups = load_auto_dl()
            if chat.id not in groups and not bool(settings.get("force_autodl")):
                return
        _silent = chat.type in ("group", "supergroup")
        if not await require_join_or_block(update, context, silent=_silent):
            return
        user_id = update.effective_user.id
        validated_batch = []
        for u in batch_urls:
            try:
                validated_batch.append(validate_public_http_url(u))
            except ValueError:
                return
        batch_urls = validated_batch
        for u in batch_urls:
            ok, reason = _premium_link_allowed(u, user_id, chat.id, chat.type)
            if not ok:
                return await msg.reply_text(_premium_link_block_text("batch", reason, url=u), parse_mode="HTML")
        wait_time = _check_and_consume_limit(user_id, count=len(batch_urls))
        if wait_time > 0:
            return await msg.reply_text(f"You are not a premium user. Please wait for a {wait_time}s cooldown.")
        auto_choice = str(settings.get("autodl_format") or "ask").lower()
        fmt_key = "mp3" if auto_choice == "mp3" else "video"
        silent_mode = bool(settings.get("silent_download")) and fmt_key == "video"
        status_msg = None
        if not silent_mode:
            status_msg = await msg.reply_text(f"📦 <b>Batch download</b>\n<code>0/{len(batch_urls)}</code> done", parse_mode="HTML")
        else:
            try:
                await msg.set_reaction("😍")
            except Exception:
                pass

        async def _spawn_batch():
            async with _DL_GLOBAL_SEM:
                await _batch_dl_worker(
                    app=context.application,
                    chat_id=chat.id,
                    reply_to=msg.message_id,
                    urls=batch_urls,
                    status_msg_id=status_msg.message_id if status_msg else None,
                    fmt_key=fmt_key,
                    message_thread_id=getattr(msg, "message_thread_id", None),
                    user_id=user_id,
                    chat_type=chat.type,
                )
        context.application.create_task(_spawn_batch())
        return
    text = batch_urls[0] if len(batch_urls) == 1 else normalize_url(cleaned_text)
    if not is_supported_platform(text):
        return
    try:
        text = validate_public_http_url(text)
    except ValueError:
        return

    msg_date = msg.date.timestamp() if (msg and getattr(msg, "date", None)) else time.time()
    delay = max(0.0, time.time() - msg_date)
    user_id = update.effective_user.id
    log.info(
        "Link detected | platform=%s url=%s user_id=%s chat_id=%s delay=%.2fs",
        _platform_label(text), text, user_id, chat.id, delay,
    )

    settings = get_user_settings(update.effective_user.id)
    if chat.type in ("group", "supergroup"):
        groups = load_auto_dl()
        if chat.id not in groups and not bool(settings.get("force_autodl")):
            return
    _silent = chat.type in ("group", "supergroup")
    if not await require_join_or_block(update, context, silent=_silent):
        return

    ok, reason = _premium_link_allowed(text, user_id, chat.id, chat.type)
    if not ok:
        return await msg.reply_text(_premium_link_block_text("single", reason, url=text), parse_mode="HTML")
    wait_time = _check_and_consume_limit(user_id)
    if wait_time > 0:
        return await msg.reply_text(f"You are not a premium user. Please wait for a {wait_time}s cooldown.")

    dl_id = uuid.uuid4().hex[:8]
    DL_CACHE[dl_id] = {
        "url": text,
        "user": user_id,
        "chat_id": chat.id,
        "chat_type": chat.type,
        "reply_to": msg.message_id,
        "message_thread_id": getattr(msg, "message_thread_id", None),
        "ts": time.time(),
        "msg_date": msg_date,
    }

    auto_choice = str(settings.get("autodl_format") or "ask").lower()
    if is_nekopoi_url(text) or is_thisvid_url(text):
        auto_choice = "video"

    is_yt = is_youtube_url(text) and not is_youtube_shorts_url(text)
    silent_mode = bool(settings.get("silent_download")) and auto_choice == "video" and not is_yt

    if auto_choice in ("video", "mp3"):
        if silent_mode:
            try:
                await msg.set_reaction("😍")
            except Exception:
                pass
            status_msg = None
            status_ready = True
        else:
            status_msg = await msg.reply_text(_metadata_status(text), parse_mode="HTML")
            status_ready = True

        return await _process_choice(
            context=context,
            message=status_msg,
            dl_id=dl_id,
            data=DL_CACHE[dl_id],
            choice=auto_choice,
            user_id=user_id,
            status_ready=status_ready,
        )

    sent = await msg.reply_text(
        "👀 <b>Link detected</b>\n\nDo you want me to download it?",
        reply_markup=autodl_detect_keyboard(dl_id),
        parse_mode="HTML",
    )
    register_message_owner(msg.chat.id, sent.message_id, user_id)


async def dlask_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or not q.data:
        return
    _, dl_id, action = q.data.split(":", 2)
    data = DL_CACHE.get(dl_id)
    if not await guard_callback_owner(q, session_data=data, alert_text="This request does not belong to you."):
        return
    if not await require_join_or_block(update, context):
        return
    await q.answer()
    if not q.message:
        return
    if not data:
        return await q.edit_message_text("Request expired.")

    ok, reason = _premium_link_allowed(data["url"], q.from_user.id, q.message.chat.id, q.message.chat.type)
    if not ok:
        DL_CACHE.pop(dl_id, None)
        return await q.edit_message_text(_premium_link_block_text("single", reason, url=data["url"]), parse_mode="HTML")

    if action == "close":
        DL_CACHE.pop(dl_id, None)
        return await _safe_delete_message(context.bot, q.message.chat.id, q.message.message_id, "download request menu")
    register_message_owner(q.message.chat.id, q.message.message_id, data["user"])
    if is_nekopoi_url(data.get("url") or "") or is_thisvid_url(data.get("url") or ""):
        return await _process_choice(
            context=context,
            message=q.message,
            dl_id=dl_id,
            data=data,
            choice="video",
            user_id=q.from_user.id,
            status_ready=True,
        )
    await q.edit_message_text("📥 <b>Select format</b>", reply_markup=dl_keyboard(dl_id), parse_mode="HTML")


async def _show_tiktok_slideshow_picker(bot, chat_id, status_msg_id, data: dict, media: dict, message_thread_id=None):
    dl_id = uuid.uuid4().hex[:8]
    media["slideshow_choice_ready"] = True
    DL_CACHE[dl_id] = {
        "url": data.get("url"),
        "user": data.get("user"),
        "chat_id": chat_id,
        "reply_to": data.get("reply_to"),
        "message_thread_id": message_thread_id or data.get("message_thread_id"),
        "media": media,
        "ts": time.time(),
    }
    has_audio = bool(media.get("music_url") or media.get("music_urls"))
    text = "<b>TikTok Slideshow Detected</b>\n\nChoose output format:"

    if not status_msg_id:
        try:
            sent = await bot.send_message(chat_id=chat_id, text=text, reply_markup=tiktok_slideshow_keyboard(dl_id, has_audio=has_audio), parse_mode="HTML", reply_to_message_id=data.get("reply_to"))
            register_message_owner(chat_id, sent.message_id, data.get("user"))
            return sent
        except Exception:
            pass
        return

    register_message_owner(chat_id, status_msg_id, data.get("user"))
    await bot.edit_message_text(
        chat_id=chat_id,
        message_id=status_msg_id,
        text=text,
        reply_markup=tiktok_slideshow_keyboard(dl_id, has_audio=has_audio),
        parse_mode="HTML",
    )


def _supports_details(url: str) -> bool:
    host = _host(url)
    if _host_match(host, "douyin.com") or _host_match(host, "v.douyin.com"):
        return False
    return (
        is_tiktok(url)
        or is_instagram_url(url)
        or is_x_url(url)
        or is_reddit_url(url)
        or is_pinterest_url(url)
        or is_threads_url(url)
    )

async def _normalize_details_media_items(res: dict, has_spoiler: bool) -> list[dict]:
    raw_items = []
    if isinstance(res, dict) and res.get("items"):
        raw_items = [it for it in (res.get("items") or []) if isinstance(it, dict)]
    elif isinstance(res, dict) and res.get("path"):
        raw_items = [{
            "path": res.get("path"),
            "type": res.get("type") or detect_media_type(res.get("path") or ""),
            "thumb": res.get("thumb"),
            "meta": dict(res.get("meta") or {}),
            "has_spoiler": bool(res.get("has_spoiler")),
        }]
    prepared = []
    for it in raw_items:
        p = it.get("path")
        if not p or not os.path.exists(p):
            continue
        raw_kind = str(it.get("type") or "").strip().lower()
        kind = "video" if raw_kind in ("video", "animation") else detect_media_type(p)
        if kind not in ("photo", "video"):
            continue
        if kind == "photo":
            p = await _ensure_photo_size(p)
            it["path"] = p
            if isinstance(res, dict) and res.get("path") and not res.get("items"):
                res["path"] = p
        meta = dict(it.get("meta") or {})
        if kind == "video" and not (meta.get("width") and meta.get("height")):
            probed = await asyncio.to_thread(video_meta, p)
            if isinstance(probed, dict):
                for k in ("duration", "width", "height"):
                    if probed.get(k) and not meta.get(k):
                        meta[k] = probed[k]
        prepared.append({
            "path": p,
            "type": kind,
            "thumb": it.get("thumb"),
            "meta": meta,
            "has_spoiler": bool(has_spoiler or it.get("has_spoiler")),
        })
    return prepared

async def _handle_details(context: ContextTypes.DEFAULT_TYPE, msg, url: str, user_id: int):
    chat = msg.chat
    bot = context.bot
    thread_id = getattr(msg, "message_thread_id", None)
    platform = _platform_label(url)
    silent_mode = bool(get_user_settings(user_id).get("silent_download"))
    if silent_mode:
        try:
            await msg.set_reaction("😍")
        except Exception:
            pass
        status_msg = None
    else:
        status_msg = await msg.reply_text(f"🔍 <b>Inspecting {html.escape(platform)} metadata...</b>", parse_mode="HTML")
    status_msg_id = status_msg.message_id if status_msg else None
    has_media = True
    raw_data = None
    try:
        if is_tiktok(url):
            raw_data, rich_html, plain_html = await fetch_tiktok_details(url)
        elif is_x_url(url):
            raw_data, rich_html, plain_html, has_media = await fetch_twitter_details(
                url, user_id=user_id, chat_id=chat.id, chat_type=chat.type, strict_adult=True
            )
        elif is_reddit_url(url):
            raw_data, rich_html, plain_html, has_media = await fetch_reddit_details(
                url, user_id=user_id, chat_id=chat.id, chat_type=chat.type, strict_adult=True
            )
        elif is_pinterest_url(url):
            raw_data, rich_html, plain_html, has_media = await fetch_pinterest_details(url)
        elif is_instagram_url(url):
            raw_data, rich_html, plain_html, has_media = await fetch_instagram_details(url)
        elif is_threads_url(url):
            raw_data, rich_html, plain_html, has_media = await fetch_threads_details(url)
        else:
            raise RuntimeError("Unsupported platform for --details")
    except AdultContentNotAllowed as e:
        await _safe_edit_error(bot, chat.id, status_msg_id, _adult_block_text(e.reason))
        return
    except Exception as e:
        err_msg = html.escape(str(e))
        low = err_msg.lower()
        if "unavailable" in low or "not found" in low or "http 404" in low:
            err_text = f"❌ <b>{html.escape(platform)} post not found or has been deleted.</b>"
        elif "age restricted" in low or "age-restricted" in low or "audience" in low or "gated" in low:
            err_text = f"🔞 <b>{html.escape(platform)} post is age-restricted or gated.</b>"
        else:
            err_text = f"❌ <b>Failed to fetch {html.escape(platform)} details:</b> <code>{err_msg}</code>"
        await _safe_edit_error(bot, chat.id, status_msg_id, err_text)
        return

    if not has_media:
        await _safe_delete_message(bot, chat.id, status_msg_id, "details status")
        await send_rich(
            bot=bot,
            chat_id=chat.id,
            reply_to_message_id=msg.message_id,
            message_thread_id=thread_id,
            rich_html=rich_html,
            plain_html=plain_html,
        )
        return

    if status_msg:
        try:
            await status_msg.edit_text(f"📥 <b>Downloading {html.escape(platform)} media...</b>", parse_mode="HTML")
        except Exception:
            pass

    fmt_key = "video"
    res = None
    try:
        async with _DL_GLOBAL_SEM:
            sem = _get_user_sem(int(user_id))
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
                        res = await tiktok_download(url, bot, chat.id, status_msg_id, fmt_key=fmt_key, metadata_ready=True)
                elif is_instagram_url(url):
                    res = await instagram_api_download(url, "video", bot, chat.id, status_msg_id, metadata_ready=True)
                elif is_x_url(url):
                    res = await twitter_scrape_download(
                        url, "video", bot, chat.id, status_msg_id,
                        metadata_ready=True, user_id=user_id, chat_type=chat.type, strict_adult=True, prefetched=raw_data,
                    )
                elif is_reddit_url(url):
                    res = await reddit_scrape_download(
                        url, "video", bot, chat.id, status_msg_id,
                        metadata_ready=True, user_id=user_id, chat_type=chat.type, strict_adult=True, prefetched=raw_data,
                    )
                elif is_pinterest_url(url):
                    res = await pinterest_scrape_download(
                        url, "video", bot, chat.id, status_msg_id, metadata_ready=True, prefetched=raw_data,
                    )
                elif is_threads_url(url):
                    res = await threads_scrape_download(
                        url, "video", bot, chat.id, status_msg_id, metadata_ready=True, prefetched=raw_data,
                    )
    except AdultContentNotAllowed as e:
        await _cleanup_download_result(res)
        await _safe_edit_error(bot, chat.id, status_msg_id, _adult_block_text(e.reason))
        return
    except Exception as dl_err:
        log.warning("Details media download failed, sending metadata only | url=%s err=%r", url, dl_err)
        await _cleanup_download_result(res)
        res = None
        note = html.escape(str(dl_err))
        rich_html = f"<aside>Media download failed: {note}</aside>" + rich_html
        plain_html = f"<i>Media download failed: {note}</i>\n\n" + plain_html

    if not res:
        await _safe_delete_message(bot, chat.id, status_msg_id, "details status")
        await send_rich(
            bot=bot,
            chat_id=chat.id,
            reply_to_message_id=msg.message_id,
            message_thread_id=thread_id,
            rich_html=rich_html,
            plain_html=plain_html,
        )
        return

    try:
        res = await prepare_download_result_for_send(res, fmt_key=fmt_key)
        has_spoiler = bool(
            (is_premium_required(url, PREMIUM_ONLY_DOMAINS) or (isinstance(res, dict) and bool(res.get("sensitive"))))
            and is_spoiler_enabled(chat.id, chat.type)
        )
        media_items = await _normalize_details_media_items(res, has_spoiler=has_spoiler)
        if not media_items:
            await _safe_delete_message(bot, chat.id, status_msg_id, "details status")
            await send_rich(
                bot=bot,
                chat_id=chat.id,
                reply_to_message_id=msg.message_id,
                message_thread_id=thread_id,
                rich_html=rich_html,
                plain_html=plain_html,
            )
            return

        primary_items = media_items[:10]
        overflow_items = media_items[10:]
        try:
            await send_rich_with_media(
                bot=bot,
                chat_id=chat.id,
                items=primary_items,
                rich_html=rich_html,
                reply_to_message_id=msg.message_id,
                message_thread_id=thread_id,
                has_spoiler=has_spoiler,
            )
            await _safe_delete_message(bot, chat.id, status_msg_id, "details status")
            if overflow_items:
                await send_downloaded_media(
                    bot=bot,
                    chat_id=chat.id,
                    reply_to=msg.message_id,
                    status_msg_id=None,
                    path={"items": overflow_items, "title": ""},
                    fmt_key=fmt_key,
                    message_thread_id=thread_id,
                    has_spoiler=has_spoiler,
                )
        except Exception as rich_err:
            log.warning("send_rich_with_media failed, falling back to separate media + details | url=%s err=%r", url, rich_err)
            await _safe_delete_message(bot, chat.id, status_msg_id, "details status")
            await send_downloaded_media(
                bot=bot,
                chat_id=chat.id,
                reply_to=msg.message_id,
                status_msg_id=None,
                path=res,
                fmt_key=fmt_key,
                message_thread_id=thread_id,
                has_spoiler=has_spoiler,
            )
            await send_rich(
                bot=bot,
                chat_id=chat.id,
                reply_to_message_id=msg.message_id,
                message_thread_id=thread_id,
                rich_html=rich_html,
                plain_html=plain_html,
            )
    finally:
        await _cleanup_download_result(res)

async def _dl_worker(app, chat_id, reply_to, raw_url, fmt_key, status_msg_id, format_id: str | None = None, has_audio: bool = False, engine: str | None = None, message_thread_id: int | None = None, metadata_ready: bool = False, user_id: int | None = None, _flood_retry: int = 0, known_size: int = 0, chat_type: str = "", msg_date: float = 0.0):
    if user_id is not None:
        if not chat_type:
            try:
                chat_type = str((await app.bot.get_chat(chat_id)).type or "")
            except Exception as e:
                log.debug("Failed to resolve chat type for premium gate | chat_id=%r err=%r", chat_id, e)
                chat_type = ""
        _ok, _reason = _premium_link_allowed(raw_url, int(user_id), int(chat_id), chat_type)
        if not _ok:
            log.warning("Download worker blocked premium-only URL | url=%s user=%s chat=%s reason=%s", raw_url, user_id, chat_id, _reason)
            if status_msg_id:
                await _safe_edit_error(app.bot, chat_id, status_msg_id, _premium_link_block_text("single", _reason, url=raw_url))
            return

    bot = app.bot
    path = None
    t_detect = time.monotonic()
    current_stage = "detection"
    platform = _platform_label(raw_url)
    try:
        since_msg_str = f" since_msg={time.time() - msg_date:.2f}s" if msg_date > 0 else ""
        log.info(
            "Download worker start | platform=%s url=%s fmt_key=%s format_id=%s has_audio=%s engine=%s%s",
            platform, raw_url, fmt_key, format_id, has_audio, engine, since_msg_str,
        )
        is_tiktok_url = is_tiktok(raw_url)
        stage("detection", t_detect, job=raw_url)
        current_stage = "scrape"
        if is_tiktok_url:
                t_tiktok = time.monotonic()
                path = await tiktok_download(raw_url, bot, chat_id, status_msg_id, fmt_key, metadata_ready=metadata_ready)
                stage("tiktok_download", t_tiktok, job=raw_url)

                if isinstance(path, dict) and path.get("choice_required") == "tiktok_slideshow":
                    data = {
                        "url": raw_url,
                        "user": user_id,
                        "reply_to": reply_to,
                        "message_thread_id": message_thread_id,
                        "chat_id": chat_id,
                    }
                    
                    settings = get_user_settings(user_id) if user_id else {}
                    auto_tt_format = settings.get("tiktok_slideshow", "ask").lower()
                    
                    if auto_tt_format != "ask":
                        log.info(f"Auto-selecting TikTok Slideshow format ({auto_tt_format}) for user {user_id}")
                        fmt_map = {"images": "slideshow_images", "video": "slideshow_video", "audio": "mp3"}
                        mapped_fmt = fmt_map.get(auto_tt_format, "slideshow_video")

                        if status_msg_id:
                            try:
                                await bot.edit_message_text(chat_id=chat_id, message_id=status_msg_id, text=_metadata_status(raw_url), parse_mode="HTML")
                            except Exception:
                                pass

                        mock_context = type("MockContext", (object,), {"application": app})()
                        mock_chat = type("MockChat", (object,), {"id": chat_id})()
                        mock_msg = type("MockMessage", (object,), {"chat": mock_chat, "message_id": status_msg_id})() if status_msg_id else None
                        
                        return await _start_dl_task(
                            context=mock_context,
                            message=mock_msg,
                            data=data,
                            fmt_key=mapped_fmt,
                            format_id=None,
                            has_audio=False,
                            status_ready=True,
                        )
                    await _show_tiktok_slideshow_picker(
                        bot=bot,
                        chat_id=chat_id,
                        status_msg_id=status_msg_id,
                        data=data,
                        media=path.get("media") or {},
                        message_thread_id=message_thread_id,
                    )
                    return
        
                actual_path = path.get("path") if isinstance(path, dict) else path
                result_kind = str((path or {}).get("kind") or "").lower() if isinstance(path, dict) else ""
                should_validate_video = fmt_key != "mp3" and result_kind != "audio" and not (isinstance(path, dict) and path.get("validated"))

                if should_validate_video and actual_path and await asyncio.to_thread(is_invalid_video, actual_path):
                    await _remove_file(actual_path, "invalid TikTok")
                    raise RuntimeError("Static video")
        else:
            async with YTDLP_SEM:
                t_dl = time.monotonic()
                path = await download_non_tiktok(
                    raw_url=raw_url,
                    fmt_key=fmt_key,
                    bot=bot,
                    chat_id=chat_id,
                    status_msg_id=status_msg_id,
                    format_id=format_id,
                    has_audio=has_audio,
                    engine=engine,
                    metadata_ready=metadata_ready,
                    known_size=known_size,
                    user_id=user_id,
                    chat_type=chat_type,
                    strict_adult=user_id is not None,
                )
                stage("download", t_dl, job=raw_url)
        if isinstance(path, dict) and path.get("handled"):
            log.info("Download already handled (no media to send) | url=%s", raw_url)
            if status_msg_id:
                await _safe_delete_message(bot, chat_id, status_msg_id, "download status")
            return
        current_stage = "prepare"
        prepare_started = time.monotonic()
        adult_social = bool(isinstance(path, dict) and path.get("sensitive"))
        path = await prepare_download_result_for_send(path, fmt_key=fmt_key)
        stage("processing", prepare_started, job=raw_url)
        log.info("Prepare media done | url=%s elapsed=%.2fs", raw_url, time.monotonic() - prepare_started)
        current_stage = "upload"
        upload_started = time.monotonic()
        has_spoiler = False
        if chat_type != "private" and is_spoiler_enabled(chat_id, chat_type):
            if adult_social:
                has_spoiler = True
                log.info("Spoiler applied | chat_id=%s url=%s scope=adult_social", chat_id, raw_url)
            elif is_premium_required(raw_url, PREMIUM_ONLY_DOMAINS):
                has_spoiler = True
                log.info(
                    "Spoiler applied | chat_id=%s url=%s domain=%s",
                    chat_id, raw_url, _host(raw_url),
                )
        await send_downloaded_media(
            bot=bot,
            chat_id=chat_id,
            reply_to=reply_to,
            status_msg_id=status_msg_id,
            path=path,
            fmt_key=fmt_key,
            message_thread_id=message_thread_id,
            has_spoiler=has_spoiler,
        )
        stage("upload", upload_started, job=raw_url)
        stage("total", t_detect, job=raw_url)
        if status_msg_id:
            await _safe_delete_message(bot, chat_id, status_msg_id, "download status")
    except Exception as e:
        err = str(e) or repr(e)
        if isinstance(e, AdultContentNotAllowed):
            reason = getattr(e, "reason", "") or ""
            log.info(
                "Download worker blocked adult social media | url=%s user=%s chat=%s reason=%s",
                raw_url, user_id, chat_id, reason,
            )
            await _cleanup_download_result(path)
            return await _safe_edit_error(
                bot, chat_id, status_msg_id,
                _adult_block_text(reason),
            )
        if "Flood control exceeded" in err and "Retry in" in err and _flood_retry < _MAX_FLOOD_RETRY:
            m = re.search(r"Retry in (\d+)", err)
            wait_time = int(m.group(1)) if m else 5
            log.warning("Download worker flood retry | chat_id=%s wait=%s retry=%s url=%s", chat_id, wait_time, _flood_retry + 1, raw_url)
            await _cleanup_download_result(path)
            await asyncio.sleep(wait_time)
            return await _dl_worker(
                app=app,
                chat_id=chat_id,
                reply_to=reply_to,
                raw_url=raw_url,
                fmt_key=fmt_key,
                status_msg_id=status_msg_id,
                format_id=format_id,
                has_audio=has_audio,
                engine=engine,
                message_thread_id=message_thread_id,
                metadata_ready=metadata_ready,
                user_id=user_id,
                _flood_retry=_flood_retry + 1,
                known_size=known_size,
                chat_type=chat_type,
            )
        log.warning(
            "Download worker failed | platform=%s stage=%s chat_id=%s url=%s err=%r",
            platform, current_stage, chat_id, raw_url, e,
        )
        await _cleanup_download_result(path)
        public_err = html.escape(err.strip())[:3500] or "Unknown downloader error"
        if "unsupported url" in err.lower():
            await _safe_edit_error(bot, chat_id, status_msg_id, f"<b>Unsupported URL</b>\n\n<code>{public_err}</code>")
        else:
            await _safe_edit_error(bot, chat_id, status_msg_id, f"<b>Download failed ({html.escape(platform)})</b>\n\n<code>{public_err}</code>")

async def _download_one_for_batch(url: str, fmt_key: str, bot, chat_id, status_msg_id, message_thread_id=None, user_id: int | None = None, chat_type: str = "private"):
    if is_tiktok(url):
        async with TIKTOK_LOCK:
            res = await tiktok_download(url, bot, chat_id, None, fmt_key, metadata_ready=True)
            if isinstance(res, dict) and res.get("choice_required") == "tiktok_slideshow":
                media = res.get("media") or {}
                video_url = media.get("video_url") or media.get("music_url") or ""
                if not video_url:
                    return None
                res = await tiktok_download(url, bot, chat_id, None, "slideshow_video", metadata_ready=True)
            return res
    async with YTDLP_SEM:
        return await download_non_tiktok(
            raw_url=url,
            fmt_key=fmt_key,
            bot=bot,
            chat_id=chat_id,
            status_msg_id=None,
            format_id=None,
            has_audio=False,
            engine=None,
            metadata_ready=True,
            known_size=0,
            user_id=user_id,
            chat_type=chat_type,
            strict_adult=user_id is not None,
        )


async def _batch_dl_worker(app, chat_id, reply_to, urls: list, status_msg_id, fmt_key: str = "video", message_thread_id=None, user_id: int | None = None, chat_type: str = "private"):
    bot = app.bot
    total = len(urls)
    done = {"n": 0}
    lock = asyncio.Lock()
    sem = asyncio.Semaphore(5)
    results = [None] * total
    errors: list[tuple[str, str, str] | None] = [None] * total

    async def _render(status_text: str):
        if not status_msg_id:
            return
        try:
            await bot.edit_message_text(chat_id=chat_id, message_id=status_msg_id, text=status_text, parse_mode="HTML")
        except Exception:
            pass

    t0 = time.monotonic()
    log.info("Batch download start | chat_id=%s total=%s urls=%s", chat_id, total, urls)
    await _render(f"📦 <b>Batch download started</b>\n<code>{done['n']}/{total}</code> done...")

    async def _task(idx: int, u: str):
        platform = _platform_label(u)
        item_stage = "scrape"
        async with sem:
            try:
                res = await _download_one_for_batch(u, fmt_key, bot, chat_id, None, message_thread_id, user_id=user_id, chat_type=chat_type)
                if res:
                    item_stage = "prepare"
                    res = await prepare_download_result_for_send(res, fmt_key=fmt_key)
                if res:
                    res = res if isinstance(res, dict) else {"path": res}
                    res["has_spoiler"] = bool(
                        (is_premium_required(u, PREMIUM_ONLY_DOMAINS) or bool(res.get("sensitive")))
                        and is_spoiler_enabled(chat_id, chat_type)
                    )
                    if res["has_spoiler"]:
                        log.info("Spoiler applied | chat_id=%s scope=batch domain=%s", chat_id, _host(u))
                results[idx] = res
            except Exception as e:
                reason = str(e).strip() or repr(e)
                log.warning(
                    "Batch item failed | idx=%s/%s platform=%s stage=%s url=%s err=%r",
                    idx + 1, total, platform, item_stage, u, e,
                )
                errors[idx] = (u, platform, reason)
                results[idx] = None
            finally:
                async with lock:
                    done["n"] += 1
                    await _render(f"📦 <b>Batch downloading...</b>\n<code>{done['n']}/{total}</code> done")

    await asyncio.gather(*(_task(i, u) for i, u in enumerate(urls)))
    ok = [r for r in results if r]
    failed = [err for err in errors if err is not None]
    log.info("Batch download done | chat_id=%s ok=%s/%s failed=%s elapsed=%.2fs", chat_id, len(ok), total, len(failed), time.monotonic() - t0)

    def _format_failed_lines(items: list[tuple[str, str, str]]) -> list[str]:
        out = []
        for u, plat, reason in items:
            short_u = u if len(u) <= 60 else u[:57] + "..."
            out.append(f"• <b>{html.escape(plat)}</b> (<code>{html.escape(short_u)}</code>): <code>{html.escape(reason[:200])}</code>")
        return out

    if not ok:
        lines = ["<b>Batch download failed</b>\n"]
        if failed:
            lines.extend(_format_failed_lines(failed))
        else:
            lines.append("<code>All links failed to download.</code>")
        await _render("\n".join(lines)[:3900])
        return

    await _render(f"📤 <b>Uploading {len(ok)} item...</b>")
    has_spoiler = False
    if chat_type != "private" and is_spoiler_enabled(chat_id, chat_type):
        if any(is_premium_required(u, PREMIUM_ONLY_DOMAINS) or (isinstance(r, dict) and r.get("sensitive")) for u, r in zip(urls, results)):
            has_spoiler = True
            log.info("Spoiler applied | chat_id=%s scope=batch", chat_id)
    try:
        await send_batch_downloaded_media(
            bot=bot,
            chat_id=chat_id,
            reply_to=reply_to,
            status_msg_id=status_msg_id,
            results=ok,
            message_thread_id=message_thread_id,
            has_spoiler=has_spoiler,
        )
    finally:
        if status_msg_id:
            await _safe_delete_message(bot, chat_id, status_msg_id, "batch status")

    if failed:
        lines = [f"<b>{len(failed)}/{total} link(s) failed to download:</b>\n"]
        lines.extend(_format_failed_lines(failed))
        try:
            await bot.send_message(
                chat_id=chat_id,
                text="\n".join(lines)[:3900],
                parse_mode="HTML",
                reply_to_message_id=reply_to,
                message_thread_id=message_thread_id,
                disable_web_page_preview=True,
            )
        except Exception as send_err:
            log.warning("Failed to send batch partial failure summary | chat_id=%s err=%r", chat_id, send_err)

async def dl_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_join_or_block(update, context):
        return
    msg = update.message
    if not msg or not update.effective_user:
        return
    if not context.args:
        return await msg.reply_text(
            "Send a video link to download.\n\n"
            "By using this downloader, you are responsible for the content you download and how you use it."
        )

    is_details, cleaned_args = _split_details_tokens(context.args)
    if not cleaned_args:
        return await msg.reply_text("Send a supported link with --details to inspect post metadata.")

    all_batch_urls = [u for u in extract_all_urls(" ".join(cleaned_args), limit=5) if is_supported_platform(u)]
    user_id = update.effective_user.id
    if is_details:
        if len(all_batch_urls) > 1:
            return await msg.reply_text("Please provide a single link when using --details.")
        target_url = all_batch_urls[0] if all_batch_urls else cleaned_args[0]
        try:
            target_url = validate_public_http_url(target_url)
        except ValueError as e:
            return await msg.reply_text(f"<b>Invalid URL:</b> <code>{html.escape(str(e))}</code>", parse_mode="HTML")
        if not _supports_details(target_url):
            return await msg.reply_text("The --details flag is supported for TikTok, Instagram, X, Reddit, Pinterest, and Threads links.")
        ok, reason = _premium_link_allowed(target_url, user_id, msg.chat.id, msg.chat.type)
        if not ok:
            return await msg.reply_text(_premium_link_block_text("single", reason, url=target_url), parse_mode="HTML")
        wait_time = _check_and_consume_limit(user_id)
        if wait_time > 0:
            return await msg.reply_text(f"You are not a premium user. Please wait for a {wait_time}s cooldown.")
        return await _handle_details(context=context, msg=msg, url=target_url, user_id=user_id)

    if len(all_batch_urls) > 1:
        chat = msg.chat
        validated_batch = []
        for u in all_batch_urls:
            try:
                validated_batch.append(validate_public_http_url(u))
            except ValueError as e:
                return await msg.reply_text(f"<b>Invalid URL:</b> <code>{html.escape(str(e))}</code>", parse_mode="HTML")
        all_batch_urls = validated_batch
        for u in all_batch_urls:
            ok, reason = _premium_link_allowed(u, user_id, chat.id, chat.type)
            if not ok:
                return await msg.reply_text(_premium_link_block_text("batch", reason, url=u), parse_mode="HTML")
        wait_time = _check_and_consume_limit(user_id, count=len(all_batch_urls))
        if wait_time > 0:
            return await msg.reply_text(f"You are not a premium user. Please wait for a {wait_time}s cooldown.")
        settings = get_user_settings(user_id)
        auto_choice = str(settings.get("autodl_format") or "video").lower()
        fmt_key = "mp3" if auto_choice == "mp3" else "video"
        silent_mode = bool(settings.get("silent_download")) and fmt_key == "video"
        status_msg = None
        if not silent_mode:
            status_msg = await msg.reply_text(f"📦 <b>Batch download</b>\n<code>0/{len(all_batch_urls)}</code> done", parse_mode="HTML")
        else:
            try:
                await msg.set_reaction("😍")
            except Exception:
                pass
        async def _spawn_batch():
            async with _DL_GLOBAL_SEM:
                await _batch_dl_worker(
                    app=context.application,
                    chat_id=msg.chat.id,
                    reply_to=msg.message_id,
                    urls=all_batch_urls,
                    status_msg_id=status_msg.message_id if status_msg else None,
                    fmt_key=fmt_key,
                    message_thread_id=getattr(msg, "message_thread_id", None),
                    user_id=user_id,
                    chat_type=msg.chat.type,
                )
        context.application.create_task(_spawn_batch())
        return

    any_urls = extract_all_urls(" ".join(cleaned_args), limit=1)
    url = all_batch_urls[0] if all_batch_urls else (any_urls[0] if any_urls else cleaned_args[0])
    try:
        url = validate_public_http_url(url)
    except ValueError as e:
        return await msg.reply_text(f"<b>Invalid URL:</b> <code>{html.escape(str(e))}</code>", parse_mode="HTML")

    ok, reason = _premium_link_allowed(url, user_id, msg.chat.id, msg.chat.type)
    if not ok:
        return await msg.reply_text(_premium_link_block_text("single", reason, url=url), parse_mode="HTML")
    wait_time = _check_and_consume_limit(user_id)
    if wait_time > 0:
        return await msg.reply_text(f"You are not a premium user. Please wait for a {wait_time}s cooldown.")

    msg_date = msg.date.timestamp() if (msg and getattr(msg, "date", None)) else time.time()
    delay = max(0.0, time.time() - msg_date)
    log.info(
        "Link detected (/dl) | platform=%s url=%s user_id=%s chat_id=%s delay=%.2fs",
        _platform_label(url), url, user_id, msg.chat.id, delay,
    )
    
    dl_id = uuid.uuid4().hex[:8]
    DL_CACHE[dl_id] = {
        "url": url,
        "user": user_id,
        "chat_id": msg.chat.id,
        "chat_type": msg.chat.type,
        "reply_to": msg.message_id,
        "message_thread_id": getattr(msg, "message_thread_id", None),
        "ts": time.time(),
        "msg_date": msg_date,
    }
    settings = get_user_settings(user_id)
    auto_choice = str(settings.get("autodl_format") or "ask").lower()
    if is_nekopoi_url(url) or is_thisvid_url(url):
        auto_choice = "video"

    is_yt = is_youtube_url(url) and not is_youtube_shorts_url(url)
    silent_mode = bool(settings.get("silent_download")) and auto_choice == "video" and not is_yt

    if auto_choice in ("video", "mp3"):
        if silent_mode:
            try:
                await msg.set_reaction("😍")
            except Exception:
                pass
            status_msg = None
            status_ready = True
        else:
            status_msg = await msg.reply_text(_metadata_status(url), parse_mode="HTML")
            status_ready = True

        return await _process_choice(
            context=context,
            message=status_msg,
            dl_id=dl_id,
            data=DL_CACHE[dl_id],
            choice=auto_choice,
            user_id=user_id,
            status_ready=status_ready,
        )

    sent = await msg.reply_text("📥 <b>Select format</b>", reply_markup=dl_keyboard(dl_id), parse_mode="HTML")
    register_message_owner(msg.chat.id, sent.message_id, user_id)


async def dlengine_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or not q.data:
        return
    _, dl_id, _engine = q.data.split(":", 2)
    data = DL_CACHE.get(dl_id)
    if not await guard_callback_owner(q, session_data=data, alert_text="This request does not belong to you."):
        return
    if not await require_join_or_block(update, context):
        return
    await q.answer()
    if not q.message:
        return
    if not data:
        return await q.edit_message_text("Request expired.")

    ok, reason = _premium_link_allowed(data["url"], q.from_user.id, q.message.chat.id, q.message.chat.type)
    if not ok:
        DL_CACHE.pop(dl_id, None)
        return await q.edit_message_text(_premium_link_block_text("single", reason, url=data["url"]), parse_mode="HTML")

    data["engine"] = "ytdlp"
    log.info("Engine callback selected | url=%s engine=ytdlp", data.get("url"))
    await q.edit_message_text("<b>Fetching video formats...</b>", parse_mode="HTML")
    return await _show_resolution_picker(context, q.message, dl_id, data, engine="ytdlp")


async def dl_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or not q.data:
        return
    _, dl_id, choice = q.data.split(":", 2)
    data = DL_CACHE.get(dl_id)
    if not await guard_callback_owner(q, session_data=data, alert_text="This request does not belong to you."):
        return
    if not await require_join_or_block(update, context):
        return
    await q.answer()
    if not q.message and not q.inline_message_id:
        return
    if not data:
        return await q.edit_message_text("Data expired.")

    chat_id = q.message.chat.id if q.message else 0
    chat_type = q.message.chat.type if q.message else str(data.get("chat_type") or "private")
    ok, reason = _premium_link_allowed(data["url"], q.from_user.id, chat_id, chat_type)
    if not ok:
        DL_CACHE.pop(dl_id, None)
        return await q.edit_message_text(_premium_link_block_text("single", reason, url=data["url"]), parse_mode="HTML")

    if choice == "cancel":
        DL_CACHE.pop(dl_id, None)
        return await q.edit_message_text("Cancelled.")
    return await _process_choice(context=context, message=q.message, dl_id=dl_id, data=data, choice=choice, user_id=q.from_user.id)


async def tiktok_slideshow_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or not q.data:
        return
    _, dl_id, choice = q.data.split(":", 2)
    data = DL_CACHE.get(dl_id)
    if not await guard_callback_owner(q, session_data=data, alert_text="This request does not belong to you."):
        return
    if not await require_join_or_block(update, context):
        return
    await q.answer()
    if not q.message and not q.inline_message_id:
        return
    if not data:
        return await q.edit_message_text("Request expired.")
    if choice == "cancel":
        DL_CACHE.pop(dl_id, None)
        return await q.edit_message_text("Cancelled.")
    fmt_map = {
        "images": "slideshow_images",
        "video": "slideshow_video",
        "audio": "mp3",
    }
    fmt_key = fmt_map.get(choice)
    if not fmt_key:
        return await q.edit_message_text("Invalid slideshow option.")
    await q.edit_message_text(_metadata_status(data["url"]), parse_mode="HTML")
    DL_CACHE.pop(dl_id, None)
    if q.inline_message_id or data.get("inline_message_id"):
        from .inline import start_inline_dl
        from .state import INLINE_CACHE
        inl_id = str(data.get("inline_id") or uuid.uuid4().hex[:10])
        entry = INLINE_CACHE.get(inl_id) or {
            "url": data["url"],
            "user": q.from_user.id,
            "user_id": q.from_user.id,
            "chat_type": data.get("chat_type") or "private",
            "inline_message_id": q.inline_message_id or data.get("inline_message_id"),
            "ts": time.time(),
        }
        context.application.create_task(start_inline_dl(context, inl_id, entry, fmt_key=fmt_key, skip_picker=True))
        return
    return await _start_dl_task(
        context=context,
        message=q.message,
        data=data,
        fmt_key=fmt_key,
        format_id=None,
        has_audio=False,
        status_ready=True,
    )


async def dlres_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or not q.data:
        return

    _, dl_id, height_raw = q.data.split(":", 2)
    data = DL_CACHE.get(dl_id)

    if not await guard_callback_owner(q, session_data=data, alert_text="This request does not belong to you."):
        return
    if not await require_join_or_block(update, context):
        return
    if not q.message and not q.inline_message_id:
        await q.answer()
        return

    if not data:
        await q.answer()
        return await q.edit_message_text("Request expired.")

    chat_id = q.message.chat.id if q.message else 0
    chat_type = q.message.chat.type if q.message else str(data.get("chat_type") or "private")
    ok, reason = _premium_link_allowed(data["url"], q.from_user.id, chat_id, chat_type)
    if not ok:
        await q.answer()
        DL_CACHE.pop(dl_id, None)
        return await q.edit_message_text(_premium_link_block_text("single", reason, url=data["url"]), parse_mode="HTML")

    try:
        height = int(height_raw)
    except (TypeError, ValueError):
        await q.answer()
        return await q.edit_message_text("Invalid resolution.")

    if height > 720 and not is_premium_user(q.from_user.id):
        return await q.answer("You are not a premium user! Upgrade to download resolutions above 720p.", show_alert=True)

    await q.answer()

    res_map = data.get("res_map") or {}
    picked = res_map.get(height)
    if not picked:
        return await q.edit_message_text("Resolution is no longer available.")

    engine = data.get("engine")
    silent_picker = bool(data.get("silent_picker"))
    DL_CACHE.pop(dl_id, None)

    log.info(
        "Resolution callback selected | url=%s height=%s format_id=%s has_audio=%s engine=%s picked=%s since_msg=%.2fs",
        data.get("url"), height, picked.get("format_id"), picked.get("has_audio"), engine, picked,
        time.time() - float(data.get("msg_date") or data.get("ts") or time.time()),
    )

    if q.inline_message_id or data.get("inline_message_id"):
        from .inline import start_inline_dl
        from .state import INLINE_CACHE
        inl_id = str(data.get("inline_id") or uuid.uuid4().hex[:10])
        entry = INLINE_CACHE.get(inl_id) or {
            "url": data["url"],
            "user": q.from_user.id,
            "user_id": q.from_user.id,
            "chat_type": chat_type,
            "inline_message_id": q.inline_message_id or data.get("inline_message_id"),
            "ts": time.time(),
        }
        context.application.create_task(
            start_inline_dl(
                context,
                inl_id,
                entry,
                fmt_key="video",
                format_id=_format_id_for_engine(engine, height, picked),
                has_audio=bool(picked.get("has_audio")),
                engine=_engine_for_picked(engine, picked),
                known_size=int(picked.get("total_size") or 0),
                skip_picker=True,
            )
        )
        return

    if silent_picker:
        await _safe_delete_message(context.bot, q.message.chat.id, q.message.message_id, "resolution picker")
        return await _start_dl_task(
            context=context,
            message=None,
            data=data,
            fmt_key="video",
            format_id=_format_id_for_engine(engine, height, picked),
            has_audio=bool(picked.get("has_audio")),
            label=f"{height}p",
            engine=_engine_for_picked(engine, picked),
            status_ready=True,
            known_size=int(picked.get("total_size") or 0),
        )

    return await _start_dl_task(
        context=context,
        message=q.message,
        data=data,
        fmt_key="video",
        format_id=_format_id_for_engine(engine, height, picked),
        has_audio=bool(picked.get("has_audio")),
        label=f"{height}p",
        engine=_engine_for_picked(engine, picked),
        known_size=int(picked.get("total_size") or 0),
    )

try:
    init_premium_db()
except Exception as e:
    log.warning("Premium DB init from downloader router failed | err=%r", e)
