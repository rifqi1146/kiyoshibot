import os
import re
import time
import uuid
import shutil
import asyncio
import aiohttp
import aiofiles
import logging
import subprocess
from curl_cffi.requests import AsyncSession
from utils.http import get_http_session

from handlers.dl.constants import TMP_DIR, MAX_TG_SIZE
from handlers.dl.proc import spawn_process, DEVNULL, PIPE, resolve_aria2
from handlers.dl.utils import sanitize_filename, is_invalid_video, check_media_size_limit, is_media_content_type, FileSizeLimitExceeded
from handlers.dl.progress import TransferStats

from .constants import (
    USER_AGENT,
    NATIVE_IMPERSONATE,
    TIKTOK_PROGRESS,
    TIKTOK_PROGRESS_INTERVAL,
    TIKTOK_DOWNLOAD_ENGINE,
    TIKTOK_SMALL_FILE_BYTES,
    TIKTOK_AIOHTTP_CHUNK_SIZE,
    TIKTOK_ALBUM_CHUNK_SIZE,
    ARIA2C_TIMEOUT,
    AIOHTTP_DOWNLOAD_TIMEOUT,
    TIKTOK_SLIDESHOW_IMAGE_DURATION,
    TIKTOK_SLIDESHOW_LOOP_IMAGES,
    TIKTOK_SLIDESHOW_WIDTH,
    TIKTOK_SLIDESHOW_HEIGHT,
    TIKTOK_SLIDESHOW_FPS,
    TIKTOK_SLIDESHOW_TRANSITION,
    TIKTOK_SLIDESHOW_TRANSITION_DURATION,
    TIKTOK_SLIDESHOW_MIN_IMAGE_DURATION,
    TIKTOK_SLIDESHOW_SYNC_AUDIO,
)
from .utils import (
    _ttdbg,
    _safe_remove_file,
    _kill_process,
    _safe_edit_status,
    _cookie_header,
    _purge_tiktok_session_cookies,
    _prioritize_video_urls,
)

log = logging.getLogger(__name__)

async def _probe_total_bytes(session, url: str, headers: dict | None = None) -> int:
    try:
        async with session.head(url, headers=headers, timeout=aiohttp.ClientTimeout(total=20), allow_redirects=True) as resp:
            if is_media_content_type(resp.headers.get("Content-Type")):
                total = int(resp.headers.get("Content-Length", 0) or 0)
                if total > 0:
                    return total
            else:
                log.debug("TikTok HEAD size probe rejected non-media content-type | type=%s url=%s", resp.headers.get("Content-Type"), url[:160])
    except Exception as e:
        log.debug("TikTok HEAD size probe failed | err=%r", e)
    try:
        h = dict(headers or {})
        h["Range"] = "bytes=0-0"
        async with session.get(url, headers=h, timeout=aiohttp.ClientTimeout(total=20), allow_redirects=True) as resp:
            content_range = resp.headers.get("Content-Range", "")
            m = re.search(r"/(\d+)$", content_range)
            if m:
                return int(m.group(1))
            if resp.headers.get("Content-Length") and is_media_content_type(resp.headers.get("Content-Type")):
                return int(resp.headers.get("Content-Length", 0) or 0)
    except Exception as e:
        log.debug("TikTok Range size probe failed | err=%r", e)
    return 0


async def aria2c_download(session, media_url: str, out_path: str, bot, chat_id, status_msg_id, title_text: str, headers: dict | None = None, known_size: int = 0):
    aria2 = resolve_aria2()
    if not aria2:
        raise RuntimeError("aria2c not found in PATH")
    total = int(known_size or 0)
    if not total and TIKTOK_PROGRESS and status_msg_id:
        total = await _probe_total_bytes(session, media_url, headers=headers)
    if total:
        check_media_size_limit(total, "TikTok media")
    out_dir = os.path.dirname(out_path) or "."
    out_name = os.path.basename(out_path)

    cmd = [
        aria2, "--dir", out_dir, "--out", out_name, "--file-allocation=none", "--allow-overwrite=true",
        "--auto-file-renaming=false", "--continue=true",
        "--max-connection-per-server=16", "--split=16", "--min-split-size=1M",
        "--summary-interval=0", "--download-result=hide", "--console-log-level=warn",
    ]
    for k, v in (headers or {}).items():
        if v:
            cmd.extend(["--header", f"{k}: {v}"])
    cmd.extend(["--", media_url])
    proc = await spawn_process(*cmd, stdout=DEVNULL, stderr=PIPE)
    if not TIKTOK_PROGRESS:
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=ARIA2C_TIMEOUT)
        except asyncio.TimeoutError:
            await _kill_process(proc, "aria2c")
            raise RuntimeError(f"aria2c timeout after {ARIA2C_TIMEOUT}s")
        if proc.returncode != 0:
            err = stderr.decode(errors="ignore").strip() if stderr else ""
            raise RuntimeError(err or f"aria2c exited with code {proc.returncode}")
        return
    started = time.monotonic()
    stats = TransferStats(total, started=started)
    while proc.returncode is None:
        if time.monotonic() - started > ARIA2C_TIMEOUT:
            await _kill_process(proc, "aria2c")
            raise RuntimeError(f"aria2c timeout after {ARIA2C_TIMEOUT}s")
        await asyncio.sleep(0.7)
        if not os.path.exists(out_path):
            continue
        try:
            downloaded = os.path.getsize(out_path)
        except Exception as e:
            log.debug("TikTok aria2c size read failed | file=%s err=%r", out_path, e)
            continue
        if downloaded <= 0:
            continue
        if downloaded > MAX_TG_SIZE:
            await _kill_process(proc, "aria2c")
            raise FileSizeLimitExceeded("TikTok media exceeds 2GB limit. Download canceled.")
        stats.sample(downloaded)
        await stats.emit(bot=bot, chat_id=chat_id, status_msg_id=status_msg_id, title=title_text, kind="TikTok download", label=os.path.basename(out_path), log_interval=2.5, edit_interval=TIKTOK_PROGRESS_INTERVAL)
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        err = stderr.decode(errors="ignore").strip() if stderr else ""
        raise RuntimeError(err or f"aria2c exited with code {proc.returncode}")
    stats.log_done("TikTok download", label=os.path.basename(out_path))


async def aiohttp_download(session, media_url: str, out_path: str, bot, chat_id, status_msg_id, title_text: str, headers: dict | None = None):
    async with session.get(media_url, headers=headers, timeout=aiohttp.ClientTimeout(total=AIOHTTP_DOWNLOAD_TIMEOUT), allow_redirects=True) as r:
        if r.status >= 400:
            raise RuntimeError(f"Download failed: HTTP {r.status}")
        total = int(r.headers.get("Content-Length", 0) or 0)
        if total:
            check_media_size_limit(total, "TikTok media")
        downloaded = 0
        stats = TransferStats(total)
        chunk_size = max(64 * 1024, int(TIKTOK_AIOHTTP_CHUNK_SIZE or 256 * 1024))
        async with aiofiles.open(out_path, "wb") as f:
            async for chunk in r.content.iter_chunked(chunk_size):
                if not chunk:
                    continue
                await f.write(chunk)
                downloaded += len(chunk)
                if downloaded > MAX_TG_SIZE:
                    raise FileSizeLimitExceeded("TikTok media exceeds 2GB limit. Download canceled.")
                stats.sample(downloaded)
                await stats.emit(bot=bot, chat_id=chat_id, status_msg_id=status_msg_id, title=title_text, kind="TikTok download", label=os.path.basename(out_path), log_interval=2.5, edit_interval=TIKTOK_PROGRESS_INTERVAL)
        stats.log_done("TikTok download", label=os.path.basename(out_path))


async def _download_with_aria2_first(session, media_url: str, out_path: str, bot, chat_id, status_msg_id, title_text: str, headers: dict | None = None, known_size: int = 0):
    aria2_path = resolve_aria2()
    if aria2_path:
        try:
            log.info("TikTok download engine | engine=aria2c path=%s progress=%s", aria2_path, TIKTOK_PROGRESS)
            await aria2c_download(session, media_url, out_path, bot, chat_id, status_msg_id, title_text, headers=headers, known_size=known_size)
            return
        except FileSizeLimitExceeded:
            _safe_remove_file(out_path, "too large")
            raise
        except Exception as e:
            log.warning("TikTok aria2c failed, fallback aiohttp | err=%r", e)
            _safe_remove_file(out_path, "aria2c partial")
    else:
        log.warning("TikTok aria2c not found in PATH, using aiohttp")
    log.info("TikTok download engine | engine=aiohttp progress=%s", TIKTOK_PROGRESS)
    await aiohttp_download(session, media_url, out_path, bot, chat_id, status_msg_id, title_text, headers=headers)


async def _download_with_aiohttp_first(session, media_url: str, out_path: str, bot, chat_id, status_msg_id, title_text: str, headers: dict | None = None, known_size: int = 0):
    try:
        log.info("TikTok download engine | engine=aiohttp progress=%s chunk=%s", TIKTOK_PROGRESS, TIKTOK_AIOHTTP_CHUNK_SIZE)
        await aiohttp_download(session, media_url, out_path, bot, chat_id, status_msg_id, title_text, headers=headers)
        return
    except FileSizeLimitExceeded:
        _safe_remove_file(out_path, "too large")
        raise
    except Exception as e:
        log.warning("TikTok aiohttp failed, fallback aria2c | err=%r", e)
        _safe_remove_file(out_path, "aiohttp partial")
    aria2_path = resolve_aria2()
    if not aria2_path:
        raise RuntimeError("aiohttp failed and aria2c not found")
    log.info("TikTok download engine | engine=aria2c path=%s progress=%s", aria2_path, TIKTOK_PROGRESS)
    await aria2c_download(session, media_url, out_path, bot, chat_id, status_msg_id, title_text, headers=headers, known_size=known_size)


async def _download_with_best_engine(session, media_url: str, out_path: str, bot, chat_id, status_msg_id, title_text: str, headers: dict | None = None, known_size: int = 0):
    engine = TIKTOK_DOWNLOAD_ENGINE
    if engine in ("aria2", "aria2-first", "aria2c", "aria2c-first"):
        return await _download_with_aria2_first(session, media_url, out_path, bot, chat_id, status_msg_id, title_text, headers=headers, known_size=known_size)
    if engine == "aiohttp":
        return await _download_with_aiohttp_first(session, media_url, out_path, bot, chat_id, status_msg_id, title_text, headers=headers, known_size=known_size)
    if known_size and known_size >= TIKTOK_SMALL_FILE_BYTES:
        log.info("TikTok download engine | engine=auto->aria2c known_size=%s threshold=%s", known_size, TIKTOK_SMALL_FILE_BYTES)
        return await _download_with_aria2_first(session, media_url, out_path, bot, chat_id, status_msg_id, title_text, headers=headers, known_size=known_size)
    log.info("TikTok download engine | engine=auto->aiohttp known_size=%s threshold=%s", known_size, TIKTOK_SMALL_FILE_BYTES)
    return await _download_with_aiohttp_first(session, media_url, out_path, bot, chat_id, status_msg_id, title_text, headers=headers, known_size=known_size)


async def _download_direct_video(media: dict, bot, chat_id, status_msg_id) -> dict:
    os.makedirs(TMP_DIR, exist_ok=True)
    session = await get_http_session()
    _purge_tiktok_session_cookies(session)
    title = (media.get("title") or "TikTok Video").strip()
    video_urls = media.get("video_urls") or []
    if media.get("video_url") and media.get("video_url") not in video_urls:
        video_urls.insert(0, media.get("video_url"))
        video_urls = _prioritize_video_urls(video_urls)
    if not video_urls:
        raise RuntimeError("TikTok direct video URLs empty")
    base_headers = {
        "User-Agent": USER_AGENT,
        "Referer": media.get("final_url") or media.get("resolved_url") or "https://www.tiktok.com/",
        "Origin": "https://www.tiktok.com",
        "Accept": "video/webm,video/mp4,video/*,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Connection": "keep-alive",
    }
    last_err = None
    declared_sizes = media.get("video_sizes") or {}
    for idx, video_url in enumerate(video_urls, start=1):
        out_path = f"{TMP_DIR}/{uuid.uuid4().hex}_{sanitize_filename(title)}.mp4"
        known_size = int(declared_sizes.get(video_url) or 0)
        try:
            _ttdbg("direct video download try | index=%s total=%s url=%s", idx, len(video_urls), video_url[:180])
            await _download_with_best_engine(session, video_url, out_path, bot, chat_id, status_msg_id, "Downloading TikTok video...", headers=base_headers, known_size=known_size)
            if await asyncio.to_thread(is_invalid_video, out_path):
                _safe_remove_file(out_path, "invalid TikTok video")
                raise RuntimeError("Invalid video file from TikTok scraping")
            log.info("TikTok direct scraping success | type=video source=%s file=%s url_index=%s", media.get("source"), out_path, idx)
            return {
                "path": out_path,
                "title": title,
                "desc": media.get("desc") or "",
                "source": media.get("source") or "scraping",
                "kind": "video",
                "duration": media.get("duration") or 0,
                "width": media.get("width") or 0,
                "height": media.get("height") or 0,
                "validated": True,
            }
        except FileSizeLimitExceeded:
            _safe_remove_file(out_path, "too large")
            raise
        except Exception as e:
            last_err = e
            log.warning("TikTok direct URL failed | index=%s total=%s err=%r", idx, len(video_urls), e)
            _safe_remove_file(out_path, "failed direct video")
            continue
    raise RuntimeError(f"All TikTok direct video URLs failed: {last_err}")


async def _download_album_images(session, image_urls: list[str | list[str]], title: str, bot, chat_id, status_msg_id, headers: dict | None = None) -> list[dict]:
    normalized: list[list[str]] = []
    for entry in image_urls or []:
        if isinstance(entry, (list, tuple)):
            cands = [str(u).strip() for u in entry if str(u or "").strip()]
        else:
            u = str(entry or "").strip()
            cands = [u] if u else []
        if cands:
            normalized.append(cands)
    if not normalized:
        return []
    total = len(normalized)
    sem = asyncio.Semaphore(8)
    results = [None] * total
    chunk_size = max(64 * 1024, int(TIKTOK_ALBUM_CHUNK_SIZE or 256 * 1024))
    cf_session = None
    cf_lock = asyncio.Lock()

    async def _get_cf_session():
        nonlocal cf_session
        async with cf_lock:
            if cf_session is None:
                cf_session = AsyncSession(impersonate=NATIVE_IMPERSONATE, timeout=120)
            return cf_session

    async def one(idx: int, candidates: list[str]):
        slide_num = idx + 1
        safe_title = sanitize_filename(title or "TikTok Slideshow")
        out_path = f"{TMP_DIR}/{uuid.uuid4().hex}_{safe_title}_{slide_num}.jpg"
        async with sem:
            last_err = None
            try:
                for candidate_url in candidates:
                    try:
                        async with session.get(candidate_url, headers=headers, timeout=aiohttp.ClientTimeout(total=120), allow_redirects=True) as r:
                            if r.status >= 400:
                                raise RuntimeError(f"Image HTTP {r.status}")
                            written = 0
                            async with aiofiles.open(out_path, "wb") as f:
                                async for chunk in r.content.iter_chunked(chunk_size):
                                    if chunk:
                                        await f.write(chunk)
                                        written += len(chunk)
                            if written <= 0:
                                raise RuntimeError("Empty image response")
                        results[idx] = {"type": "photo", "path": out_path}
                        log.info("TikTok slideshow image saved | index=%s/%s file=%s", slide_num, total, out_path)
                        return
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        last_err = e
                        _safe_remove_file(out_path, "partial slideshow image")
                        log.debug("TikTok slideshow aiohttp candidate failed | index=%s/%s url=%s err=%r", slide_num, total, candidate_url[:140], e)

                for candidate_url in candidates:
                    try:
                        cs = await _get_cf_session()
                        async with cs.stream("GET", candidate_url, headers=headers, timeout=120, allow_redirects=True) as r:
                            if r.status_code >= 400:
                                raise RuntimeError(f"Image HTTP {r.status_code}")
                            written = 0
                            async with aiofiles.open(out_path, "wb") as f:
                                async for chunk in r.aiter_content(chunk_size=chunk_size):
                                    if chunk:
                                        await f.write(chunk)
                                        written += len(chunk)
                            if written <= 0:
                                raise RuntimeError("Empty image response")
                        results[idx] = {"type": "photo", "path": out_path}
                        log.info("TikTok slideshow image saved | index=%s/%s via=curl_cffi file=%s", slide_num, total, out_path)
                        return
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        last_err = e
                        _safe_remove_file(out_path, "partial slideshow image")
                        log.debug("TikTok slideshow curl_cffi candidate failed | index=%s/%s url=%s err=%r", slide_num, total, candidate_url[:140], e)

                log.warning("Failed to download slideshow image | index=%s/%s url=%s err=%r", slide_num, total, candidates[0], last_err)
                _safe_remove_file(out_path, "failed slideshow image")
                raise last_err or RuntimeError("Slideshow image download failed")
            except asyncio.CancelledError:
                _safe_remove_file(out_path, "cancelled slideshow image")
                raise

    tasks = [asyncio.create_task(one(i, cands)) for i, cands in enumerate(normalized)]
    try:
        await asyncio.gather(*tasks)
    except Exception:
        for t in tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for item in results:
            if isinstance(item, dict):
                _safe_remove_file(item.get("path"), "aborted slideshow image")
        raise
    finally:
        if cf_session is not None:
            try:
                await cf_session.close()
            except Exception:
                pass
    return [x for x in results if x]


async def _download_direct_album(media: dict, bot, chat_id, status_msg_id) -> dict:
    os.makedirs(TMP_DIR, exist_ok=True)
    session = await get_http_session()
    _purge_tiktok_session_cookies(session)
    title = (media.get("title") or "TikTok Slideshow").strip()
    image_urls = media.get("image_variants") or [u for u in (media.get("images") or []) if u]
    if not image_urls:
        raise RuntimeError("TikTok slideshow images not found")
    cookie_header = _cookie_header(media.get("cookies"))
    headers = {"User-Agent": USER_AGENT, "Referer": "https://www.tiktok.com/"}
    if cookie_header:
        headers["Cookie"] = cookie_header
    items = await _download_album_images(session, image_urls, title, bot, chat_id, status_msg_id, headers=headers)
    if not items:
        raise RuntimeError("TikTok slideshow download failed")
    log.info("TikTok direct scraping success | type=album source=%s items=%s", media.get("source"), len(items))
    return {"items": items, "title": title, "desc": media.get("desc") or "", "source": media.get("source") or "scraping", "kind": "album"}


async def _download_slideshow_audio(media: dict, bot, chat_id, status_msg_id) -> dict:
    os.makedirs(TMP_DIR, exist_ok=True)
    session = await get_http_session()
    _purge_tiktok_session_cookies(session)
    title = (media.get("title") or "TikTok Slideshow Audio").strip()
    urls = [u for u in (media.get("music_urls") or []) if u]
    if media.get("music_url") and media.get("music_url") not in urls:
        urls.insert(0, media.get("music_url"))
    if not urls:
        raise RuntimeError("TikTok slideshow audio not found")
    cookie_header = _cookie_header(media.get("cookies"))
    headers = {
        "User-Agent": USER_AGENT,
        "Referer": media.get("final_url") or media.get("resolved_url") or "https://www.tiktok.com/",
        "Accept": "audio/*,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if cookie_header:
        headers["Cookie"] = cookie_header
    last_err = None
    for idx, url in enumerate(urls, start=1):
        out_path = f"{TMP_DIR}/{uuid.uuid4().hex}_{sanitize_filename(title)}.m4a"
        try:
            async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=120), allow_redirects=True) as r:
                if r.status >= 400:
                    raise RuntimeError(f"Audio HTTP {r.status}")
                async with aiofiles.open(out_path, "wb") as f:
                    async for chunk in r.content.iter_chunked(max(64 * 1024, int(TIKTOK_AIOHTTP_CHUNK_SIZE or 256 * 1024))):
                        if chunk:
                            await f.write(chunk)
            if not os.path.exists(out_path) or os.path.getsize(out_path) <= 0:
                raise RuntimeError("Downloaded audio is empty")
            log.info("TikTok slideshow audio saved | source=%s index=%s file=%s", media.get("source"), idx, out_path)
            return {
                "path": out_path,
                "title": title,
                "desc": media.get("desc") or "",
                "source": media.get("source") or "scraping",
                "kind": "audio",
            }
        except Exception as e:
            last_err = e
            log.warning("TikTok slideshow audio URL failed | index=%s total=%s err=%r", idx, len(urls), e)
            _safe_remove_file(out_path, "failed slideshow audio")
    raise RuntimeError(f"All TikTok slideshow audio URLs failed: {last_err}")


def _ffprobe_duration(path: str) -> float:
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        if result.returncode == 0:
            return max(float((result.stdout or "0").strip() or 0), 0.0)
    except Exception as e:
        log.warning("Failed to probe slideshow audio duration | file=%s err=%r", path, e)
    return 0.0


def _render_slideshow_video(image_paths: list[str], audio_path: str | None, out_path: str):
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg not found")
    if not image_paths:
        raise RuntimeError("No slideshow images to render")

    audio_duration = _ffprobe_duration(audio_path) if audio_path else 0.0

    if len(image_paths) == 1:
        cmd = [
            "ffmpeg", "-y",
            "-loop", "1", "-framerate", str(TIKTOK_SLIDESHOW_FPS),
            "-i", image_paths[0]
        ]
        if audio_path:
            cmd.extend(["-i", audio_path])

        filter_str = (
            f"scale={TIKTOK_SLIDESHOW_WIDTH}:{TIKTOK_SLIDESHOW_HEIGHT}:force_original_aspect_ratio=decrease,"
            f"pad={TIKTOK_SLIDESHOW_WIDTH}:{TIKTOK_SLIDESHOW_HEIGHT}:(ow-iw)/2:(oh-ih)/2,"
            f"format=yuv420p,setsar=1"
        )

        cmd.extend([
            "-vf", filter_str,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-movflags", "+faststart"
        ])

        if audio_path:
            cmd.extend(["-c:a", "aac", "-b:a", "128k", "-shortest"])
        else:
            cmd.extend(["-t", "5"])

        cmd.append(out_path)

        result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=300)
        if result.returncode != 0:
            raise RuntimeError(f"ffmpeg single image render failed: {result.stderr}")
        return

    base_duration = max(float(TIKTOK_SLIDESHOW_IMAGE_DURATION), 0.3)
    transition_name = (TIKTOK_SLIDESHOW_TRANSITION or "slideleft").strip()

    render_paths = list(image_paths)

    if TIKTOK_SLIDESHOW_LOOP_IMAGES and audio_duration > 0:
        raw_transition = float(TIKTOK_SLIDESHOW_TRANSITION_DURATION)
        transition_probe = max(min(raw_transition, base_duration - 0.1), 0.1)
        step = max(base_duration - transition_probe, 0.1)
        loop_count = max(len(image_paths), int(audio_duration / step) + 2)
        render_paths = [image_paths[i % len(image_paths)] for i in range(loop_count)]
        per_image = base_duration
    elif TIKTOK_SLIDESHOW_SYNC_AUDIO and audio_duration > 0 and len(image_paths) > 0:
        per_image = max(audio_duration / len(image_paths), float(TIKTOK_SLIDESHOW_MIN_IMAGE_DURATION))
    else:
        per_image = base_duration

    transition = max(min(float(TIKTOK_SLIDESHOW_TRANSITION_DURATION), per_image - 0.1), 0.1)

    log.info(
        "TikTok slideshow timing | images=%s render_images=%s audio_duration=%.2fs per_image=%.2fs transition=%.2fs loop=%s sync_audio=%s",
        len(image_paths), len(render_paths), audio_duration, per_image, transition, TIKTOK_SLIDESHOW_LOOP_IMAGES, TIKTOK_SLIDESHOW_SYNC_AUDIO,
    )

    inputs = []
    filters = []
    video_labels = []

    for i, path in enumerate(render_paths):
        inputs.extend(["-loop", "1", "-t", f"{per_image:.3f}", "-i", path])
        filters.append(
            f"[{i}:v]"
            f"scale={TIKTOK_SLIDESHOW_WIDTH}:{TIKTOK_SLIDESHOW_HEIGHT}:force_original_aspect_ratio=decrease,"
            f"pad={TIKTOK_SLIDESHOW_WIDTH}:{TIKTOK_SLIDESHOW_HEIGHT}:(ow-iw)/2:(oh-ih)/2,"
            f"fps={TIKTOK_SLIDESHOW_FPS},format=yuv420p,setsar=1"
            f"[v{i}]"
        )
        video_labels.append(f"[v{i}]")

    audio_index = len(render_paths)
    if audio_path:
        inputs.extend(["-i", audio_path])

    if len(video_labels) == 1:
        filters.append(f"{video_labels[0]}copy[vout]")
    else:
        prev = video_labels[0]
        for i in range(1, len(video_labels)):
            out = "[vout]" if i == len(video_labels) - 1 else f"[vx{i}]"
            offset = i * (per_image - transition)
            filters.append(
                f"{prev}{video_labels[i]}"
                f"xfade=transition={transition_name}:duration={transition:.3f}:offset={offset:.3f}"
                f"{out}"
            )
            prev = out

    cmd = [
        "ffmpeg", "-y",
        *inputs,
        "-filter_complex", ";".join(filters),
        "-map", "[vout]",
    ]

    if audio_path:
        cmd.extend(["-map", f"{audio_index}:a:0"])

    cmd.extend([
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "23",
        "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
    ])

    if audio_path:
        cmd.extend(["-c:a", "aac", "-b:a", "128k", "-shortest"])

    cmd.append(out_path)

    result = subprocess.run(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        timeout=300,
    )

    if result.returncode != 0:
        raise RuntimeError((result.stderr or "ffmpeg slideshow render failed")[-1500:])

    if not os.path.exists(out_path) or os.path.getsize(out_path) <= 0:
        raise RuntimeError("Slideshow render output is empty")


async def _download_direct_slideshow_video(media: dict, bot, chat_id, status_msg_id) -> dict:
    os.makedirs(TMP_DIR, exist_ok=True)
    session = await get_http_session()
    _purge_tiktok_session_cookies(session)
    title = (media.get("title") or "TikTok Slideshow").strip()
    image_urls = media.get("image_variants") or [u for u in (media.get("images") or []) if u]
    if not image_urls:
        raise RuntimeError("TikTok slideshow images not found")
    cookie_header = _cookie_header(media.get("cookies"))
    headers = {"User-Agent": USER_AGENT, "Referer": media.get("final_url") or media.get("resolved_url") or "https://www.tiktok.com/"}
    if cookie_header:
        headers["Cookie"] = cookie_header
    await _safe_edit_status(bot, chat_id, status_msg_id, "<b>Downloading TikTok slideshow images...</b>", min_interval=0)
    items = await _download_album_images(session, image_urls, title, bot, chat_id, status_msg_id, headers=headers)
    image_paths = [item.get("path") for item in items if item.get("path")]
    audio_meta = None
    audio_path = None
    out_path = f"{TMP_DIR}/{uuid.uuid4().hex}_{sanitize_filename(title)}_slideshow.mp4"
    try:
        if media.get("music_url") or media.get("music_urls"):
            await _safe_edit_status(bot, chat_id, status_msg_id, "<b>Downloading TikTok slideshow audio...</b>", min_interval=0)
            audio_meta = await _download_slideshow_audio(media, bot, chat_id, status_msg_id)
            audio_path = audio_meta.get("path")
        await _safe_edit_status(bot, chat_id, status_msg_id, "<b>Converting slideshow to MP4...</b>", min_interval=0)
        await asyncio.to_thread(_render_slideshow_video, image_paths, audio_path, out_path)
        duration = int(round(await asyncio.to_thread(_ffprobe_duration, out_path)))
        log.info("TikTok slideshow rendered | source=%s images=%s audio=%s file=%s", media.get("source"), len(image_paths), bool(audio_path), out_path)
        return {
            "path": out_path,
            "title": title,
            "desc": media.get("desc") or "",
            "source": media.get("source") or "scraping",
            "kind": "video",
            "duration": duration,
            "width": TIKTOK_SLIDESHOW_WIDTH,
            "height": TIKTOK_SLIDESHOW_HEIGHT,
        }
    except Exception:
        _safe_remove_file(out_path, "failed slideshow video")
        raise
    finally:
        for path in image_paths:
            _safe_remove_file(path, "slideshow image")
        _safe_remove_file(audio_path, "slideshow audio")


def _render_live_clips(clip_paths: list[str], audio_path: str | None, out_path: str):
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg not found")
    if not clip_paths:
        raise RuntimeError("No live clips to render")

    if len(clip_paths) == 1:
        cmd = ["ffmpeg", "-y", "-i", clip_paths[0]]
        if audio_path:
            cmd.extend(["-i", audio_path])
        cmd.extend([
            "-vf",
            f"scale={TIKTOK_SLIDESHOW_WIDTH}:{TIKTOK_SLIDESHOW_HEIGHT}:force_original_aspect_ratio=decrease,"
            f"pad={TIKTOK_SLIDESHOW_WIDTH}:{TIKTOK_SLIDESHOW_HEIGHT}:(ow-iw)/2:(oh-ih)/2,"
            f"fps={TIKTOK_SLIDESHOW_FPS},format=yuv420p,setsar=1",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-movflags", "+faststart",
        ])
        if audio_path:
            cmd.extend(["-map", "0:v:0", "-map", "1:a:0", "-c:a", "aac", "-b:a", "128k", "-shortest"])
        cmd.append(out_path)
        result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=300)
        if result.returncode != 0:
            raise RuntimeError(f"ffmpeg live clip render failed: {result.stderr[-1500:]}")
        return

    inputs = []
    filters = []
    labels = []
    for i, path in enumerate(clip_paths):
        inputs.extend(["-i", path])
        filters.append(
            f"[{i}:v]"
            f"scale={TIKTOK_SLIDESHOW_WIDTH}:{TIKTOK_SLIDESHOW_HEIGHT}:force_original_aspect_ratio=decrease,"
            f"pad={TIKTOK_SLIDESHOW_WIDTH}:{TIKTOK_SLIDESHOW_HEIGHT}:(ow-iw)/2:(oh-ih)/2,"
            f"fps={TIKTOK_SLIDESHOW_FPS},format=yuv420p,setsar=1"
            f"[v{i}]"
        )
        labels.append(f"[v{i}]")

    audio_index = len(clip_paths)
    if audio_path:
        inputs.extend(["-i", audio_path])

    joined = "".join(labels) + f"concat=n={len(labels)}:v=1:a=0[vout]"
    filters.append(joined)

    cmd = [
        "ffmpeg", "-y",
        *inputs,
        "-filter_complex", ";".join(filters),
        "-map", "[vout]",
    ]
    if audio_path:
        cmd.extend(["-map", f"{audio_index}:a:0", "-c:a", "aac", "-b:a", "128k", "-shortest"])
    cmd.extend(["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-movflags", "+faststart", out_path])

    result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=600)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg live clip concat failed: {result.stderr[-1500:]}")

    if not os.path.exists(out_path) or os.path.getsize(out_path) <= 0:
        raise RuntimeError("Live clip render output is empty")


async def _download_live_clips(media: dict, live: dict, bot, chat_id, status_msg_id) -> dict:
    os.makedirs(TMP_DIR, exist_ok=True)
    session = await get_http_session()
    _purge_tiktok_session_cookies(session)
    title = (media.get("title") or "TikTok Live Photo").strip()
    headers = {"User-Agent": USER_AGENT, "Referer": "https://www.tiktok.com/"}

    await _safe_edit_status(bot, chat_id, status_msg_id, "<b>Downloading TikTok Live Photos...</b>", min_interval=0)
    clip_paths: list[str] = []
    audio_path = None
    out_path = f"{TMP_DIR}/{uuid.uuid4().hex}_{sanitize_filename(title)}_live.mp4"
    try:
        for idx, url in enumerate(live.get("clips") or [], start=1):
            clip_path = f"{TMP_DIR}/{uuid.uuid4().hex}_live{idx}.mp4"
            try:
                await _download_with_best_engine(
                    session, url, clip_path, bot, chat_id, status_msg_id,
                    f"Downloading TikTok Live Photo {idx}...", headers=headers,
                )
                if os.path.exists(clip_path) and os.path.getsize(clip_path) > 0:
                    clip_paths.append(clip_path)
            except Exception as e:
                log.warning("TikTok live clip failed | index=%s err=%r", idx, e)
                _safe_remove_file(clip_path, "failed live clip")
        if not clip_paths:
            raise RuntimeError("TikTok live clips download failed")

        music_url = (live.get("music") or "").strip()
        if music_url:
            audio_path = f"{TMP_DIR}/{uuid.uuid4().hex}_live_audio.m4a"
            try:
                await _download_with_best_engine(
                    session, music_url, audio_path, bot, chat_id, status_msg_id,
                    "Downloading TikTok live photo audio...", headers=headers,
                )
                if not os.path.exists(audio_path) or os.path.getsize(audio_path) <= 0:
                    _safe_remove_file(audio_path, "empty live audio")
                    audio_path = None
            except Exception as e:
                log.warning("TikTok live audio failed | err=%r", e)
                _safe_remove_file(audio_path, "failed live audio")
                audio_path = None

        await _safe_edit_status(bot, chat_id, status_msg_id, "<b>Rendering TikTok Live Photos...</b>", min_interval=0)
        await asyncio.to_thread(_render_live_clips, clip_paths, audio_path, out_path)
        duration = int(round(await asyncio.to_thread(_ffprobe_duration, out_path)))
        log.info(
            "TikTok live photos rendered | clips=%s audio=%s file=%s duration=%s",
            len(clip_paths), bool(audio_path), out_path, duration,
        )
        return {
            "path": out_path,
            "title": title,
            "desc": media.get("desc") or "",
            "source": media.get("source") or "scraping",
            "kind": "video",
            "duration": duration,
            "width": TIKTOK_SLIDESHOW_WIDTH,
            "height": TIKTOK_SLIDESHOW_HEIGHT,
        }
    except Exception:
        _safe_remove_file(out_path, "failed live render")
        raise
    finally:
        for path in clip_paths:
            _safe_remove_file(path, "live clip")
        _safe_remove_file(audio_path, "live audio")


async def _live_clips_for(media: dict, slides: int) -> dict:
    probe_url = media.get("final_url") or media.get("target_url") or media.get("resolved_url") or ""
    aweme_id = str(media.get("aweme_id") or "").strip()
    if aweme_id and "/photo/" not in probe_url:
        probe_url = f"https://www.tiktok.com/@_/video/{aweme_id}"
    if not probe_url:
        return {}
    try:
        from .fallback import tikwm_live_clips

        return await tikwm_live_clips(probe_url, expected=slides)
    except Exception as e:
        log.debug("TikTok live clip probe failed | url=%s err=%r", probe_url, e)
        return {}


async def _download_tiktok_media(media: dict, bot, chat_id, status_msg_id, fmt_key="mp4"):
    kind = media.get("kind")
    images = media.get("images") or []

    if fmt_key == "mp3":
        if kind == "album":
            return await _download_slideshow_audio(media, bot, chat_id, status_msg_id)
        if kind != "video":
            raise RuntimeError("TikTok media does not contain audio")
        return await _download_direct_video(media, bot, chat_id, status_msg_id)

    if kind == "video":
        return await _download_direct_video(media, bot, chat_id, status_msg_id)

    if kind == "album":
        if fmt_key in ("video", "mp4") and len(images) > 1:
            return {"choice_required": "tiktok_slideshow", "media": media}

        wants_video = fmt_key in ("video", "mp4", "slideshow_video")
        if wants_video:
            live = await _live_clips_for(media, len(images))
            if live:
                try:
                    return await _download_live_clips(media, live, bot, chat_id, status_msg_id)
                except Exception as e:
                    log.warning("TikTok live photos failed, falling back to still render | err=%r", e)
            return await _download_direct_slideshow_video(media, bot, chat_id, status_msg_id)

        await _safe_edit_status(bot, chat_id, status_msg_id, "<b>Downloading TikTok slideshow...</b>", min_interval=0)
        return await _download_direct_album(media, bot, chat_id, status_msg_id)

    raise RuntimeError("Unsupported TikTok media type")
