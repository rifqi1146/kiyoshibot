import asyncio
import logging
from dataclasses import dataclass, field

from database import caca_billing_db as bill
from utils.config import OWNER_ID

log = logging.getLogger(__name__)

ACCESS_OWNER = "owner"
ACCESS_FREEAI = "freeai"
ACCESS_CREDIT = "credit"
ACCESS_FREE_TIER = "free_tier"
ACCESS_DENIED = "denied"

@dataclass
class AiTurn:
    user_id: int
    access: str
    allowed: bool
    billed: bool = False
    reservation_id: str | None = None
    free_remaining: int | None = None
    free_date: str | None = None
    detail: dict = field(default_factory=dict)

    @property
    def denied(self) -> bool:
        return not self.allowed

def _resolve_static(user_id: int) -> str | None:
    if int(user_id) in OWNER_ID:
        return ACCESS_OWNER
    try:
        if bill.is_freeai_enabled():
            return ACCESS_FREEAI
    except Exception as e:
        log.warning("freeai check failed | err=%r", e)
    return None

def _reserve(user_id: int) -> str | None:
    if not bill.has_active_credit(user_id, min_credits=bill.MIN_CREDITS_TO_CHAT):
        return None
    return bill.reserve_credits(user_id, bill.RESERVE_AMOUNT)

async def begin_turn(user_id: int) -> AiTurn:
    uid = int(user_id)
    static = _resolve_static(uid)
    if static:
        return AiTurn(user_id=uid, access=static, allowed=True)

    reservation_id = await asyncio.to_thread(_reserve, uid)
    if reservation_id:
        return AiTurn(
            user_id=uid, access=ACCESS_CREDIT, allowed=True,
            billed=True, reservation_id=reservation_id,
        )

    usage = await asyncio.to_thread(bill.get_free_usage, uid)
    if usage["prompts_remaining"] > 0 and await asyncio.to_thread(bill.consume_free_prompt, uid):
        return AiTurn(
            user_id=uid, access=ACCESS_FREE_TIER, allowed=True,
            free_remaining=usage["prompts_remaining"] - 1,
            free_date=usage["usage_date"],
            detail=usage,
        )

    return AiTurn(
        user_id=uid, access=ACCESS_DENIED, allowed=False,
        free_remaining=0, detail=usage,
    )

def estimate_tokens(messages: list[dict]) -> int:
    chars = 0
    for item in messages or []:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if isinstance(content, str):
            chars += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    chars += len(part["text"])
    return max(1, chars // 4)


async def settle_turn(
    turn: AiTurn,
    *,
    chat_id: int,
    usage: dict,
    model: str,
    messages: list[dict] | None = None,
) -> int:
    if not turn.allowed:
        return 0
    prompt_tokens = int((usage or {}).get("prompt_tokens") or 0)
    completion_tokens = int((usage or {}).get("completion_tokens") or 0)
    if prompt_tokens <= 0 and completion_tokens <= 0:
        if not messages:
            return 0
        prompt_tokens = estimate_tokens(messages)
        log.warning("AI usage missing, using estimate | user_id=%s est_input=%s", turn.user_id, prompt_tokens)
    try:
        cost = await asyncio.to_thread(
            bill.settle_usage,
            user_id=turn.user_id,
            chat_id=chat_id,
            reservation_id=turn.reservation_id,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            model=model,
            is_billed=turn.billed,
        )
        log.info(
            "AI settled | user_id=%s access=%s billed=%s prompt=%s completion=%s cost=%s",
            turn.user_id, turn.access, turn.billed, prompt_tokens, completion_tokens, cost,
        )
        return cost
    except Exception as e:
        log.error("AI settle failed | user_id=%s err=%r", turn.user_id, e)
        if turn.reservation_id:
            await asyncio.to_thread(bill.release_reservation, turn.reservation_id)
        return 0

async def release_turn(turn: AiTurn | None) -> None:
    if not turn:
        return
    if turn.access == ACCESS_FREE_TIER:
        try:
            await asyncio.to_thread(bill.refund_free_prompt, turn.user_id, turn.free_date)
        except Exception as e:
            log.warning("Free prompt refund failed | user_id=%s err=%r", turn.user_id, e)
        return
    if not turn.reservation_id:
        return
    try:
        await asyncio.to_thread(bill.release_reservation, turn.reservation_id)
    except Exception as e:
        log.warning("AI reservation release failed | res=%s err=%r", turn.reservation_id, e)

def remaining_free_prompts(user_id: int) -> int:
    try:
        return bill.get_free_usage(user_id)["prompts_remaining"]
    except Exception as e:
        log.warning("Free prompt read failed | err=%r", e)
        return 0
