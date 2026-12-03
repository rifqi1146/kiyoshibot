import asyncio
import html
import json
import logging
import os
import re
import uuid
from urllib.parse import urlencode

import aiofiles
import aiohttp
from curl_cffi.requests import AsyncSession
from handlers.dl.adult_gate import check_adult_access, is_adult_media
from handlers.dl.aria2 import download_aria2
from handlers.dl.constants import MAX_TG_SIZE, TMP_DIR
from handlers.dl.progress import TransferStats
from handlers.dl.utils import (
    AdultContentNotAllowed,
    FileSizeLimitExceeded,
    check_media_size_limit,
    host_from_url,
    sanitize_filename,
)
from utils.http import get_http_session

try:
    from handlers.dl.constants import BASE_DIR
except Exception:
    BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

log = logging.getLogger(__name__)

COOKIES_PATH = os.path.abspath(os.path.join(BASE_DIR, "..", "..", "data", "cookies.txt"))
DEBUG_TWITTER = True
_COOKIE_SIGNATURE = None
_COOKIE_MAP_CACHE = None
_COOKIE_HEADER_CACHE = None
_X_ARIA2_THRESHOLD = int(os.getenv("X_ARIA2_THRESHOLD", str(32 * 1024 * 1024)))
_X_HOSTS = frozenset({
    "x.com",
    "www.x.com",
    "twitter.com",
    "www.twitter.com",
    "mobile.twitter.com",
    "t.co",
    "www.t.co",
    "fxtwitter.com",
    "www.fxtwitter.com",
    "vxtwitter.com",
    "www.vxtwitter.com",
    "fixupx.com",
    "www.fixupx.com",
    "fixvx.com",
    "www.fixvx.com",
})
AUTH_TOKEN = "AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
API_HOSTNAME = "x.com"
API_BASE = f"https://{API_HOSTNAME}/i/api/graphql/"
API_ENDPOINT = API_BASE + "2ICDjqPd81tulZcYrtpTuQ/TweetResultByRestId"
STATUS_RE = re.compile(r"https?://(?:www\.|mobile\.)?(?:fx|vx|fixup|fixv)?(?:twitter|x)\.com/[^/]+/status/(\d+)", re.I)
SHORT_RE = re.compile(r"https?://t\.co/\w+", re.I)
RES_RE = re.compile(r"(\d+)x(\d+)")


def _dbg(msg: str, *args):
    if DEBUG_TWITTER:
        log.warning("XDBG | " + msg, *args)



def is_x_url(url: str) -> bool:
    return host_from_url(url) in _X_HOSTS


async def _safe_edit_status(bot, chat_id, status_msg_id, text: str):
    if not status_msg_id:
        return
    try:
        await bot.edit_message_text(chat_id=chat_id, message_id=status_msg_id, text=text, parse_mode="HTML", disable_web_page_preview=True)
    except Exception:
        pass


X_COOKIE_DOMAINS = ("x.com", ".x.com", "twitter.com", ".twitter.com")
X_COOKIE_NAMES = {
    "auth_token",
    "ct0",
    "twid",
    "guest_id",
    "personalization_id",
    "lang",
    "kdt",
}


def _cookie_domain_ok(domain: str) -> bool:
    d = (domain or "").strip().lower()
    return any(d == x or d.endswith(x) for x in X_COOKIE_DOMAINS)


def _cookie_source_signature(path: str) -> tuple[float, int]:
    try:
        st = os.stat(path)
        return (st.st_mtime, st.st_size)
    except OSError:
        return (0.0, 0)


def _load_cookies(path: str) -> tuple[dict, str]:
    global _COOKIE_SIGNATURE, _COOKIE_MAP_CACHE, _COOKIE_HEADER_CACHE
    sig = _cookie_source_signature(path)
    if _COOKIE_MAP_CACHE is not None and _COOKIE_HEADER_CACHE is not None and _COOKIE_SIGNATURE == sig:
        return _COOKIE_MAP_CACHE, _COOKIE_HEADER_CACHE

    cookies = {}
    if not path or not os.path.exists(path):
        _COOKIE_SIGNATURE, _COOKIE_MAP_CACHE, _COOKIE_HEADER_CACHE = sig, {}, ""
        return _COOKIE_MAP_CACHE, _COOKIE_HEADER_CACHE

    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for raw in f:
                line = raw.strip()
                if line.startswith("#HttpOnly_"):
                    line = line[len("#HttpOnly_"):]
                elif not line or line.startswith("#"):
                    continue

                parts = line.split("\t")
                if len(parts) >= 7:
                    domain = (parts[0] or "").strip().lower()
                    name = (parts[5] or "").strip()
                    value = (parts[6] or "").strip()

                    if not name or not value:
                        continue
                    if not _cookie_domain_ok(domain):
                        continue
                    if name not in X_COOKIE_NAMES:
                        continue

                    cookies[name] = value
                    continue

                if "=" in line and "\t" not in line and not line.lower().startswith(("http://", "https://")):
                    name, value = line.split("=", 1)
                    name = name.strip()
                    value = value.strip()
                    if name in X_COOKIE_NAMES and value:
                        cookies[name] = value

        ordered = ["auth_token", "ct0", "twid", "guest_id", "personalization_id", "lang", "kdt"]
        header = "; ".join(f"{k}={cookies[k]}" for k in ordered if cookies.get(k))

        _dbg(
            "cookie loaded | path=%s count=%s header_len=%s ct0=%s auth=%s",
            path,
            len(cookies),
            len(header),
            bool(cookies.get("ct0")),
            bool(cookies.get("auth_token")),
        )

        _COOKIE_SIGNATURE, _COOKIE_MAP_CACHE, _COOKIE_HEADER_CACHE = sig, cookies, header
        return _COOKIE_MAP_CACHE, _COOKIE_HEADER_CACHE

    except Exception as e:
        _dbg("cookie load failed | path=%s err=%r", path, e)
        _COOKIE_SIGNATURE, _COOKIE_MAP_CACHE, _COOKIE_HEADER_CACHE = sig, {}, ""
        return _COOKIE_MAP_CACHE, _COOKIE_HEADER_CACHE


async def _resolve_short_url(url: str) -> str:
    session = await get_http_session()
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=10), allow_redirects=True) as resp:
            final = str(resp.url)
            _dbg("short resolve | from=%s to=%s status=%s", url, final, resp.status)
            return final
    except Exception as e:
        _dbg("short resolve aiohttp failed, trying curl_cffi | url=%s err=%r", url, e)
    async with AsyncSession(impersonate="chrome131", timeout=10) as cs:
        resp = await cs.get(url, allow_redirects=True)
        final = str(resp.url)
        _dbg("short resolve curl_cffi | from=%s to=%s status=%s", url, final, resp.status_code)
        return final


def _extract_status_id(url: str) -> str:
    text = (url or "").strip()
    m = STATUS_RE.search(text)
    if m:
        return (m.group(1) or "").strip()
    return ""


def _build_api_headers() -> dict:
    cookie_map, cookie_header = _load_cookies(COOKIES_PATH)
    csrf = cookie_map.get("ct0", "")
    auth = cookie_map.get("auth_token", "")

    if not csrf or not auth or not cookie_header:
        return {}

    _dbg("api headers build | cookie_len=%s ct0_len=%s auth_len=%s", len(cookie_header), len(csrf), len(auth))

    return {
        "authorization": "Bearer " + AUTH_TOKEN,
        "x-twitter-auth-type": "OAuth2Session",
        "x-twitter-client-language": "en",
        "x-twitter-active-user": "yes",
        "x-csrf-token": csrf,
        "cookie": cookie_header,
        "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "accept": "*/*",
        "referer": "https://x.com/",
        "origin": "https://x.com",
    }


def _build_api_query(tweet_id: str) -> str:
    variables = {"tweetId": tweet_id, "withCommunity": False, "includePromotedContent": False, "withVoice": False}
    features = {
        "creator_subscriptions_tweet_preview_api_enabled": True,
        "tweetypie_unmention_optimization_enabled": True,
        "responsive_web_edit_tweet_api_enabled": True,
        "graphql_is_translatable_rweb_tweet_is_translatable_enabled": True,
        "view_counts_everywhere_api_enabled": True,
        "longform_notetweets_consumption_enabled": True,
        "responsive_web_twitter_article_tweet_consumption_enabled": False,
        "tweet_awards_web_tipping_enabled": False,
        "freedom_of_speech_not_reach_fetch_enabled": True,
        "standardized_nudges_misinfo": True,
        "tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled": True,
        "longform_notetweets_rich_text_read_enabled": True,
        "longform_notetweets_inline_media_enabled": True,
        "responsive_web_graphql_exclude_directive_enabled": True,
        "verified_phone_label_enabled": False,
        "responsive_web_media_download_video_enabled": False,
        "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
        "responsive_web_graphql_timeline_navigation_enabled": True,
        "responsive_web_enhance_cards_enabled": False,
    }
    field_toggles = {"withArticleRichContentState": False}
    return urlencode({
        "variables": json.dumps(variables, separators=(",", ":")),
        "features": json.dumps(features, separators=(",", ":")),
        "fieldToggles": json.dumps(field_toggles, separators=(",", ":")),
    })


class _TweetUnavailableError(RuntimeError):
    pass


def _parse_graphql_result(data: dict) -> dict:
    result = ((data.get("data") or {}).get("tweetResult") or {}).get("result")
    if not result:
        raise _TweetUnavailableError("tweet unavailable")
    if result.get("__typename") in ("TweetUnavailable", "TweetTombstone"):
        raise _TweetUnavailableError("tweet unavailable")
    if result.get("tweet") and isinstance(result["tweet"], dict):
        result = result["tweet"]
    if not (result.get("legacy") or {}):
        raise _TweetUnavailableError("tweet data not found")
    return result


def _fxtwitter_to_result(payload: dict, tweet_id: str) -> dict:
    if not isinstance(payload, dict) or payload.get("code") != 200 or not isinstance(payload.get("tweet"), dict):
        msg = payload.get("message") if isinstance(payload, dict) else ""
        raise RuntimeError(msg or "fxtwitter tweet unavailable")
    t = payload["tweet"]
    media_obj = t.get("media") or {}
    raw_media = media_obj.get("all") or []
    if not raw_media:
        raw_media = list(media_obj.get("photos") or []) + list(media_obj.get("videos") or [])
    media_entities = []
    for m in raw_media:
        if not isinstance(m, dict):
            continue
        mtype = str(m.get("type") or "").strip().lower()
        if mtype == "photo":
            u = str(m.get("url") or "").strip()
            if u:
                media_entities.append({
                    "type": "photo",
                    "media_url_https": u,
                    "original_info": {"width": int(m.get("width") or 0), "height": int(m.get("height") or 0)},
                })
        elif mtype in ("video", "gif", "animated_gif"):
            variants = []
            for f in m.get("formats") or []:
                if isinstance(f, dict) and str(f.get("container") or "").lower() == "mp4" and f.get("url"):
                    variants.append({
                        "content_type": "video/mp4",
                        "url": str(f["url"]).strip(),
                        "bitrate": int(f.get("bitrate") or 0),
                    })
            if not variants and m.get("url"):
                variants.append({"content_type": "video/mp4", "url": str(m["url"]).strip(), "bitrate": 0})
            if variants:
                media_entities.append({
                    "type": "animated_gif" if mtype in ("gif", "animated_gif") else "video",
                    "video_info": {
                        "duration_millis": int(float(m.get("duration") or 0) * 1000),
                        "variants": variants,
                    },
                })
    author = t.get("author") or {}
    verified = bool((author.get("verification") or {}).get("verified"))
    return {
        "rest_id": str(t.get("id") or tweet_id),
        "views": {"count": t.get("views")} if t.get("views") is not None else {},
        "core": {
            "user_results": {
                "result": {
                    "is_blue_verified": verified,
                    "legacy": {
                        "screen_name": str(author.get("screen_name") or ""),
                        "name": str(author.get("name") or ""),
                        "verified": verified,
                        "created_at": str(author.get("joined") or ""),
                        "followers_count": author.get("followers"),
                        "friends_count": author.get("following"),
                        "statuses_count": author.get("media_count"),
                        "favourites_count": author.get("likes"),
                        "description": str(author.get("description") or ""),
                    },
                }
            }
        },
        "legacy": {
            "id_str": str(t.get("id") or tweet_id),
            "full_text": str(t.get("text") or (t.get("raw_text") or {}).get("text") or ""),
            "created_at": str(t.get("created_at") or ""),
            "favorite_count": t.get("likes"),
            "retweet_count": t.get("retweets"),
            "reply_count": t.get("replies"),
            "quote_count": t.get("quotes"),
            "bookmark_count": t.get("bookmarks"),
            "lang": str(t.get("lang") or ""),
            "is_quote_status": bool(t.get("quote")),
            "possibly_sensitive": bool(t.get("possibly_sensitive")),
            "extended_entities": {"media": media_entities},
        },
    }


async def _get_tweet_result(tweet_id: str) -> dict:
    errors = []
    headers = _build_api_headers()
    if headers:
        req_url = API_ENDPOINT + "?" + _build_api_query(tweet_id)
        session = await get_http_session()
        _dbg("api fetch start | tweet_id=%s", tweet_id)
        skip_curl_graphql = False
        try:
            async with session.get(req_url, headers=headers, timeout=aiohttp.ClientTimeout(total=12), allow_redirects=True) as resp:
                text = await resp.text()
                _dbg("api fetch done | status=%s body_len=%s", resp.status, len(text))
                if resp.status != 200:
                    raise RuntimeError(f"HTTP {resp.status}")
            return _parse_graphql_result(json.loads(text))
        except _TweetUnavailableError as e:
            errors.append(f"graphql_aiohttp={e}")
            skip_curl_graphql = True
            _dbg("graphql unavailable, trying fxtwitter | tweet_id=%s err=%r", tweet_id, e)
        except Exception as e:
            errors.append(f"graphql_aiohttp={e}")
            _dbg("graphql aiohttp failed, trying curl_cffi | tweet_id=%s err=%r", tweet_id, e)
        if not skip_curl_graphql:
            try:
                async with AsyncSession(impersonate="chrome131", timeout=12) as cs:
                    resp = await cs.get(req_url, headers=headers, allow_redirects=True)
                    _dbg("api curl_cffi done | status=%s body_len=%s", resp.status_code, len(resp.text or ""))
                    if resp.status_code != 200:
                        raise RuntimeError(f"HTTP {resp.status_code}")
                    return _parse_graphql_result(resp.json())
            except Exception as e:
                errors.append(f"graphql_curl={e}")
                _dbg("graphql curl_cffi failed, trying fxtwitter | tweet_id=%s err=%r", tweet_id, e)
    else:
        errors.append("cookies=missing")

    fx_url = f"https://api.fxtwitter.com/i/status/{tweet_id}"
    session = await get_http_session()
    try:
        async with session.get(fx_url, timeout=aiohttp.ClientTimeout(total=12), allow_redirects=True) as resp:
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}")
            payload = await resp.json()
        return _fxtwitter_to_result(payload, tweet_id)
    except Exception as e:
        errors.append(f"fx_aiohttp={e}")
    try:
        async with AsyncSession(impersonate="chrome131", timeout=12) as cs:
            resp = await cs.get(fx_url, allow_redirects=True)
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code}")
            return _fxtwitter_to_result(resp.json(), tweet_id)
    except Exception as e:
        errors.append(f"fx_curl={e}")
    raise RuntimeError(f"X scraper failed ({'; '.join(errors)})")


async def _get_tweet_api(tweet_id: str) -> dict:
    result = await _get_tweet_result(tweet_id)
    legacy = result.get("legacy") or {}
    if not legacy:
        raise RuntimeError("tweet data not found")
    return legacy


def _pick_media_entities(tweet: dict) -> list:
    extended = tweet.get("extended_entities") or {}
    entities = tweet.get("entities") or {}
    if extended.get("media"):
        return extended["media"]
    if entities.get("media"):
        return entities["media"]
    return []


def _clean_tweet_caption(text: str) -> str:
    text = html.unescape((text or "").strip())
    if not text:
        return ""
    text = re.sub(r"https?://t\.co/\w+", "", text, flags=re.I)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _fallback_title(items: list) -> str:
    if len(items) == 1 and str(items[0].get("type") or "").strip().lower() == "video":
        return "X Video"
    return "X Media"


def _resolution_from_url(url: str) -> tuple[int, int]:
    m = RES_RE.search(url or "")
    if not m:
        return 0, 0
    try:
        return int(m.group(1)), int(m.group(2))
    except Exception:
        return 0, 0


def _best_video_variant(media: dict) -> dict | None:
    info = media.get("video_info") or {}
    variants = info.get("variants") or []
    mp4 = [v for v in variants if (v.get("content_type") or "") == "video/mp4" and v.get("url")]
    if not mp4:
        return None
    mp4.sort(key=lambda v: int(v.get("bitrate") or 0), reverse=True)
    return mp4[0]


def _tweet_is_sensitive(tweet: dict) -> bool:
    flags = [tweet.get("possibly_sensitive"), tweet.get("possibly_sensitive_editable")]
    for media in _pick_media_entities(tweet):
        features = media.get("features") or {}
        flags.append(media.get("ext_sensitive_media_warning"))
        if isinstance(features, dict):
            flags.append(features.get("sensitive_media_warning"))
    return is_adult_media(*flags)


def _parse_tweet_media(tweet: dict) -> dict:
    entities = _pick_media_entities(tweet)
    if not entities:
        raise RuntimeError("tweet has no media")
    items = []
    for media in entities:
        mtype = (media.get("type") or "").strip().lower()
        if mtype == "photo":
            url = (media.get("media_url_https") or "").strip()
            if url:
                items.append({"type": "photo", "url": url})
            continue
        if mtype in ("video", "animated_gif"):
            best = _best_video_variant(media)
            if best and best.get("url"):
                w, h = _resolution_from_url(best["url"])
                items.append({"type": "video", "url": best["url"], "bitrate": int(best.get("bitrate") or 0), "width": w, "height": h})
    if not items:
        raise RuntimeError("tweet has no downloadable media")
    caption = _clean_tweet_caption(tweet.get("full_text") or "")
    fallback = _fallback_title(items)
    title = caption or fallback
    sensitive = _tweet_is_sensitive(tweet)
    _dbg("tweet media parsed | count=%s types=%s caption=%s title=%s sensitive=%s", len(items), [x.get("type") for x in items], bool(caption), title, sensitive)
    return {"items": items, "caption": caption, "title": title, "sensitive": sensitive}



async def _probe_total_bytes(session, url: str, headers: dict | None = None) -> int:
    head_ok = False
    try:
        async with session.head(url, headers=headers, timeout=aiohttp.ClientTimeout(total=5), allow_redirects=True) as resp:
            head_ok = resp.status < 400
            total = int(resp.headers.get("Content-Length", 0) or 0)
            if total > 0:
                return total
    except Exception:
        return 0
    if not head_ok:
        return 0
    try:
        h = dict(headers or {})
        h["Range"] = "bytes=0-0"
        async with session.get(url, headers=h, timeout=aiohttp.ClientTimeout(total=5), allow_redirects=True) as resp:
            m = re.search(r"/(\d+)$", resp.headers.get("Content-Range", ""))
            if m:
                return int(m.group(1))
    except Exception:
        pass
    return 0


def _remove_quiet(path: str | None) -> None:
    if not path:
        return
    for p in (path, path + ".aria2"):
        try:
            if os.path.exists(p):
                os.remove(p)
        except OSError:
            pass


async def _aiohttp_download_with_progress(session, media_url: str, out_path: str, bot, chat_id, status_msg_id, title_text: str, headers: dict | None = None):
    try:
        async with session.get(media_url, headers=headers, timeout=aiohttp.ClientTimeout(total=600), allow_redirects=True) as r:
            if r.status >= 400:
                raise RuntimeError(f"Download failed: HTTP {r.status}")
            total = int(r.headers.get("Content-Length", 0) or 0)
            downloaded = 0
            stats = TransferStats(total)
            if total:
                check_media_size_limit(total, "X media")
            async with aiofiles.open(out_path, "wb") as f:
                async for chunk in r.content.iter_chunked(512 * 1024):
                    if not chunk:
                        continue
                    await f.write(chunk)
                    downloaded += len(chunk)
                    if downloaded > MAX_TG_SIZE:
                        raise FileSizeLimitExceeded("X media exceeds 2GB limit. Download canceled.")
                    stats.sample(downloaded)
                    await stats.emit(bot=bot, chat_id=chat_id, status_msg_id=status_msg_id, title=title_text, kind="X download", label=os.path.basename(out_path), log_interval=2.5, edit_interval=3.0)
            if downloaded <= 0:
                raise RuntimeError("Downloaded X media is empty")
            stats.log_done("X download", label=os.path.basename(out_path))
    except Exception:
        _remove_quiet(out_path)
        raise


async def _curl_download_with_progress(media_url: str, out_path: str, bot, chat_id, status_msg_id, title_text: str, headers: dict | None = None):
    try:
        async with AsyncSession(impersonate="chrome131", timeout=600) as cs:
            async with cs.stream("GET", media_url, headers=headers, allow_redirects=True) as r:
                if r.status_code >= 400:
                    raise RuntimeError(f"Download failed: HTTP {r.status_code}")
                total = int(r.headers.get("Content-Length", 0) or 0)
                downloaded = 0
                stats = TransferStats(total)
                if total:
                    check_media_size_limit(total, "X media")
                async with aiofiles.open(out_path, "wb") as f:
                    async for chunk in r.aiter_content(chunk_size=512 * 1024):
                        if not chunk:
                            continue
                        await f.write(chunk)
                        downloaded += len(chunk)
                        if downloaded > MAX_TG_SIZE:
                            raise FileSizeLimitExceeded("X media exceeds 2GB limit. Download canceled.")
                        stats.sample(downloaded)
                        await stats.emit(bot=bot, chat_id=chat_id, status_msg_id=status_msg_id, title=title_text, kind="X download", label=os.path.basename(out_path), log_interval=2.5, edit_interval=3.0)
                if downloaded <= 0:
                    raise RuntimeError("Downloaded X media is empty")
                stats.log_done("X download", label=os.path.basename(out_path))
    except Exception:
        _remove_quiet(out_path)
        raise


async def _download_one_media(session, item: dict, bot, chat_id, status_msg_id, idx: int, total: int) -> dict:
    media_type = str(item.get("type") or "").strip().lower()
    media_url = str(item.get("url") or "").strip()
    if not media_url:
        raise RuntimeError("media url kosong")
    ext = ".mp4" if media_type == "video" else ".jpg"
    title = "X Video" if media_type == "video" else "X Media"
    out_path = os.path.join(TMP_DIR, f"{uuid.uuid4().hex}_{sanitize_filename(title)}{ext}")
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36", "Referer": "https://x.com/"}
    title_text = f"Downloading {'X Video' if media_type == 'video' else 'X Media'}... ({idx}/{total})"
    try:
        if media_type == "photo":
            try:
                await _aiohttp_download_with_progress(session, media_url, out_path, bot, chat_id, status_msg_id, title_text, headers=headers)
            except FileSizeLimitExceeded:
                raise
            except Exception as e:
                log.warning("X photo aiohttp failed, trying curl_cffi | idx=%s url=%s err=%r", idx, media_url, e)
                await _curl_download_with_progress(media_url, out_path, bot, chat_id, status_msg_id, title_text, headers=headers)
        else:
            known_size = await _probe_total_bytes(session, media_url, headers=headers)
            if known_size:
                check_media_size_limit(known_size, "X media")
            used_aria2 = False
            if known_size == 0 or known_size >= _X_ARIA2_THRESHOLD:
                used_aria2 = await download_aria2(
                    media_url,
                    out_path,
                    headers=headers,
                    total_size=known_size,
                    kind="X download",
                    label=os.path.basename(out_path),
                    title=title_text,
                    bot=bot,
                    chat_id=chat_id,
                    status_msg_id=status_msg_id,
                    log_interval=2.5,
                    edit_interval=3.0,
                    timeout=600.0,
                )
            if not used_aria2:
                try:
                    await _aiohttp_download_with_progress(session, media_url, out_path, bot, chat_id, status_msg_id, title_text, headers=headers)
                except FileSizeLimitExceeded:
                    raise
                except Exception as e:
                    log.warning("X aiohttp failed, trying curl_cffi | idx=%s url=%s err=%r", idx, media_url, e)
                    await _curl_download_with_progress(media_url, out_path, bot, chat_id, status_msg_id, title_text, headers=headers)
    except asyncio.CancelledError:
        _remove_quiet(out_path)
        raise
    return {"type": media_type if media_type in {"video", "photo"} else "photo", "path": out_path, "url": media_url}


async def _download_x_items(parsed: dict, bot, chat_id, status_msg_id) -> dict:
    items = parsed.get("items") or []
    title = (parsed.get("title") or "").strip() or _fallback_title(items)
    os.makedirs(TMP_DIR, exist_ok=True)
    session = await get_http_session()
    total = len(items)
    if total == 1:
        downloaded = await _download_one_media(session, items[0], bot, chat_id, status_msg_id, 1, 1)
        return {"path": downloaded["path"], "title": title}
    sem = asyncio.Semaphore(4)
    downloaded_items: list[dict | None] = [None] * total

    async def _run_one(idx: int, item: dict):
        async with sem:
            downloaded_items[idx] = await _download_one_media(session, item, bot, chat_id, status_msg_id, idx + 1, total)

    tasks = [asyncio.create_task(_run_one(i, item)) for i, item in enumerate(items)]
    try:
        await asyncio.gather(*tasks)
    except Exception:
        for t in tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for d in downloaded_items:
            if isinstance(d, dict):
                _remove_quiet(d.get("path"))
        raise
    return {"items": [d for d in downloaded_items if d], "title": title}


async def twitter_scrape_download(raw_url: str, fmt_key: str, bot, chat_id, status_msg_id, format_id: str | None = None, has_audio: bool = False, metadata_ready: bool = False, user_id: int | None = None, chat_type: str = "", strict_adult: bool = False, prefetched: dict | None = None):
    del fmt_key, format_id, has_audio
    if not metadata_ready:
        await _safe_edit_status(bot, chat_id, status_msg_id, "<b>Scraping X media...</b>")
    text = (raw_url or "").strip()
    if isinstance(prefetched, dict) and prefetched.get("legacy"):
        tweet = prefetched["legacy"]
        tweet_id = str(prefetched.get("rest_id") or tweet.get("id_str") or "")
    else:
        if SHORT_RE.match(text):
            text = await _resolve_short_url(text)
        tweet_id = _extract_status_id(text)
        _dbg("scrape start | url=%s tweet_id=%s", text, tweet_id)
        if not tweet_id:
            raise RuntimeError("failed to extract x status id")
        tweet = await _get_tweet_api(tweet_id)
    parsed = _parse_tweet_media(tweet)
    if parsed.get("sensitive"):
        if strict_adult:
            allowed, reason = check_adult_access(int(user_id or 0), int(chat_id), chat_type or "private")
            if not allowed:
                log.info(
                    "X adult content blocked | url=%s user_id=%s chat_id=%s reason=%s",
                    text, user_id, chat_id, reason,
                )
                raise AdultContentNotAllowed("X post contains sensitive media", reason)
        else:
            _dbg("sensitive tweet but no owner context, skipping adult gate | tweet_id=%s", tweet_id)
    result = await _download_x_items(parsed, bot, chat_id, status_msg_id)
    _dbg("scrape success | result_type=%s", "album" if isinstance(result, dict) and result.get("items") else "single")
    return result


async def twitter_download(raw_url: str, fmt_key: str, bot, chat_id, status_msg_id, format_id: str | None = None, has_audio: bool = False, metadata_ready: bool = False, user_id: int | None = None, chat_type: str = "", strict_adult: bool = False):
    return await twitter_scrape_download(
        raw_url=raw_url,
        fmt_key=fmt_key,
        bot=bot,
        chat_id=chat_id,
        status_msg_id=status_msg_id,
        format_id=format_id,
        has_audio=has_audio,
        metadata_ready=metadata_ready,
        user_id=user_id,
        chat_type=chat_type,
        strict_adult=strict_adult,
    )