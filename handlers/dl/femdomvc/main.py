import asyncio
import logging
import os
import shutil
import uuid
from urllib.parse import urlparse

from handlers.dl.constants import TMP_DIR
from handlers.dl.progress import edit_status
from handlers.dl.utils import TTLProbeCache, extract_mp3_ffmpeg, sanitize_filename

from . import extractor

log = logging.getLogger(__name__)

_POST_CACHE = TTLProbeCache(300.0)


def is_femdomvc_url(url: str) -> bool:
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host != "femdomvc.com":
        return False
    path = (parsed.path or "").strip("/")
    parts = path.split("/")
    return len(parts) >= 2 and parts[0].lower() == "video" and any(char.isdigit() for char in parts[1])


def probe_femdomvc(raw_url: str) -> dict:
    url = (raw_url or "").strip()
    cached = _POST_CACHE.get(url)
    if cached:
        return cached
    data = extractor.scrape_post(url)
    _POST_CACHE.set(url, data)
    return data


async def femdomvc_download(
    raw_url: str,
    fmt_key: str,
    bot,
    chat_id,
    status_msg_id,
    format_id: str | None = None,
    has_audio: bool = False,
    metadata_ready: bool = False,
    known_size: int = 0,
    engine: str | None = None,
):
    del format_id, has_audio, known_size, engine
    url = (raw_url or "").strip()

    probe = _POST_CACHE.get(url)
    if not probe:
        probe = await asyncio.to_thread(extractor.scrape_post, url)
        _POST_CACHE.set(url, probe)

    title = probe.get("title") or "FemdomVC Video"

    work_dir = os.path.join(TMP_DIR, f"fvc_{uuid.uuid4().hex[:10]}")
    os.makedirs(work_dir, exist_ok=True)
    temp_video = os.path.join(work_dir, f"{uuid.uuid4().hex[:8]}.mp4")

    try:
        notify = bool(status_msg_id)
        if notify and not metadata_ready:
            await edit_status(
                bot, chat_id, status_msg_id,
                "<b>Downloading FemdomVC...</b>", label="FemdomVC",
            )

        res = await extractor.download_video(
            url=url,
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
            await extract_mp3_ffmpeg(
                final_path,
                mp3_path,
                error_msg="Failed to extract MP3 audio from FemdomVC video.",
            )
            return {
                "path": mp3_path,
                "title": title,
                "duration": probe.get("duration") or 0,
                "thumb": probe.get("thumbnail"),
                "artist": "FemdomVC",
            }

        out_video = os.path.join(TMP_DIR, f"{file_prefix}_{sanitize_filename(title, 80)}.mp4")
        shutil.move(final_path, out_video)
        return {
            "path": out_video,
            "title": title,
            "duration": probe.get("duration") or 0,
            "thumb": probe.get("thumbnail"),
            "width": probe.get("width") or 1280,
            "height": probe.get("height") or 720,
        }
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
