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

_VARIANT_CACHE = TTLProbeCache(300.0)


def is_darknessporn_url(url: str) -> bool:
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host != "darknessporn.com":
        return False
    path = (parsed.path or "").strip("/")
    return bool(path and any(char.isdigit() for char in path.split("/")[0]))


def probe_darknessporn(raw_url: str) -> dict:
    url = (raw_url or "").strip()
    cached = _VARIANT_CACHE.get(url)
    if cached:
        return cached
    data = extractor.scrape_post(url)
    _VARIANT_CACHE.set(url, data)
    return data


async def darknessporn_download(
    raw_url: str,
    fmt_key: str,
    bot,
    chat_id,
    status_msg_id,
    format_id: str | None = None,
    has_audio: bool = False,
    metadata_ready: bool = False,
    known_size: int = 0,
):
    del has_audio, known_size
    url = (raw_url or "").strip()

    probe = _VARIANT_CACHE.get(url)
    if not probe:
        probe = await asyncio.to_thread(extractor.scrape_post, url)
        _VARIANT_CACHE.set(url, probe)

    title = probe.get("title") or "DarknessPorn Video"
    variants = probe.get("variants") or []

    chosen_fid = (format_id or "").strip().lower()
    target_var = next((v for v in variants if v["format_id"] == chosen_fid), None)
    if not target_var and variants:
        target_var = variants[0]
    if not target_var:
        raise RuntimeError("Video format not found.")

    work_dir = os.path.join(TMP_DIR, f"dp_{uuid.uuid4().hex[:10]}")
    os.makedirs(work_dir, exist_ok=True)
    temp_video = os.path.join(work_dir, f"{uuid.uuid4().hex[:8]}.mp4")

    try:
        notify = bool(status_msg_id)
        if notify and not metadata_ready:
            await edit_status(
                bot, chat_id, status_msg_id,
                "<b>Downloading DarknessPorn...</b>", label="DarknessPorn",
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
            return {
                "path": mp3_path,
                "title": title,
                "duration": probe.get("duration") or 0,
                "thumb": probe.get("thumbnail"),
                "artist": "DarknessPorn",
            }

        out_video = os.path.join(TMP_DIR, f"{file_prefix}_{sanitize_filename(title, 80)}.mp4")
        shutil.move(final_path, out_video)
        return {
            "path": out_video,
            "title": title,
            "duration": probe.get("duration") or 0,
            "thumb": probe.get("thumbnail"),
            "width": 1920 if target_var["height"] >= 1080 else (1280 if target_var["height"] >= 720 else 426),
            "height": target_var["height"],
        }
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
