import os
import re

DATA_DIR = "data"
STALE_AGE_SEC = 3600
DEFAULT_INTERVAL_SEC = 6 * 60 * 60
NAME_RE = re.compile(r"[^A-Za-z0-9_]+")


def _san(text):
    return NAME_RE.sub("_", str(text)).strip("_") or "x"


def _https_url(raw):
    raw = (raw or "").strip()
    if raw.startswith("libsql://"):
        return "https://" + raw[len("libsql://"):]
    if raw.startswith("turso://"):
        return "https://" + raw[len("turso://"):]
    return raw.rstrip("/")


def settings():
    url = _https_url(os.getenv("LIBSQL_URL") or "")
    token = (os.getenv("LIBSQL_TOKEN") or "").strip()
    if not url or not token:
        return None
    return url, token


def namespace(explicit=None):
    if explicit:
        return _san(explicit)
    env_ns = (os.getenv("LIBSQL_NAMESPACE") or "").strip()
    if env_ns:
        return _san(env_ns)
    bot_id = (os.getenv("BOT_TOKEN") or "").split(":", 1)[0].strip()
    if bot_id.isdigit():
        return "bot" + bot_id
    return "default"


def enabled():
    if (os.getenv("LIBSQL_SYNC_ENABLED", "1") or "1").strip().lower() in ("0", "false", "no"):
        return False
    return settings() is not None


def interval_sec():
    try:
        return max(60, int(os.getenv("LIBSQL_SYNC_INTERVAL") or DEFAULT_INTERVAL_SEC))
    except Exception:
        return DEFAULT_INTERVAL_SEC


def meta_table(ns):
    return f"{_san(ns)}__libsql_sync_meta"


def slot_prefix(ns, slot, stem):
    return f"{_san(ns)}__{_san(slot)}__{_san(stem)}__"


def like_escape(text):
    return text.replace("\\", "\\\\").replace("_", "\\_").replace("%", "\\%")
