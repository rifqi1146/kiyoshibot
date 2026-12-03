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
from .constants import DRAKORID_HOSTS

log = logging.getLogger(__name__)

_PROBE_CACHE = TTLProbeCache(300.0)

def is_drakorid_url(url: str) -> bool:
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host not in DRAKORID_HOSTS:
        return False
    path = (parsed.path or "").strip("/")
    return any(path.startswith(prefix) for prefix in ("nonton/", "download-streaming/", "watch-streaming/"))



def probe_drakorid(raw_url: str, episode: int | None = None) -> dict:
    url = (raw_url or "").strip()
    cached = _PROBE_CACHE.get(url)
    if cached and (episode is None or cached.get("episode") == episode):
        return cached

    post = extractor.scrape_post(url)
    ep = int(episode) if episode else post.get("episode", 1)
    variants = extractor.resolve_episode(post["slug"], ep)
    if not variants:
        raise RuntimeError(
            f"No video variants found for {post.get('title')} Episode {ep}."
        )

    title = f"{post.get('title')} Episode {ep}"
    res = {
        "title": title,
        "drama_title": post.get("title"),
        "slug": post.get("slug"),
        "episode": ep,
        "episodes": post.get("episodes") or [1],
        "total_episodes": post.get("episode_count") or 1,
        "thumbnail": post.get("poster") or "",
        "duration": 0,
        "variants": variants,
        "res_list": sorted(variants, key=lambda x: x["height"], reverse=True),
    }
    _PROBE_CACHE.set(url, res)
    return res


async def drakorid_download(
    raw_url: str,
    fmt_key: str,
    bot,
    chat_id,
    status_msg_id,
    format_id: str | None = None,
    has_audio: bool = False,
    metadata_ready: bool = False,
    known_size: int = 0,
    episode: int | None = None,
):
    del has_audio, known_size
    url = (raw_url or "").strip()

    probe = _PROBE_CACHE.get(url)
    if not probe or (episode is not None and probe.get("episode") != episode):
        probe = await asyncio.to_thread(probe_drakorid, url, episode=episode)
        _PROBE_CACHE.set(url, probe)
    title = probe.get("title") or "Drakor.id Video"
    variants = probe.get("variants") or []
    chosen_fid = (format_id or "").strip().lower()

    target_var = next((v for v in variants if v["format_id"].lower() == chosen_fid), None)
    if not target_var and variants:
        target_var = variants[0]
    if not target_var:
        raise RuntimeError("Video format not found.")

    work_dir = os.path.join(TMP_DIR, f"dk_{uuid.uuid4().hex[:10]}")
    os.makedirs(work_dir, exist_ok=True)
    temp_video = os.path.join(work_dir, f"{uuid.uuid4().hex[:8]}.mp4")

    try:
        notify = bool(status_msg_id)
        if notify and not metadata_ready:
            await edit_status(
                bot, chat_id, status_msg_id,
                f"<b>Downloading {title}...</b>", label="Drakor.id",
            )

        res = await extractor.download_video(
            url=url,
            format_id=target_var["format_id"],
            out_path=temp_video,
            bot=bot,
            chat_id=chat_id,
            status_msg_id=status_msg_id,
            title=title,
            episode=probe.get("episode"),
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
                "duration": 0,
                "thumb": probe.get("thumbnail"),
                "artist": "Drakor.id",
            }

        out_video = os.path.join(TMP_DIR, f"{file_prefix}_{sanitize_filename(title, 80)}.mp4")
        shutil.move(final_path, out_video)
        height = target_var.get("height", 720)
        width = 1280 if height >= 720 else (854 if height >= 480 else 640)
        return {
            "path": out_video,
            "title": title,
            "duration": 0,
            "thumb": probe.get("thumbnail"),
            "width": width,
            "height": height,
        }
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
