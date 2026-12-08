import asyncio
import hashlib
import hmac
import logging
import random
import time
import uuid

import aiohttp

from utils.config import KIYOSHI_PAY_BASE_URL, KIYOSHI_PAY_KEY, KIYOSHI_PAY_WEBHOOK_SECRET

log = logging.getLogger(__name__)

API_PREFIX = "/v1"
CREATE_TIMEOUT = 25
CHECK_TIMEOUT = 15

MIN_AMOUNT = 1
MAX_AMOUNT = 100_000_000
DEFAULT_EXPIRES_MS = 300_000

RETRY_STATUSES = {429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 525, 526}
CREATE_ATTEMPTS = 4
CHECK_ATTEMPTS = 3
BASE_BACKOFF = 0.5

PAID_STATUS = "PAID"
PENDING_STATUS = "PENDING"
EXPIRED_STATUS = "EXPIRED"
CANCELLED_STATUS = "CANCELLED"

_STATUS_MAP = {
    "pending": PENDING_STATUS,
    "paid": PAID_STATUS,
    "settlement": PAID_STATUS,
    "success": PAID_STATUS,
    "expired": EXPIRED_STATUS,
    "cancelled": CANCELLED_STATUS,
    "canceled": CANCELLED_STATUS,
}


class KiyoshiPayError(RuntimeError):

    def __init__(self, message: str, *, status: int | None = None, data: dict | None = None):
        super().__init__(message)
        self.status = status
        self.data = data or {}


def configured() -> bool:
    return bool(KIYOSHI_PAY_KEY)


def _api_key() -> str:
    if not KIYOSHI_PAY_KEY:
        raise KiyoshiPayError("KIYOSHI_PAY is not set.")
    return KIYOSHI_PAY_KEY


def normalize_status(raw) -> str:
    return _STATUS_MAP.get(str(raw or "").strip().lower(), PENDING_STATUS)


def _to_int(value) -> int:
    try:
        return int(float(value))
    except Exception:
        return 0


def _to_epoch_ms(value) -> float | None:
    try:
        ms = float(value)
    except Exception:
        return None
    if ms <= 0:
        return None
    return ms / 1000.0


def _headers(*, idempotency_key: str | None = None) -> dict:
    headers = {
        "X-API-Key": _api_key(),
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    return headers


def _error_message(body: dict, status: int) -> str:
    err = body.get("error")
    if isinstance(err, dict):
        code = str(err.get("code") or "").strip()
        message = str(err.get("message") or "").strip()
        if code and message:
            return f"{message} ({code})"
        return message or code or f"Kiyoshi Pay error HTTP {status}"
    if isinstance(err, str) and err.strip():
        return err.strip()
    return f"Kiyoshi Pay error HTTP {status}"


async def _request(
    method: str,
    path: str,
    *,
    payload: dict | None = None,
    idempotency_key: str | None = None,
    timeout: int = CHECK_TIMEOUT,
    attempts: int = CHECK_ATTEMPTS,
) -> dict:
    url = f"{KIYOSHI_PAY_BASE_URL}{API_PREFIX}{path}"
    last_err: Exception | None = None

    for attempt in range(1, attempts + 1):
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
                async with session.request(
                    method, url, json=payload, headers=_headers(idempotency_key=idempotency_key)
                ) as resp:
                    status = resp.status
                    text = await resp.text()

                    if status in RETRY_STATUSES:
                        last_err = KiyoshiPayError(
                            f"Payment gateway unavailable (HTTP {status}).", status=status
                        )
                        if attempt < attempts:
                            delay = BASE_BACKOFF * (1.7 ** (attempt - 1)) + random.uniform(0.1, 0.4)
                            log.info(
                                "Kiyoshi Pay HTTP %s, retrying (%d/%d) in %.2fs | path=%s",
                                status, attempt, attempts, delay, path,
                            )
                            await asyncio.sleep(delay)
                            continue
                        raise last_err

                    try:
                        body = await resp.json(content_type=None)
                    except Exception:
                        raise KiyoshiPayError(
                            f"Unexpected payment gateway response (HTTP {status}): {text[:200]}",
                            status=status,
                        )

                    if not isinstance(body, dict):
                        raise KiyoshiPayError(
                            f"Unexpected payment gateway payload (HTTP {status}).", status=status
                        )

                    if status >= 400:
                        raise KiyoshiPayError(_error_message(body, status), status=status, data=body)

                    return body
        except KiyoshiPayError:
            raise
        except Exception as e:
            last_err = KiyoshiPayError(f"Payment gateway network error: {e}")
            if attempt < attempts:
                delay = BASE_BACKOFF * (1.7 ** (attempt - 1)) + random.uniform(0.1, 0.4)
                log.info("Kiyoshi Pay network error (%s), retrying (%d/%d) in %.2fs", e, attempt, attempts, delay)
                await asyncio.sleep(delay)
                continue
            raise last_err

    raise last_err or KiyoshiPayError("Payment gateway request failed after retries.")


def _payment_fields(payment: dict) -> dict:
    payment_id = str(payment.get("id") or "").strip()
    trx_id = str(payment.get("trxId") or "").strip() or payment_id
    if not payment_id:
        raise KiyoshiPayError("Payment gateway did not return a payment id.", data=payment)

    unique_amount = _to_int(payment.get("uniqueAmount"))
    base_amount = _to_int(payment.get("baseAmount"))
    charged = unique_amount or base_amount
    raw_fee = payment.get("feeAmount")
    fee_amount = _to_int(raw_fee) if raw_fee is not None else max(0, charged - base_amount)
    checkout_url = str(payment.get("checkoutUrl") or "").strip() or None
    created_at = _to_epoch_ms(payment.get("createdAt")) or time.time()

    return {
        "trx_id": trx_id,
        "qris_id": payment_id,
        "payment_id": payment_id,
        "base_amount": base_amount,
        "fee_amount": fee_amount,
        "unique_offset": _to_int(payment.get("uniqueOffset")),
        "amount": charged,
        "status": normalize_status(payment.get("status")),
        "created_at": created_at,
        "expires_at": _to_epoch_ms(payment.get("expiresAt")),
        "qris_string": str(payment.get("qrString") or "").strip() or None,
        "qr_url": checkout_url,
        "payment_url": checkout_url,
        "transaction": payment.get("transaction"),
    }


async def create_qris(
    amount: int,
    *,
    username: str = "customer",
    expires_in_ms: int = DEFAULT_EXPIRES_MS,
) -> dict:
    try:
        amount = int(amount)
    except Exception:
        raise KiyoshiPayError("Invalid amount.")
    if not (MIN_AMOUNT <= amount <= MAX_AMOUNT):
        raise KiyoshiPayError(f"Amount must be between {MIN_AMOUNT} and {MAX_AMOUNT}.")

    expires_in_ms = max(10_000, min(int(expires_in_ms), 86_400_000))
    payload = {"amount": amount, "expiresInMs": expires_in_ms}
    body = await _request(
        "POST",
        "/payments",
        payload=payload,
        idempotency_key=f"idk_{uuid.uuid4().hex}",
        timeout=CREATE_TIMEOUT,
        attempts=CREATE_ATTEMPTS,
    )
    payment = body.get("payment")
    if not isinstance(payment, dict):
        raise KiyoshiPayError("Payment gateway did not return a payment object.", data=body)

    data = _payment_fields(payment)
    data["idempotency_key"] = body.get("idempotencyKey")
    data["customer"] = str(username)[:64] or "customer"
    log.info(
        "Kiyoshi Pay invoice created | payment=%s trx=%s amount=%s base=%s fee=%s user=%s",
        data["payment_id"], data["trx_id"], data["amount"], data["base_amount"], data["fee_amount"], data["customer"],
    )
    return data


async def fetch_payment(identifier: str) -> dict:
    identifier = str(identifier or "").strip()
    if not identifier:
        raise KiyoshiPayError("fetch_payment needs an identifier.")
    return await _request("GET", f"/payments/{identifier}")

async def check_payment(
    trx_id: str | None = None,
    qris_id: str | None = None,
    *,
    attempts: int = CHECK_ATTEMPTS,
) -> dict:
    identifier = (trx_id or qris_id or "").strip()
    if not identifier:
        raise KiyoshiPayError("check_payment needs trx_id.")

    body = await _request("GET", f"/payments/{identifier}", attempts=attempts)
    payment = body.get("payment")
    if not isinstance(payment, dict):
        raise KiyoshiPayError("Payment gateway did not return a payment object.", data=body)

    data = _payment_fields(payment)
    return {
        "paid": data["status"] == PAID_STATUS,
        "status": data["status"],
        "raw_status": str(payment.get("status") or "").lower(),
        "trx_id": data["trx_id"],
        "qris_id": data["qris_id"],
        "base_amount": data["base_amount"],
        "fee_amount": data["fee_amount"],
        "amount": data["amount"],
        "created_at": data["created_at"],
        "channel": "QRIS",
        "transaction": payment.get("transaction"),
    }


async def cancel_payment(identifier: str) -> dict:
    identifier = str(identifier or "").strip()
    if not identifier:
        raise KiyoshiPayError("cancel_payment needs an identifier.")
    body = await _request("POST", f"/payments/{identifier}/cancel")
    payment = body.get("payment")
    return _payment_fields(payment) if isinstance(payment, dict) else {}


def verify_webhook(raw_body: bytes, signature_header: str | None, timestamp: str | None = None) -> bool:
    if not signature_header or not KIYOSHI_PAY_WEBHOOK_SECRET:
        return False
    raw = raw_body if isinstance(raw_body, (bytes, bytearray)) else str(raw_body).encode("utf-8")
    message = f"{timestamp or ''}.".encode("utf-8") + bytes(raw)
    expected = hmac.new(
        KIYOSHI_PAY_WEBHOOK_SECRET.encode("utf-8"), message, hashlib.sha256
    ).hexdigest()
    provided = str(signature_header).strip()
    if provided.startswith("v1="):
        provided = provided[3:]
    return hmac.compare_digest(expected, provided.lower())
