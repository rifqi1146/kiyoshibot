import asyncio
import logging
import os
import shutil
import time
import uuid
from urllib.parse import urlparse

from curl_cffi import requests as curl_requests
from handlers.dl.constants import MAX_TG_SIZE, TMP_DIR
from handlers.dl.progress import edit_status
from handlers.dl.utils import FileSizeLimitExceeded, TTLProbeCache, sanitize_filename

from . import extractor
from .constants import UA

log = logging.getLogger(__name__)

_PROBE_CACHE = TTLProbeCache(300.0)


def is_asiangirl_url(url: str) -> bool:
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host != "asiangirl.porn":
        return False
    path = (parsed.path or "").strip("/")
    parts = path.split("/")
    return len(parts) >= 2 and parts[0].lower() == "v" and bool(parts[1])


def probe_asiangirl(raw_url: str) -> dict:
    url = (raw_url or "").strip()
    cached = _PROBE_CACHE.get(url)
    if cached:
        return cached
    data = extractor.scrape_post(url)
    _PROBE_CACHE.set(url, data)
    return data


def _download_thumb(session: curl_requests.Session, thumb_url: str, out_path: str) -> str | None:
    if not thumb_url:
        return None
    try:
        r = session.get(thumb_url, timeout=15)
        if r.status_code == 200 and r.content and len(r.content) > 100:
            with open(out_path, "wb") as f:
                f.write(r.content)
            return out_path
    except Exception as e:
        log.debug("AsianGirlPorn thumb fetch failed | err=%r", e)
    return None


async def asiangirl_download(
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

    probe = await asyncio.to_thread(extractor.scrape_post, url)
    _PROBE_CACHE.set(url, probe)

    title = probe.get("title") or "AsianGirlPorn Video"
    stream_url = probe.get("stream_url") or ""
    if not stream_url:
        raise RuntimeError("Failed to get AsianGirlPorn stream link.")

    is_audio = fmt_key == "mp3"
    ext_name = "mp3" if is_audio else "mp4"
    out_path = os.path.join(TMP_DIR, f"{uuid.uuid4().hex[:10]}_{sanitize_filename(title, 80)}.{ext_name}")

    if not metadata_ready and status_msg_id:
        await edit_status(
            bot, chat_id, status_msg_id,
            "<b>Downloading AsianGirlPorn...</b>", label="AsianGirlPorn",
        )

    work_dir = os.path.join(TMP_DIR, f"asiangirl_{uuid.uuid4().hex[:8]}")
    os.makedirs(work_dir, exist_ok=True)
    tmp_out = os.path.join(work_dir, f"full.{ext_name}")

    session = curl_requests.Session(
        impersonate="chrome",
        headers={"User-Agent": UA, "Referer": url},
    )

    try:
        t0 = time.monotonic()
        info = await asyncio.to_thread(extractor.parse_hls, stream_url, session)
        log.info(
            "AsianGirlPorn HLS parsed | segs=%d duration=%ds",
            len(info["segments"]), info["duration"],
        )

        seg_files = await extractor.download_segments_aes(
            seg_urls=info["segments"],
            key=info["key"],
            iv=info["iv"],
            session=session,
            work_dir=work_dir,
            bot=bot,
            chat_id=chat_id,
            status_msg_id=status_msg_id,
            title_text=title,
        )

        await asyncio.to_thread(
            extractor.concat_segments, seg_files,
            os.path.join(work_dir, "joined.mp4"), work_dir,
        )

        if is_audio:
            await asyncio.to_thread(
                extractor.extract_audio,
                os.path.join(work_dir, "joined.mp4"), tmp_out, title,
            )
        else:
            shutil.move(os.path.join(work_dir, "joined.mp4"), tmp_out)

        size = os.path.getsize(tmp_out)
        if size > MAX_TG_SIZE:
            raise FileSizeLimitExceeded(
                f"File exceeds 2GB limit ({size / 1024 ** 3:.2f} GB). "
                "Download canceled."
            )

        shutil.move(tmp_out, out_path)
        log.info(
            "AsianGirlPorn done | title=%s size=%.1fMB elapsed=%.1fs",
            title, size / 1048576, time.monotonic() - t0,
        )

        thumb_path = None
        poster_url = probe.get("poster") or ""
        if poster_url:
            thumb_dest = os.path.join(TMP_DIR, f"{uuid.uuid4().hex[:10]}_thumb.jpg")
            thumb_path = await asyncio.to_thread(_download_thumb, session, poster_url, thumb_dest)

        result = {
            "path": out_path,
            "title": title,
            "remux_done": True,
        }
        if thumb_path:
            result["thumb"] = thumb_path
        if is_audio:
            result["artist"] = "AsianGirl.Porn"
        return result

    finally:
        try:
            session.close()
        except Exception:
            pass
        shutil.rmtree(work_dir, ignore_errors=True)
        if os.path.exists(tmp_out) and not os.path.exists(out_path):
            try:
                os.remove(tmp_out)
            except OSError:
                pass
