import asyncio
import html
import json
import logging
import os
import re
import subprocess
import uuid
from urllib.parse import urlparse, urlunparse

import aiofiles
from curl_cffi.requests import AsyncSession
from handlers.dl.adult_gate import check_adult_access
from handlers.dl.constants import MAX_TG_SIZE, TMP_DIR
from handlers.dl.proc import DEVNULL, PIPE, resolve_aria2, spawn_process
from handlers.dl.progress import TransferStats
from handlers.dl.utils import (
    AdultContentNotAllowed,
    FileSizeLimitExceeded,
    check_media_size_limit,
    host_from_url,
    host_matches_domain,
    sanitize_filename,
)
from handlers.dl.ytdlp import ytdlp_download
from PIL import Image

try:
    from handlers.dl.constants import BASE_DIR
except Exception:
    BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

log = logging.getLogger(__name__)

DEBUG_REDDIT = True
REDDIT_COOKIES_PATH = os.path.abspath(os.path.join(BASE_DIR, "..", "..", "data", "cookies.txt"))
_REDDIT_COOKIE_HEADER_CACHE = None
REDDIT_HOSTS = ("reddit.com", "redd.it")
SHORT_RE = re.compile(r"https?://(?:(?:www|old|new)\.)?reddit\.com/r/[^/]+/s/[A-Za-z0-9]+/?", re.I)
COMMENTS_RE = re.compile(r"https?://(?:(?:www|old|new)\.)?reddit\.com/r/[^/]+/comments/([a-z0-9]+)/[^/?#]*/?", re.I)
COMMENTS_ANY_RE = re.compile(r"https?://(?:(?:www|old|new)\.)?reddit\.com/(?:r/[^/]+/)?comments/([a-z0-9]+)/[^?#]*/?", re.I)
REDDIT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json,text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.reddit.com/",
}


def _dbg(msg: str, *args):
    if DEBUG_REDDIT:
        log.warning("RDDDBG | " + msg, *args)


def _clip(text: str, limit: int = 300) -> str:
    text = str(text or "").replace("\n", "\\n").replace("\r", "\\r")
    return text if len(text) <= limit else text[:limit] + "...<cut>"


def is_reddit_url(url: str) -> bool:
    host = host_from_url(url)
    return any(host_matches_domain(host, d) for d in REDDIT_HOSTS)


def _build_reddit_media_headers() -> dict:
    return {
        "User-Agent": REDDIT_HEADERS["User-Agent"],
        "Referer": "https://www.reddit.com/",
        "Accept": "image/jpeg,image/png,image/*;q=0.9,*/*;q=0.8",
    }


async def _safe_edit_status(bot, chat_id, status_msg_id, text: str):
    if not status_msg_id:
        return
    try:
        await bot.edit_message_text(chat_id=chat_id, message_id=status_msg_id, text=text, parse_mode="HTML", disable_web_page_preview=True)
    except Exception:
        pass


def _load_reddit_cookie_header(path: str) -> str:
    global _REDDIT_COOKIE_HEADER_CACHE
    if _REDDIT_COOKIE_HEADER_CACHE is not None:
        return _REDDIT_COOKIE_HEADER_CACHE
    if not path or not os.path.exists(path):
        _dbg("reddit cookie file not found | path=%s", path)
        _REDDIT_COOKIE_HEADER_CACHE = ""
        return _REDDIT_COOKIE_HEADER_CACHE
    pairs = []
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for raw in f:
                line = raw.strip()
                if not line:
                    continue
                if line.startswith("#HttpOnly_"):
                    line = line[len("#HttpOnly_"):]
                elif line.startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) >= 7:
                    domain = (parts[0] or "").strip().lower()
                    name = (parts[5] or "").strip()
                    value = (parts[6] or "").strip()
                    if not name or not value:
                        continue
                    if "reddit.com" not in domain:
                        continue
                    pairs.append(f"{name}={value}")
                    continue
        _REDDIT_COOKIE_HEADER_CACHE = "; ".join(pairs)
        _dbg("reddit cookie loaded | path=%s pairs=%s", path, len(pairs))
        return _REDDIT_COOKIE_HEADER_CACHE
    except Exception as e:
        _dbg("reddit cookie load failed | path=%s err=%r", path, e)
        _REDDIT_COOKIE_HEADER_CACHE = ""
        return _REDDIT_COOKIE_HEADER_CACHE


_REDDIT_HTTP: AsyncSession | None = None


async def _reddit_session() -> AsyncSession:
    global _REDDIT_HTTP
    if _REDDIT_HTTP is None:
        _REDDIT_HTTP = AsyncSession(impersonate="chrome")
    return _REDDIT_HTTP


async def _reddit_reset_http():
    global _REDDIT_HTTP
    old = _REDDIT_HTTP
    _REDDIT_HTTP = None
    if old is not None:
        try:
            await old.close()
        except Exception as e:
            log.debug("Reddit session close failed | err=%r", e)


close_reddit_session = _reddit_reset_http


async def _reddit_get(url: str, headers: dict, timeout: int = 30, allow_redirects: bool = True):
    session = await _reddit_session()
    return await session.get(url, headers=headers, timeout=timeout, allow_redirects=allow_redirects)


def _build_reddit_headers(referer: str | None = None) -> dict:
    headers = dict(REDDIT_HEADERS)
    if referer:
        headers["Referer"] = referer
    cookie = _load_reddit_cookie_header(REDDIT_COOKIES_PATH)
    if cookie:
        headers["Cookie"] = cookie
    return headers


def _inspect_image_dims(path: str):
    try:
        with Image.open(path) as img:
            _dbg("image dims | path=%s width=%s height=%s mode=%s format=%s", path, img.size[0], img.size[1], img.mode, img.format)
    except Exception as e:
        _dbg("image dims inspect failed | path=%s err=%r", path, e)


def _extract_post_id(url: str) -> str:
    text = (url or "").strip()
    m = COMMENTS_RE.search(text)
    if m:
        return (m.group(1) or "").strip()
    m = COMMENTS_ANY_RE.search(text)
    if m:
        return (m.group(1) or "").strip()
    return ""


async def _resolve_short_url(url: str) -> str:
    headers = _build_reddit_headers("https://www.reddit.com/")
    _dbg("short resolve start | url=%s cookie=%s", url, bool(headers.get("Cookie")))
    resp = await _reddit_get(url, headers, timeout=25, allow_redirects=True)
    _dbg("short resolve done | status=%s final=%s", resp.status_code, resp.url)
    return str(resp.url)


def _normalize_comments_url(url: str) -> str:
    p = urlparse((url or "").strip())
    scheme = p.scheme or "https"
    netloc = "www.reddit.com"
    path = p.path.rstrip("/")
    if not path:
        return ""
    if not path.endswith(".json"):
        path = path + "/.json"
    normalized = urlunparse((scheme, netloc, path, "", "raw_json=1", ""))
    _dbg("normalize comments url | before=%s after=%s", url, normalized)
    return normalized


async def _fetch_json_from_candidates(urls: list[str]) -> dict:
    headers = _build_reddit_headers("https://www.reddit.com/")
    last_err = None
    for url in urls:
        try:
            _dbg("json fetch start | url=%s cookie=%s", url, bool(headers.get("Cookie")))
            resp = await _reddit_get(url, headers, timeout=30, allow_redirects=True)
            text = resp.text
            _dbg("json fetch done | status=%s url=%s body_len=%s", resp.status_code, url, len(text))
            if resp.status_code != 200:
                last_err = RuntimeError(f"reddit http {resp.status_code}")
                continue
            data = json.loads(text)
            if isinstance(data, list) and data:
                return data
            last_err = RuntimeError("invalid reddit json payload")
        except Exception as e:
            _dbg("json fetch failed | url=%s err=%r", url, e)
            last_err = e
    if last_err:
        raise last_err
    raise RuntimeError("reddit json fetch failed")


def _html_unescape_url(url: str) -> str:
    return html.unescape((url or "").strip()).replace("&amp;", "&")


def _pick_post_data(payload: list) -> dict:
    if not isinstance(payload, list) or not payload:
        raise RuntimeError("invalid reddit payload")
    try:
        children = payload[0]["data"]["children"]
        if not children:
            raise RuntimeError("reddit post not found")
        post = children[0]["data"]
        if not isinstance(post, dict):
            raise RuntimeError("invalid reddit post data")
        return post
    except Exception as e:
        raise RuntimeError(f"failed parsing reddit post: {e}") from e


def _inspect_downloaded_file(path: str):
    try:
        size = os.path.getsize(path)
    except Exception as e:
        _dbg("file inspect size failed | path=%s err=%r", path, e)
        return
    try:
        with open(path, "rb") as f:
            sig = f.read(32)
        _dbg("file inspect | path=%s size=%s sig_hex=%s sig_text=%s", path, size, sig.hex(), repr(sig[:16]))
    except Exception as e:
        _dbg("file inspect read failed | path=%s err=%r", path, e)


def _safe_title(post: dict, items: list) -> str:
    title = html.unescape((post.get("title") or "").strip())
    if title:
        return title
    if len(items) == 1 and str(items[0].get("type") or "").strip().lower() == "video":
        return "Reddit Video"
    return "Reddit Media"


def _gallery_order(post: dict) -> list[str]:
    gallery = post.get("gallery_data") or {}
    out = []
    for item in gallery.get("items") or []:
        media_id = (item.get("media_id") or "").strip()
        if media_id:
            out.append(media_id)
    return out


def _parse_gallery_items(post: dict) -> list[dict]:
    media_meta = post.get("media_metadata") or {}
    if not isinstance(media_meta, dict) or not media_meta:
        return []
    order = _gallery_order(post)
    keys = order or list(media_meta.keys())
    items = []
    for key in keys:
        meta = media_meta.get(key) or {}
        kind = (meta.get("e") or "").strip()
        if kind == "Image":
            src = _html_unescape_url((((meta.get("s") or {}).get("u")) or ""))
            if src:
                items.append({"type": "photo", "url": src})
            continue
        if kind == "AnimatedImage":
            src = _html_unescape_url((((meta.get("s") or {}).get("mp4")) or ""))
            if src:
                items.append({"type": "video", "url": src})
            continue
    return items


def _parse_preview_image(post: dict) -> list[dict]:
    preview = post.get("preview") or {}
    images = preview.get("images") or []
    if not images:
        return []
    image = images[0] or {}
    src = _html_unescape_url((((image.get("source") or {}).get("url")) or ""))
    if src:
        return [{"type": "photo", "url": src}]
    return []


def _parse_preview_video(post: dict) -> list[dict]:
    preview = post.get("preview") or {}
    rv = preview.get("reddit_video_preview") or {}
    fallback = _html_unescape_url(rv.get("fallback_url") or "")
    if fallback:
        return [{"type": "video", "url": fallback}]
    images = preview.get("images") or []
    if not images:
        return []
    variants = (images[0] or {}).get("variants") or {}
    mp4 = ((variants.get("mp4") or {}).get("source") or {}).get("url") or ""
    mp4 = _html_unescape_url(mp4)
    if mp4:
        return [{"type": "video", "url": mp4}]
    gif = ((variants.get("gif") or {}).get("source") or {}).get("url") or ""
    gif = _html_unescape_url(gif)
    if gif:
        return [{"type": "video", "url": gif}]
    return []


def _parse_reddit_video(post: dict) -> list[dict]:
    media = post.get("media") or {}
    secure = post.get("secure_media") or {}
    rv = media.get("reddit_video") or secure.get("reddit_video") or {}
    hls = _html_unescape_url(rv.get("hls_url") or "")
    if hls:
        return [{"type": "video_hls", "url": hls}]
    fallback = _html_unescape_url(rv.get("fallback_url") or "")
    if fallback:
        return [{"type": "video", "url": fallback}]
    return []


def _parse_direct_url(post: dict) -> list[dict]:
    url = _html_unescape_url(post.get("url_overridden_by_dest") or post.get("url") or "")
    if not url:
        return []
    low = url.lower()
    if any(low.endswith(ext) for ext in (".jpg", ".jpeg", ".png", ".webp")):
        return [{"type": "photo", "url": url}]
    if any(low.endswith(ext) for ext in (".mp4", ".mov", ".webm", ".gif")):
        return [{"type": "video", "url": url}]
    return []


def _parse_reddit_post(post: dict) -> dict:
    items = []
    gallery_items = _parse_gallery_items(post)
    if gallery_items:
        items = gallery_items
    if not items:
        direct_video = _parse_reddit_video(post)
        if direct_video:
            items = direct_video
    if not items:
        preview_video = _parse_preview_video(post)
        if preview_video:
            items = preview_video
    if not items:
        direct_url = _parse_direct_url(post)
        if direct_url:
            items = direct_url
    if not items:
        preview_image = _parse_preview_image(post)
        if preview_image:
            items = preview_image
    if not items:
        raise RuntimeError("reddit post has no downloadable media")
    title = _safe_title(post, items)
    sensitive = bool(post.get("over_18"))
    _dbg("reddit parsed | title=%s count=%s types=%s sensitive=%s", _clip(title, 120), len(items), [x.get("type") for x in items], sensitive)
    return {"items": items, "title": title, "sensitive": sensitive}


async def _probe_total_bytes(url: str, headers: dict | None = None) -> int:
    total = 0
    try:
        resp = await _reddit_get(url, headers or {}, timeout=25, allow_redirects=True)
        total = int(resp.headers.get("Content-Length", 0) or 0)
    except Exception:
        total = 0
    if total > 0:
        return total
    try:
        h = dict(headers or {})
        h["Range"] = "bytes=0-0"
        resp = await _reddit_get(url, h, timeout=25, allow_redirects=True)
        m = re.search(r"/(\d+)$", resp.headers.get("Content-Range", ""))
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return 0
async def _aria2c_download_with_progress(media_url: str, out_path: str, bot, chat_id, status_msg_id, title_text: str, headers: dict | None = None, timeout: float = 600.0):
    aria2 = resolve_aria2()
    if not aria2:
        raise RuntimeError("aria2c not found in PATH")
    total = await _probe_total_bytes(media_url, headers=headers)
    if total:
        check_media_size_limit(total, "Reddit media")
    out_dir = os.path.dirname(out_path) or "."
    out_name = os.path.basename(out_path)
    cmd = [
        aria2, "--dir", out_dir, "--out", out_name, "--file-allocation=none", "--allow-overwrite=true",
        "--auto-file-renaming=false", "--continue=true", "--max-connection-per-server=16", "--split=16",
        "--min-split-size=1M", "--summary-interval=0", "--download-result=hide", "--console-log-level=warn",
    ]
    for k, v in (headers or {}).items():
        if v:
            cmd.extend(["--header", f"{k}: {v}"])
    cmd.extend(["--", media_url])
    log.info("Reddit aria2c start | url=%s out=%s", media_url, out_path)
    log.debug("Reddit aria2c cmd | %s", " ".join(cmd))
    proc = await spawn_process(*cmd, stdout=DEVNULL, stderr=PIPE)
    loop = asyncio.get_running_loop()
    started = loop.time()
    stats = TransferStats(total)
    while proc.returncode is None:
        if timeout and (loop.time() - started) > timeout:
            proc.kill()
            await proc.wait()
            raise RuntimeError(f"aria2c timeout after {timeout}s")
        await asyncio.sleep(0.7)
        if not os.path.exists(out_path):
            continue
        try:
            downloaded = os.path.getsize(out_path)
        except Exception:
            continue
        if downloaded <= 0:
            continue
        if downloaded > MAX_TG_SIZE:
            proc.kill()
            await proc.wait()
            raise FileSizeLimitExceeded("Reddit media exceeds 2GB limit. Download canceled.")
        await stats.update(downloaded, bot, chat_id, status_msg_id, title_text, kind="Reddit download", label=os.path.basename(out_path), log_interval=2.5, edit_interval=3.0)
    _, stderr = await proc.communicate()
    stderr_text = stderr.decode(errors="ignore").strip() if stderr else ""
    if stderr_text:
        log.debug("Reddit aria2c stderr | %s", stderr_text)
    if proc.returncode != 0:
        raise RuntimeError(stderr_text or f"aria2c exited with code {proc.returncode}")
    stats.log_done("Reddit download", label=os.path.basename(out_path), size=os.path.getsize(out_path))
    log.info("Reddit aria2c success | out=%s", out_path)
async def _stream_download_with_progress(media_url: str, out_path: str, bot, chat_id, status_msg_id, title_text: str, headers: dict | None = None):
    session = await _reddit_session()
    resp = await session.get(media_url, headers=headers or {}, timeout=600, allow_redirects=True, stream=True)
    try:
        if resp.status_code >= 400:
            raise RuntimeError(f"Download failed: HTTP {resp.status_code}")
        total = int(resp.headers.get("Content-Length", 0) or 0)
        downloaded = 0
        stats = TransferStats(total)
        if total:
            check_media_size_limit(total, "Reddit media")
        async with aiofiles.open(out_path, "wb") as f:
            async for chunk in resp.aiter_content(chunk_size=512 * 1024):
                if not chunk:
                    continue
                await f.write(chunk)
                downloaded += len(chunk)
                if downloaded > MAX_TG_SIZE:
                    raise FileSizeLimitExceeded("Reddit media exceeds 2GB limit. Download canceled.")
                await stats.update(downloaded, bot, chat_id, status_msg_id, title_text, kind="Reddit download", label=os.path.basename(out_path), log_interval=2.5, edit_interval=3.0)
        stats.log_done("Reddit download", label=os.path.basename(out_path), size=downloaded)
    finally:
        try:
            await resp.aclose()
        except Exception:
            pass


def _guess_ext(media_type: str, url: str) -> str:
    low = (url or "").lower()
    if "video" in media_type:
        if ".mp4" in low:
            return ".mp4"
        if ".webm" in low:
            return ".webm"
        if ".mov" in low:
            return ".mov"
        if ".m3u8" in low:
            return ".mp4"
        return ".mp4"
    if ".png" in low:
        return ".png"
    if ".webp" in low:
        return ".webp"
    if ".jpeg" in low:
        return ".jpeg"
    return ".jpg"
def _fix_photo_for_telegram(path: str) -> str:
    fixed_path = os.path.splitext(path)[0] + "_tg.jpg"
    max_side = 1280
    min_side = 32
    max_ratio = 20
    try:
        with Image.open(path) as img:
            img = img.convert("RGB")
            w, h = img.size
            if w <= 0 or h <= 0:
                raise RuntimeError("invalid image size")
            ratio = max(w, h) / max(1, min(w, h))
            if ratio > max_ratio:
                if w > h:
                    h = max(min_side, int(w / max_ratio))
                else:
                    w = max(min_side, int(h / max_ratio))
                img = img.resize((w, h), Image.LANCZOS)
            if max(w, h) > max_side:
                if w >= h:
                    nh = max(min_side, int(h * max_side / w))
                    nw = max_side
                else:
                    nw = max(min_side, int(w * max_side / h))
                    nh = max_side
                img = img.resize((nw, nh), Image.LANCZOS)
            if min(img.size) < min_side:
                w, h = img.size
                if w < h:
                    nw = min_side
                    nh = max(min_side, int(h * (min_side / w)))
                else:
                    nh = min_side
                    nw = max(min_side, int(w * (min_side / h)))
                img = img.resize((nw, nh), Image.LANCZOS)
            img.save(fixed_path, format="JPEG", quality=92, optimize=True)
    except Exception:
        result = subprocess.run(
            ["ffmpeg", "-y", "-i", path, "-vf", "scale='min(1280,iw)':-2", "-frames:v", "1", "-q:v", "2", fixed_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
        )
        if result.returncode != 0 or not os.path.exists(fixed_path) or os.path.getsize(fixed_path) <= 0:
            try:
                if os.path.exists(fixed_path):
                    os.remove(fixed_path)
            except OSError:
                pass
            raise RuntimeError("failed to convert reddit image for telegram")
    if fixed_path != path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass
    return fixed_path


async def _download_one_media(item: dict, bot, chat_id, status_msg_id, idx: int, total: int) -> dict:
    media_type = str(item.get("type") or "").strip().lower()
    media_url = str(item.get("url") or "").strip()
    if not media_url:
        raise RuntimeError("media url kosong")
    ext = _guess_ext(media_type, media_url)
    title = "Reddit Video" if "video" in media_type else "Reddit Media"
    out_path = os.path.join(TMP_DIR, f"{uuid.uuid4().hex}_{sanitize_filename(title)}{ext}")
    headers = _build_reddit_media_headers()
    title_text = f"Downloading {'Reddit Video' if 'video' in media_type else 'Reddit Media'}... ({idx}/{total})"

    if media_type == "video_hls":
        ua = headers.get("User-Agent", "Mozilla/5.0")
        cmd = ["ffmpeg", "-y", "-user_agent", ua, "-i", media_url, "-c", "copy", "-bsf:a", "aac_adtstoasc", out_path]
        proc = await spawn_process(*cmd, stdout=DEVNULL, stderr=PIPE)
        loop = asyncio.get_running_loop()
        started = loop.time()
        while proc.returncode is None:
            if (loop.time() - started) > 600.0:
                proc.kill()
                await proc.wait()
                raise RuntimeError("FFmpeg HLS fallback timeout after 600s")
            await asyncio.sleep(1.5)
            await _safe_edit_status(bot, chat_id, status_msg_id, f"<b>{title_text}</b>\n\n<code>Stitching HLS Audio & Video streams directly...</code>")

        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"FFmpeg HLS fallback failed: {stderr.decode(errors='ignore')}")
    else:
        try:
            await _aria2c_download_with_progress(media_url, out_path, bot, chat_id, status_msg_id, title_text, headers=headers)
        except FileSizeLimitExceeded:
            if os.path.exists(out_path):
                try:
                    os.remove(out_path)
                except Exception:
                    pass
            raise
        except Exception as e:
            log.warning("Reddit aria2c failed, falling back to stream | idx=%s url=%s err=%r", idx, media_url, e)
            if os.path.exists(out_path):
                try:
                    os.remove(out_path)
                except Exception:
                    pass
            await _stream_download_with_progress(media_url, out_path, bot, chat_id, status_msg_id, title_text, headers=headers)
    if media_type == "photo":
        _inspect_downloaded_file(out_path)
        _inspect_image_dims(out_path)
        try:
            out_path = await asyncio.to_thread(_fix_photo_for_telegram, out_path)
            _inspect_image_dims(out_path)
        except Exception as e:
            log.warning("Reddit image normalize failed, re-downloading | path=%s err=%r", out_path, e)
            try:
                if os.path.exists(out_path):
                    os.remove(out_path)
            except Exception:
                pass
            await _stream_download_with_progress(media_url, out_path, bot, chat_id, status_msg_id, title_text, headers=headers)
            _inspect_downloaded_file(out_path)
            _inspect_image_dims(out_path)
            out_path = await asyncio.to_thread(_fix_photo_for_telegram, out_path)
            _inspect_image_dims(out_path)
    return {"type": media_type if media_type in {"video", "photo"} else "photo", "path": out_path, "url": media_url}


async def _download_reddit_items(parsed: dict, bot, chat_id, status_msg_id) -> dict:
    items = parsed.get("items") or []
    title = (parsed.get("title") or "").strip() or ("Reddit Video" if len(items) == 1 and str(items[0].get("type") or "").strip().lower() == "video" else "Reddit Media")
    downloaded_items = []
    total = len(items)
    for idx, item in enumerate(items, start=1):
        downloaded = await _download_one_media(item, bot, chat_id, status_msg_id, idx, total)
        downloaded_items.append(downloaded)
    if len(downloaded_items) == 1:
        return {"path": downloaded_items[0]["path"], "title": title}
    return {"items": downloaded_items, "title": title}


async def fetch_reddit_post(raw_url: str) -> dict:
    text = (raw_url or "").strip()
    host = (urlparse(text).hostname or "").lower()
    if SHORT_RE.match(text) or host == "redd.it":
        resolved = await _resolve_short_url(text)
        if resolved == text or not _extract_post_id(resolved):
            raise RuntimeError("failed to resolve reddit short url")
        text = resolved
    comments_url = _normalize_comments_url(text)
    if not comments_url:
        raise RuntimeError("failed to normalize reddit url")
    urls = [
        comments_url,
        comments_url.replace("www.reddit.com", "old.reddit.com"),
        comments_url.replace("www.reddit.com", "new.reddit.com"),
    ]
    payload = await _fetch_json_from_candidates(urls)
    return _pick_post_data(payload)


async def reddit_scrape_download(raw_url: str, fmt_key: str, bot, chat_id, status_msg_id, format_id: str | None = None, has_audio: bool = False, metadata_ready: bool = False, user_id: int | None = None, chat_type: str = "", strict_adult: bool = False, prefetched: dict | None = None):
    del fmt_key, format_id, has_audio
    if not metadata_ready:
        await _safe_edit_status(bot, chat_id, status_msg_id, "<b>Scraping Reddit media...</b>")
    text = (raw_url or "").strip()
    post = prefetched if isinstance(prefetched, dict) and prefetched else await fetch_reddit_post(text)
    parsed = _parse_reddit_post(post)
    if parsed.get("sensitive"):
        if strict_adult:
            allowed, reason = check_adult_access(int(user_id or 0), int(chat_id), chat_type or "private")
            if not allowed:
                log.info(
                    "Reddit adult content blocked | url=%s user_id=%s chat_id=%s reason=%s",
                    text, user_id, chat_id, reason,
                )
                raise AdultContentNotAllowed("Reddit post is marked NSFW (over_18)", reason)
        else:
            _dbg("reddit NSFW post but no owner context, skipping adult gate")
    result = await _download_reddit_items(parsed, bot, chat_id, status_msg_id)
    _dbg("reddit scrape success | result_type=%s", "album" if isinstance(result, dict) and result.get("items") else "single")
    return result


async def reddit_download(raw_url: str, fmt_key: str, bot, chat_id, status_msg_id, format_id: str | None = None, has_audio: bool = False, metadata_ready: bool = False, user_id: int | None = None, chat_type: str = "", strict_adult: bool = False):
    try:
        return await reddit_scrape_download(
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
    except Exception as e:
        if isinstance(e, (FileSizeLimitExceeded, AdultContentNotAllowed)):
            raise
        log.exception("Reddit scraping failed, fallback to yt-dlp | url=%s err=%r", raw_url, e)
        await _safe_edit_status(bot, chat_id, status_msg_id, "<b>Reddit scraping failed</b>\n\n<i>Fallback to yt-dlp...</i>")
        return await ytdlp_download(raw_url, fmt_key, bot, chat_id, status_msg_id, format_id=format_id, has_audio=has_audio)