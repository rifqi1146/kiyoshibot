import asyncio
import logging
import os
import subprocess

from .constants import MAX_TG_SIZE
from .proc import resolve_aria2
from .progress import TransferStats
from .utils import FileSizeLimitExceeded
log = logging.getLogger(__name__)

DEFAULT_CONNS = int(os.getenv("ARIA2_CONNS", "16"))

_ARIA2_PATH: str | None = None


def _resolve_aria2() -> str | None:
    found = resolve_aria2()
    global _ARIA2_PATH
    if _ARIA2_PATH is None:
        _ARIA2_PATH = found or ""
        if found:
            log.info("aria2c resolved | path=%s", found)
        else:
            log.warning("aria2c not found; download will use streaming")
    return found

async def download_aria2(
    url: str,
    out_path: str,
    *,
    headers: dict | None = None,
    total_size: int = 0,
    conns: int = 0,
    kind: str = "Download",
    label: str = "",
    title: str = "",
    bot=None,
    chat_id=None,
    status_msg_id=None,
    notify: bool = True,
    log_interval: float = 2.5,
    edit_interval: float = 2.5,
    timeout: float = 0,
) -> bool:
    aria2 = _resolve_aria2()
    if not aria2:
        return False

    n = int(conns or DEFAULT_CONNS)
    n = max(1, min(n, 16))
    out_dir = os.path.dirname(os.path.abspath(out_path))
    out_name = os.path.basename(out_path)

    cmd = [
        aria2,
        "--dir", out_dir,
        "--out", out_name,
        "--file-allocation=none",
        "--allow-overwrite=true",
        "--auto-file-renaming=false",
        "--continue=true",
        f"--max-connection-per-server={n}",
        f"--split={n}",
        "--min-split-size=1M",
        "--summary-interval=0",
        "--download-result=hide",
        "--console-log-level=warn",
    ]
    for k, v in (headers or {}).items():
        if v:
            cmd.extend(["--header", f"{k}: {v}"])
    cmd.extend(["--", url])

    def _cleanup_partial() -> None:
        for p in (out_path, out_path + ".aria2"):
            try:
                if os.path.exists(p):
                    os.remove(p)
            except OSError:
                pass

    async def _run_once(conns: int) -> tuple[int, bytes, bool, bool]:
        c = list(cmd)
        for i, a in enumerate(c):
            if a.startswith("--max-connection-per-server="):
                c[i] = f"--max-connection-per-server={conns}"
            elif a.startswith("--split="):
                c[i] = f"--split={conns}"
        proc = await asyncio.to_thread(
            subprocess.Popen,
            c,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

        loop = asyncio.get_running_loop()
        started = loop.time()
        aborted = {"size_exceeded": False, "timed_out": False}

        async def _poll():
            while proc.returncode is None:
                if timeout and (loop.time() - started) > timeout:
                    aborted["timed_out"] = True
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    return
                if os.path.exists(out_path):
                    cur = os.path.getsize(out_path)
                    stats.sample(cur)
                    if cur > MAX_TG_SIZE:
                        aborted["size_exceeded"] = True
                        try:
                            proc.kill()
                        except Exception:
                            pass
                        return
                    if notify and status_msg_id:
                        await stats.emit(
                            bot=bot, chat_id=chat_id, status_msg_id=status_msg_id,
                            title=title or label,
                            kind=kind, label=label,
                            log_interval=log_interval, edit_interval=edit_interval,
                        )
                    if total_size > 0 and cur >= total_size:
                        return
                await asyncio.sleep(0.5)

        poll = asyncio.create_task(_poll())
        _, stderr_b = await asyncio.to_thread(proc.communicate)
        poll.cancel()
        try:
            await poll
        except asyncio.CancelledError:
            pass
        return (
            proc.returncode if proc.returncode is not None else -1,
            stderr_b or b"",
            aborted["size_exceeded"],
            aborted["timed_out"],
        )

    stats = TransferStats(total_size)

    rc, stderr_b, size_exceeded, timed_out = await _run_once(n)
    if size_exceeded:
        _cleanup_partial()
        raise FileSizeLimitExceeded("File exceeds 2GB limit. Download canceled.")
    if rc != 0 and rc < 0 and not timed_out and n > 4:
        log.info("aria2c crash (signal %s), retry koneksi=8 | url=%s", -rc, url[:80])
        _cleanup_partial()
        stats = TransferStats(total_size)
        rc, stderr_b, size_exceeded, timed_out = await _run_once(min(8, n))
        if size_exceeded:
            _cleanup_partial()
            raise FileSizeLimitExceeded("File exceeds 2GB limit. Download canceled.")

    if rc != 0 or timed_out or not os.path.exists(out_path) or os.path.getsize(out_path) <= 0:
        err = stderr_b.decode("utf-8", errors="ignore").strip()
        log.warning("aria2c failed, falling back to streaming | code=%s err=%s", rc, err[:200])
        _cleanup_partial()
        return False

    final = os.path.getsize(out_path)
    if final > MAX_TG_SIZE:
        _cleanup_partial()
        raise FileSizeLimitExceeded("File exceeds 2GB limit. Download canceled.")
    stats.sample(final)
    if notify and status_msg_id:
        await stats.emit(
            bot=bot, chat_id=chat_id, status_msg_id=status_msg_id,
            title=title or label, kind=kind, label=label,
            log_interval=log_interval, edit_interval=edit_interval,
        )
    stats.log_done(kind, label=label, size=final)
    return True
