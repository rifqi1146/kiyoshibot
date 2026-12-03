import time

from .constants import _MANGA_CACHE_TTL, _MANGA_CACHE_MAX

_MANGA_CACHE: dict[tuple[int, str], tuple[float, object]] = {}


def _udata_key(context, suffix: str):
    uid = getattr(getattr(context, "effective_user", None), "id", None)
    if uid is None:
        uid = getattr(context, "_user_id", None)
    if uid is None:
        uid = 0
    return (int(uid), str(suffix))


def _udata_prune(now: float | None = None) -> None:
    if len(_MANGA_CACHE) <= _MANGA_CACHE_MAX:
        return
    now = time.time() if now is None else now
    for k in [k for k, v in _MANGA_CACHE.items() if now - v[0] > _MANGA_CACHE_TTL]:
        _MANGA_CACHE.pop(k, None)
    if len(_MANGA_CACHE) > _MANGA_CACHE_MAX:
        for k in list(_MANGA_CACHE)[: len(_MANGA_CACHE) - _MANGA_CACHE_MAX]:
            _MANGA_CACHE.pop(k, None)


def _udata_get(context, suffix: str, default=None):
    item = _MANGA_CACHE.get(_udata_key(context, suffix))
    if not item:
        return default
    if time.time() - item[0] > _MANGA_CACHE_TTL:
        _MANGA_CACHE.pop(_udata_key(context, suffix), None)
        return default
    return item[1]


def _udata_set(context, suffix: str, value) -> None:
    _MANGA_CACHE[_udata_key(context, suffix)] = (time.time(), value)
    _udata_prune()


def _udata_has(context, suffix: str) -> bool:
    return _udata_get(context, suffix) is not None


_MANGA_REPLY_TARGETS: dict[tuple[int, int], int] = {}


def set_reply_target(chat_id: int, message_id: int, reply_to_message_id: int | None):
    if chat_id is None or message_id is None or reply_to_message_id is None:
        return
    _MANGA_REPLY_TARGETS[(int(chat_id), int(message_id))] = int(reply_to_message_id)


def get_reply_target(chat_id: int, message_id: int):
    if chat_id is None or message_id is None:
        return None
    return _MANGA_REPLY_TARGETS.get((int(chat_id), int(message_id)))


def clear_reply_target(chat_id: int, message_id: int):
    if chat_id is None or message_id is None:
        return
    _MANGA_REPLY_TARGETS.pop((int(chat_id), int(message_id)), None)
