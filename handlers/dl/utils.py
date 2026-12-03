import asyncio
import ipaddress
import json
import os
import re
import socket
import subprocess
import time
import unicodedata
from urllib.parse import urlparse, urlsplit

from .constants import MAX_TG_SIZE


def progress_bar(percent: float, length: int = 10) -> str:
    try:
        p = max(0.0, min(100.0, float(percent)))
    except Exception:
        p = 0.0
    filled = int((p / 100.0) * length)
    empty = length - filled
    return f"[{'■' * filled}{'□' * empty}] {p:.1f}%"

def format_size(num: float) -> str:
    try:
        value = float(num or 0)
    except (TypeError, ValueError):
        value = 0.0
    if value <= 0:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"

def format_speed(bytes_per_sec: float) -> str:
    if not bytes_per_sec or bytes_per_sec <= 0:
        return "0 B/s"
    return f"{format_size(bytes_per_sec)}/s"

def format_eta(seconds: float) -> str:
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return "?"
    if total < 0:
        return "?"
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m {s}s"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"

def fix_surrogates(name: str) -> str:
    name = str(name or "")
    name = re.sub(
        "([\ud800-\udbff])([\udc00-\udfff])",
        lambda m: chr(0x10000 + ((ord(m.group(1)) - 0xD800) << 10) + (ord(m.group(2)) - 0xDC00)),
        name,
    )
    return re.sub("[\ud800-\udfff]", "", name)

def sanitize_filename(name: str, max_bytes: int = 120) -> str:
    name = str(name or "media")
    name = fix_surrogates(name)
    name = unicodedata.normalize("NFKC", name)
    name = fix_surrogates(name)
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name:
        name = "media"
    if len(name.encode("utf-8")) <= max_bytes:
        return name
    out = []
    used = 0
    for ch in name:
        b = ch.encode("utf-8")
        if used + len(b) > max_bytes:
            break
        out.append(ch)
        used += len(b)
    return ("".join(out).rstrip(" .") or "media")

def detect_media_type(path: str) -> str:
    ext = os.path.splitext(path.lower())[1]
    if ext in (".jpg", ".jpeg", ".png", ".webp"):
        return "photo"
    if ext in (".mp4", ".mkv", ".webm", ".mov", ".m4v"):
        return "video"
    return "unknown"

def normalize_url(text: str) -> str:
    text = (text or "").strip()
    text = text.replace("\u200b", "")
    text = text.split("\n")[0]
    return text

_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)

def extract_all_urls(text: str, limit: int = 8) -> list[str]:
    raw = (text or "").replace("\u200b", "")
    found: list[str] = []
    seen: set[str] = set()
    for m in _URL_RE.finditer(raw):
        u = m.group(0).rstrip(".,;:!?)]}\"'")
        if u and u not in seen:
            seen.add(u)
            found.append(u)
        if len(found) >= limit:
            break
    return found

def is_invalid_video(path: str) -> bool:
    try:
        p = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=duration,width,height",
                "-of", "json",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        info = json.loads(p.stdout)
        stream = info["streams"][0]

        duration = float(stream.get("duration", 0))
        width = int(stream.get("width", 0))
        height = int(stream.get("height", 0))

        return duration < 1.5 or width == 0 or height == 0
    except Exception:
        return True


class FileSizeLimitExceeded(RuntimeError):
    pass


class AdultContentNotAllowed(RuntimeError):
    def __init__(self, message: str, reason: str = ""):
        super().__init__(message)
        self.reason = reason

def is_media_content_type(content_type: str | None) -> bool:
    ct = (content_type or "").strip().lower().split(";")[0].strip()
    if not ct:
        return True
    return ct.startswith(("video/", "audio/", "image/", "application/octet-stream", "binary/octet-stream")) or ct in (
        "application/x-mpegurl",
        "application/vnd.apple.mpegurl",
    )


def host_from_url(url: str) -> str:
    try:
        return (urlparse((url or "").strip()).hostname or "").lower()
    except Exception:
        return ""


def host_matches_domain(host: str, domain: str) -> bool:
    host = (host or "").lower()
    domain = (domain or "").lower()
    if not host or not domain:
        return False
    if domain.endswith(".*"):
        base = domain[:-1]
        clean = host.split(":", 1)[0]
        if clean.startswith("www."):
            clean = clean[4:]
        return clean.startswith(base) and "." not in clean[len(base):]
    return host == domain or host.endswith("." + domain)


def _is_disallowed_ip(ip_obj) -> bool:
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    if mapped is not None and _is_disallowed_ip(mapped):
        return True
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_reserved
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
        or not ip_obj.is_global
    )


def validate_public_http_url(url: str) -> str:
    text = (url or "").strip()
    if not text or text.startswith("-"):
        raise ValueError("Invalid URL.")
    if any(ch.isspace() or ord(ch) < 32 for ch in text):
        raise ValueError("Invalid URL.")
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError as exc:
        raise ValueError("Malformed URL.") from exc
    del port
    if (parts.scheme or "").lower() not in ("http", "https"):
        raise ValueError("Only http/https URLs are supported.")
    host = (parts.hostname or "").strip().rstrip(".").lower()
    if not host:
        raise ValueError("URL has no host.")
    if host in ("localhost", "metadata.google.internal") or host.endswith((".localhost", ".local")):
        raise ValueError("Local or internal URLs are not allowed.")
    ip_str = host.split("%", 1)[0]
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        if _is_disallowed_ip(ip_obj):
            raise ValueError("Private or local IP addresses are not allowed.")
        return text
    try:
        packed = socket.inet_aton(ip_str)
    except OSError:
        packed = None
    if packed is not None:
        if _is_disallowed_ip(ipaddress.IPv4Address(packed)):
            raise ValueError("Private or local IP addresses are not allowed.")
    return text


def check_media_size_limit(size_bytes: int | float, label: str = "File") -> None:
    try:
        size = int(size_bytes or 0)
    except (TypeError, ValueError):
        size = 0
    if size > MAX_TG_SIZE:
        gb = size / (1024 * 1024 * 1024)
        raise FileSizeLimitExceeded(f"{label} exceeds 2GB limit ({gb:.2f} GB). Download canceled.")


class TTLProbeCache:
    __slots__ = ("ttl", "max_entries", "_data")

    def __init__(self, ttl: float = 300.0, max_entries: int = 512) -> None:
        self.ttl = float(ttl)
        self.max_entries = int(max_entries)
        self._data: dict[str, tuple[float, object]] = {}

    def prune(self, now: float | None = None) -> None:
        cur = time.monotonic() if now is None else now
        for k in [k for k, (ts, _) in self._data.items() if cur - ts > self.ttl]:
            self._data.pop(k, None)
        if self.max_entries > 0 and len(self._data) > self.max_entries:
            overflow = len(self._data) - self.max_entries
            oldest = sorted(self._data.items(), key=lambda kv: kv[1][0])[:overflow]
            for k, _ in oldest:
                self._data.pop(k, None)

    def get(self, key: str):
        k = (key or "").strip()
        if not k:
            return None
        item = self._data.get(k)
        if not item:
            return None
        ts, val = item
        if time.monotonic() - ts > self.ttl:
            self._data.pop(k, None)
            return None
        return val

    def set(self, key: str, value) -> None:
        k = (key or "").strip()
        if not k:
            return
        now = time.monotonic()
        self._data[k] = (now, value)
        self.prune(now)

    def pop(self, key: str) -> None:
        self._data.pop((key or "").strip(), None)


def extract_mp3_ffmpeg_sync(
    src_path: str,
    out_path: str,
    *,
    timeout: float = 600.0,
    metadata: dict[str, str] | None = None,
    error_msg: str = "Failed to extract MP3 audio from video.",
) -> str:
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-i", src_path,
        "-vn", "-acodec", "libmp3lame", "-q:a", "2",
    ]
    for k, v in (metadata or {}).items():
        if v:
            cmd.extend(["-metadata", f"{k}={v}"])
    cmd.append(out_path)
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        try:
            if os.path.exists(out_path):
                os.remove(out_path)
        except OSError:
            pass
        raise RuntimeError(f"ffmpeg timeout after {timeout}s") from exc
    if res.returncode != 0 or not os.path.exists(out_path) or os.path.getsize(out_path) <= 0:
        try:
            if os.path.exists(out_path):
                os.remove(out_path)
        except OSError:
            pass
        err = (res.stderr or "").strip()[-400:]
        raise RuntimeError(f"{error_msg} ({err})" if err else error_msg)
    return out_path


async def extract_mp3_ffmpeg(
    src_path: str,
    out_path: str,
    *,
    timeout: float = 600.0,
    error_msg: str = "Failed to extract MP3 audio from video.",
) -> str:
    from .proc import DEVNULL, PIPE, spawn_process

    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-i", src_path,
        "-vn", "-c:a", "libmp3lame", "-q:a", "2",
        out_path,
    ]
    proc = await spawn_process(*cmd, stdout=DEVNULL, stderr=PIPE)
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        proc.kill()
        await proc.wait()
        try:
            if os.path.exists(out_path):
                os.remove(out_path)
        except OSError:
            pass
        raise RuntimeError(f"ffmpeg timeout after {timeout}s") from exc
    if proc.returncode != 0 or not os.path.exists(out_path) or os.path.getsize(out_path) <= 0:
        try:
            if os.path.exists(out_path):
                os.remove(out_path)
        except OSError:
            pass
        err = (stderr or b"").decode("utf-8", errors="ignore").strip()[-400:]
        raise RuntimeError(f"{error_msg} ({err})" if err else error_msg)
    return out_path
