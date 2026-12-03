import asyncio
import logging
import os
import re
import shutil
import uuid
from urllib.parse import urlparse

from curl_cffi import requests as curl_requests
from handlers.dl.constants import MAX_TG_SIZE, TMP_DIR
from handlers.dl.progress import edit_status
from handlers.dl.utils import FileSizeLimitExceeded, TTLProbeCache, extract_mp3_ffmpeg, sanitize_filename

from . import extractor
from .constants import THISVID_REFERER, UA

log = logging.getLogger(__name__)

_VARIANT_CACHE = TTLProbeCache(300.0)

_VIDEO_PATH_RE = re.compile(r"^/(?:videos|embed)/[A-Za-z0-9_-]+/?$")
_PLAYLIST_VIDEO_PATH_RE = re.compile(r"^/playlist/\d+/video/[A-Za-z0-9_-]+/?$")


def is_thisvid_url(url: str) -> bool:
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if not host or not any(host == h or host.endswith("." + h) for h in ("thisvid.com",)):
        return False
    path = parsed.path or ""
    return bool(_VIDEO_PATH_RE.match(path) or _PLAYLIST_VIDEO_PATH_RE.match(path))


def probe_thisvid(raw_url: str) -> dict:
    url = (raw_url or "").strip()
    cached = _VARIANT_CACHE.get(url)
    if cached:
        return cached
    data = extractor.scrape_post(url)
    _VARIANT_CACHE.set(url, data)
    return data


def _download_thumb(thumb_url: str, out_path: str) -> str | None:
    if not thumb_url:
        return None
    try:
        r = curl_requests.get(
            thumb_url,
            headers={"User-Agent": UA, "Referer": THISVID_REFERER},
            impersonate="chrome",
            timeout=10,
        )
        if r.status_code == 200 and r.content and len(r.content) > 100:
            with open(out_path, "wb") as f:
                f.write(r.content)
            return out_path
    except Exception as e:
        log.debug("ThisVid thumb fetch failed | err=%r", e)
    return None


async def thisvid_download(
    raw_url: str,
    fmt_key: str,
    bot,
    chat_id,
    status_msg_id,
    format_id: str | None = None,
    has_audio: bool = False,
    metadata_ready: bool = False,
    known_size: int = 0,
    user_id: int | None = None,
    chat_type: str = "",
    strict_adult: bool = False,
    engine: str | None = None,
):
    del has_audio, known_size, user_id, chat_type, strict_adult, engine
    url = (raw_url or "").strip()

    probe = _VARIANT_CACHE.get(url)
    if not probe:
        probe = await asyncio.to_thread(extractor.scrape_post, url)
        _VARIANT_CACHE.set(url, probe)

    title = probe.get("title") or "ThisVid Video"
    variants = probe.get("variants") or []

    chosen_fid = (format_id or "").strip().lower()
    target_var = next(
        (v for v in variants if v["format_id"].lower() == chosen_fid or str(v["height"]) == chosen_fid),
        None,
    )
    if not target_var and variants:
        target_var = variants[-1] if fmt_key == "mp3" else variants[0]
    if not target_var:
        raise RuntimeError("Video format not found.")

    declared_total = int(target_var.get("filesize") or 0)
    if declared_total > MAX_TG_SIZE:
        raise FileSizeLimitExceeded(
            f"File exceeds 2GB limit ({declared_total / 1024 ** 3:.2f} GB). Download canceled."
        )

    work_dir = os.path.join(TMP_DIR, f"tv_{uuid.uuid4().hex[:10]}")
    os.makedirs(work_dir, exist_ok=True)
    temp_video = os.path.join(work_dir, f"{uuid.uuid4().hex[:8]}.mp4")

    try:
        notify = bool(status_msg_id)
        if notify and not metadata_ready:
            await edit_status(
                bot,
                chat_id,
                status_msg_id,
                "<b>Downloading ThisVid...</b>",
                label="ThisVid",
            )

        res = await extractor.download_video(
            url=url,
            format_id=target_var["format_id"],
            out_path=temp_video,
            bot=bot,
            chat_id=chat_id,
            status_msg_id=status_msg_id,
            title=title,
            notify=notify,
        )

        final_path = res["path"]
        file_prefix = uuid.uuid4().hex[:10]

        if fmt_key == "mp3":
            mp3_path = os.path.join(TMP_DIR, f"{file_prefix}_{sanitize_filename(title, 80)}.mp3")
            await extract_mp3_ffmpeg(final_path, mp3_path)
            thumb_path = None
            raw_thumb = probe.get("thumbnail")
            if raw_thumb:
                thumb_dest = os.path.join(TMP_DIR, f"{uuid.uuid4().hex[:12]}_thumb.jpg")
                thumb_path = await asyncio.to_thread(_download_thumb, raw_thumb, thumb_dest)
            return {
                "path": mp3_path,
                "title": title,
                "duration": probe.get("duration") or 0,
                "thumb": thumb_path,
                "artist": "ThisVid",
            }

        out_video = os.path.join(TMP_DIR, f"{file_prefix}_{sanitize_filename(title, 80)}.mp4")
        shutil.move(final_path, out_video)
        height = int(target_var.get("height") or 0)
        width = 1920 if height >= 1080 else 1280 if height >= 720 else 854 if height >= 480 else 426
        thumb_path = None
        raw_thumb = probe.get("thumbnail")
        if raw_thumb:
            thumb_dest = os.path.join(TMP_DIR, f"{uuid.uuid4().hex[:12]}_thumb.jpg")
            thumb_path = await asyncio.to_thread(_download_thumb, raw_thumb, thumb_dest)
        return {
            "path": out_video,
            "title": title,
            "duration": probe.get("duration") or 0,
            "thumb": thumb_path,
            "width": width,
            "height": height,
        }
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
