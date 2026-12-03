import asyncio
import logging
import os
import shutil
import uuid
from urllib.parse import urlparse

from handlers.dl.constants import TMP_DIR
from handlers.dl.progress import edit_status
from handlers.dl.utils import TTLProbeCache, extract_mp3_ffmpeg, sanitize_filename

from .constants import MOVIEBOX_HOSTS
from .extractor import download_video, fetch_detail, fetch_streams, parse_moviebox_url

log = logging.getLogger(__name__)

_PROBE_CACHE = TTLProbeCache(300.0)

def is_moviebox_url(url: str) -> bool:
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host not in tuple(h[4:] if h.startswith("www.") else h for h in MOVIEBOX_HOSTS):
        return False
    path = (parsed.path or "").strip("/")
    return path.startswith("movies/") or path.startswith("moviesDetail/")



def probe_moviebox(raw_url: str, season: int | None = None, episode: int | None = None) -> dict:
    url = (raw_url or "").strip()
    cached = _PROBE_CACHE.get(url)
    if cached:
        if (season is None or cached.get("season") == season) and (episode is None or cached.get("episode") == episode):
            return cached

    parsed = parse_moviebox_url(url)
    se = int(season) if season is not None else parsed["season"]
    ep = int(episode) if episode is not None else parsed["episode"]

    detail = fetch_detail(parsed["subject_id"] or parsed["slug"])
    if not detail:
        raise RuntimeError("MovieBox detail not found. Check the URL and try again.")

    is_tv = detail.get("is_tv", False)
    if is_tv and se == 0 and ep == 0:
        se, ep = 1, 1

    streams = fetch_streams(
        detail["subject_id"], se=se, ep=ep, slug=detail["slug"], is_tv=is_tv
    )
    if not streams:
        label = f" S{se}E{ep}" if is_tv else ""
        raise RuntimeError(f"No download variants found for {detail.get('title')}{label}.")

    variants = []
    for s in streams:
        res = s.get("resolution") or "480"
        try:
            h = int("".join(ch for ch in str(res) if ch.isdigit()) or "480")
        except ValueError:
            h = 480
        variants.append({
            "format_id": f"{h}p",
            "label": f"{h}p",
            "height": h,
            "width": 1920 if h >= 1080 else (1280 if h >= 720 else (854 if h >= 480 else 640)),
            "filesize": s.get("size") or 0,
            "total_size": s.get("size") or 0,
            "url": s.get("url"),
            "codec": s.get("codec") or "h264",
            "format": s.get("format") or "MP4",
            "ext": "mp4",
            "has_audio": True,
            "fps": "-",
        })

    dedup = {}
    for v in variants:
        prev = dedup.get(v["height"])
        if not prev or v["total_size"] > prev["total_size"]:
            dedup[v["height"]] = v
    clean = sorted(dedup.values(), key=lambda x: x["height"], reverse=True)

    title = detail.get("title") or "MovieBox Video"
    if is_tv:
        title = f"{title} S{se}E{ep}"

    probe = {
        "title": title,
        "raw_title": detail.get("title") or title,
        "subject_id": detail.get("subject_id"),
        "slug": detail.get("slug"),
        "is_tv": is_tv,
        "season": se,
        "episode": ep,
        "seasons": detail.get("seasons") or [],
        "thumbnail": detail.get("thumbnail") or "",
        "description": detail.get("description") or "",
        "genres": detail.get("genres") or "",
        "country": detail.get("country") or "",
        "rating": detail.get("rating") or "",
        "year": detail.get("year") or "",
        "duration": 0,
        "variants": clean,
        "res_list": clean,
    }
    _PROBE_CACHE.set(url, probe)
    return probe


async def moviebox_download(
    raw_url: str,
    fmt_key: str,
    bot,
    chat_id,
    status_msg_id,
    format_id: str | None = None,
    has_audio: bool = False,
    metadata_ready: bool = False,
    known_size: int = 0,
    season: int | None = None,
    episode: int | None = None,
):
    del has_audio, known_size
    url = (raw_url or "").strip()

    probe = _PROBE_CACHE.get(url)
    if not probe or (
        (season is not None and probe.get("season") != season)
        or (episode is not None and probe.get("episode") != episode)
    ):
        probe = await asyncio.to_thread(probe_moviebox, url, season, episode)
        _PROBE_CACHE.set(url, probe)
    title = probe.get("title") or "MovieBox Video"
    variants = probe.get("variants") or []
    chosen_fid = (format_id or "").strip().lower()

    target = next((v for v in variants if v["format_id"].lower() == chosen_fid), None)
    if not target and variants:
        target = variants[0]
    if not target:
        raise RuntimeError("Video format not found.")

    work_dir = os.path.join(TMP_DIR, f"mb_{uuid.uuid4().hex[:10]}")
    os.makedirs(work_dir, exist_ok=True)
    temp_video = os.path.join(work_dir, f"{uuid.uuid4().hex[:8]}.mp4")

    try:
        notify = bool(status_msg_id)
        if notify and not metadata_ready:
            await edit_status(
                bot, chat_id, status_msg_id,
                f"<b>Downloading {title}...</b>", label="MovieBox",
            )

        res = await download_video(
            url=url,
            format_id=target["format_id"],
            out_path=temp_video,
            bot=bot,
            chat_id=chat_id,
            status_msg_id=status_msg_id,
            title=title,
            season=probe.get("season"),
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
                "artist": "MovieBox",
            }

        out_video = os.path.join(TMP_DIR, f"{file_prefix}_{sanitize_filename(title, 80)}.mp4")
        shutil.move(final_path, out_video)
        height = target.get("height", 720)
        width = target.get("width") or (1280 if height >= 720 else 854)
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
