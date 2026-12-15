import logging
import os
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from database.db import db_session

log = logging.getLogger(__name__)

DB_PATH = "data/caca_billing.sqlite3"

RATE_CREDIT_PER_RUPIAH = int(os.getenv("CACA_CREDIT_PER_RUPIAH", "100"))
RATE_INPUT_TOKEN = int(os.getenv("CACA_CREDIT_PER_INPUT_TOKEN", "1"))
RATE_OUTPUT_TOKEN = int(os.getenv("CACA_CREDIT_PER_OUTPUT_TOKEN", "2"))

PRESET_PACKAGES: dict[int, dict[str, int]] = {
    3000: {"price": 3000, "base": 300000, "bonus": 0, "total": 300000, "days": 7},
    5000: {"price": 5000, "base": 500000, "bonus": 10000, "total": 510000, "days": 10},
    10000: {"price": 10000, "base": 1000000, "bonus": 50000, "total": 1050000, "days": 14},
    20000: {"price": 20000, "base": 2000000, "bonus": 120000, "total": 2120000, "days": 21},
    30000: {"price": 30000, "base": 3000000, "bonus": 300000, "total": 3300000, "days": 30},
}

CUSTOM_MIN_AMOUNT = 3000
CUSTOM_MAX_AMOUNT = 200000
ALLOWED_CUSTOM_DAYS = (7, 14, 21, 30)

RATE_KEYS = (
    "rate_credit_per_rupiah",
    "rate_input_token",
    "rate_output_token",
    "custom_min",
    "custom_max",
)
PACKAGE_KEYS = tuple(PRESET_PACKAGES)
PRICE_SETTING_KEYS = RATE_KEYS

_PRICING_CACHE: tuple[str, dict[str, int]] | None = None

MIN_CREDITS_TO_CHAT = int(os.getenv("CACA_MIN_CREDITS_TO_CHAT", "50"))
RESERVE_AMOUNT = int(os.getenv("CACA_RESERVE_AMOUNT", "2000"))
FREE_DAILY_CREDITS = int(os.getenv("AI_FREE_DAILY_CREDITS", "15000"))
WIB = timezone(timedelta(hours=7))

_FREECACA_CACHE: bool | None = None


def init_db():
    with db_session(DB_PATH) as con:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS caca_invoices (
                short_id            TEXT PRIMARY KEY,
                qris_id             TEXT NOT NULL,
                trx_id              TEXT NOT NULL,
                user_id             INTEGER NOT NULL,
                chat_id             INTEGER NOT NULL,
                message_id          INTEGER,
                amount              INTEGER NOT NULL,
                base_amount         INTEGER NOT NULL DEFAULT 0,
                gateway_fee         INTEGER NOT NULL DEFAULT 0,
                fee_bps             INTEGER NOT NULL DEFAULT 0,
                credit_base         INTEGER NOT NULL,
                credit_bonus        INTEGER NOT NULL DEFAULT 0,
                credit_total        INTEGER NOT NULL,
                duration_days       INTEGER NOT NULL,
                is_custom           INTEGER NOT NULL DEFAULT 0,
                status              TEXT NOT NULL DEFAULT 'PENDING',
                created_at          REAL NOT NULL,
                deadline            REAL NOT NULL,
                paid_at             REAL,
                qr_url              TEXT
            )
            """
        )
        for ddl in (
            "ALTER TABLE caca_invoices ADD COLUMN base_amount INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE caca_invoices ADD COLUMN gateway_fee INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE caca_invoices ADD COLUMN fee_bps INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE caca_invoices ADD COLUMN qr_url TEXT",
        ):
            try:
                con.execute(ddl)
            except sqlite3.OperationalError as e:
                log.debug("Skipping caca_invoices migration (%s): %r", ddl, e)
        con.execute(
            "UPDATE caca_invoices SET base_amount = amount WHERE base_amount = 0"
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS caca_credit_lots (
                lot_id              INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id             INTEGER NOT NULL,
                invoice_short_id    TEXT,
                credit_base         INTEGER NOT NULL,
                credit_bonus        INTEGER NOT NULL DEFAULT 0,
                credit_total        INTEGER NOT NULL,
                credit_used         INTEGER NOT NULL DEFAULT 0,
                credit_remaining    INTEGER NOT NULL,
                issued_at           REAL NOT NULL,
                expires_at          REAL NOT NULL,
                duration_days       INTEGER NOT NULL,
                status              TEXT NOT NULL DEFAULT 'ACTIVE'
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS caca_reservations (
                reservation_id      TEXT PRIMARY KEY,
                user_id             INTEGER NOT NULL,
                reserved_credits    INTEGER NOT NULL,
                status              TEXT NOT NULL DEFAULT 'PENDING',
                created_at          REAL NOT NULL,
                expires_at          REAL NOT NULL
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS caca_usage_logs (
                log_id              INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id             INTEGER NOT NULL,
                chat_id             INTEGER NOT NULL,
                reservation_id      TEXT,
                prompt_tokens       INTEGER NOT NULL DEFAULT 0,
                completion_tokens   INTEGER NOT NULL DEFAULT 0,
                total_tokens        INTEGER NOT NULL DEFAULT 0,
                cost_credits        INTEGER NOT NULL DEFAULT 0,
                is_billed           INTEGER NOT NULL DEFAULT 1,
                model               TEXT NOT NULL,
                created_at          REAL NOT NULL
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS caca_audit_logs (
                audit_id            INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_id            INTEGER NOT NULL,
                target_user_id      INTEGER NOT NULL,
                action              TEXT NOT NULL,
                amount_credits      INTEGER NOT NULL,
                duration_days       INTEGER,
                reason              TEXT NOT NULL,
                created_at          REAL NOT NULL
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS ai_free_usage (
                user_id             INTEGER PRIMARY KEY,
                usage_date          TEXT NOT NULL DEFAULT '',
                prompts_used        INTEGER NOT NULL DEFAULT 0,
                credits_used        INTEGER NOT NULL DEFAULT 0,
                first_used_at       REAL NOT NULL,
                last_used_at        REAL NOT NULL
            )
            """
        )
        try:
            con.execute("ALTER TABLE ai_free_usage ADD COLUMN usage_date TEXT NOT NULL DEFAULT ''")
        except sqlite3.OperationalError as e:
            log.debug("Skipping ai_free_usage migration: %r", e)
        try:
            con.execute("ALTER TABLE ai_free_usage ADD COLUMN credits_used INTEGER NOT NULL DEFAULT 0")
        except sqlite3.OperationalError as e:
            log.debug("Skipping ai_free_usage credits migration: %r", e)
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS caca_settings (
                key                 TEXT PRIMARY KEY,
                value               TEXT NOT NULL,
                updated_at          REAL NOT NULL
            )
            """
        )

        con.execute(
            """
            CREATE TABLE IF NOT EXISTS ai_pricing (
                key                 TEXT PRIMARY KEY,
                value               INTEGER NOT NULL,
                updated_at          REAL NOT NULL
            )
            """
        )
        con.execute("CREATE INDEX IF NOT EXISTS idx_caca_lots_user ON caca_credit_lots(user_id, status, expires_at)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_caca_invoices_user ON caca_invoices(user_id, status)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_caca_reservations_user ON caca_reservations(user_id, status)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_caca_usage_user ON caca_usage_logs(user_id, created_at)")
        con.commit()


def is_freeai_enabled() -> bool:
    global _FREECACA_CACHE
    if _FREECACA_CACHE is not None:
        return _FREECACA_CACHE
    try:
        with db_session(DB_PATH) as con:
            row = con.execute(
                "SELECT value FROM caca_settings WHERE key IN ('freeai', 'freecaca') "
                "ORDER BY CASE key WHEN 'freeai' THEN 0 ELSE 1 END LIMIT 1"
            ).fetchone()
            val = (row[0] == "1") if row else False
            _FREECACA_CACHE = val
            return val
    except Exception as e:
        log.warning("Failed to read freeai setting | err=%r", e)
        return False


def set_freeai_enabled(enabled: bool) -> None:
    global _FREECACA_CACHE
    _FREECACA_CACHE = bool(enabled)
    with db_session(DB_PATH) as con:
        con.execute(
            """
            INSERT INTO caca_settings (key, value, updated_at)
            VALUES ('freeai', ?, ?)
            ON CONFLICT(key) DO UPDATE SET
              value=excluded.value,
              updated_at=excluded.updated_at
            """,
            ("1" if enabled else "0", time.time()),
        )
        con.commit()


def free_usage_date(now: float | None = None) -> str:
    moment = datetime.fromtimestamp(float(now if now is not None else time.time()), tz=WIB)
    return moment.strftime("%Y-%m-%d")


def next_free_reset(now: float | None = None) -> float:
    moment = datetime.fromtimestamp(float(now if now is not None else time.time()), tz=WIB)
    tomorrow = (moment + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return tomorrow.timestamp()


def _free_used_for_date(con, user_id: int, today: str) -> int:
    row = con.execute(
        "SELECT usage_date, credits_used FROM ai_free_usage WHERE user_id = ?",
        (int(user_id),),
    ).fetchone()
    if not row or row[0] != today:
        return 0
    return int(row[1] or 0)


def get_free_usage(user_id: int) -> dict[str, Any]:
    now = time.time()
    today = free_usage_date(now)
    with db_session(DB_PATH) as con:
        used = _free_used_for_date(con, user_id, today)
    return {
        "usage_date": today,
        "credits_used": used,
        "credits_limit": FREE_DAILY_CREDITS,
        "credits_remaining": max(0, FREE_DAILY_CREDITS - used),
        "resets_at": next_free_reset(now),
    }


def begin_free_turn(user_id: int) -> bool:
    now = time.time()
    today = free_usage_date(now)
    with db_session(DB_PATH) as con:
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT usage_date, credits_used FROM ai_free_usage WHERE user_id = ?",
                (int(user_id),),
            ).fetchone()
            if not row or row[0] != today:
                con.execute(
                    """
                    INSERT INTO ai_free_usage (user_id, usage_date, prompts_used, credits_used, first_used_at, last_used_at)
                    VALUES (?, ?, 0, 0, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                      usage_date = excluded.usage_date,
                      prompts_used = 0,
                      credits_used = 0,
                      first_used_at = excluded.first_used_at,
                      last_used_at = excluded.last_used_at
                    """,
                    (int(user_id), today, now, now),
                )
                used = 0
            else:
                used = int(row[1] or 0)
                if FREE_DAILY_CREDITS - used < MIN_CREDITS_TO_CHAT:
                    con.execute("ROLLBACK")
                    return False
                con.execute(
                    "UPDATE ai_free_usage SET last_used_at = ? WHERE user_id = ?",
                    (now, int(user_id)),
                )
            con.execute("COMMIT")
            return FREE_DAILY_CREDITS - used >= MIN_CREDITS_TO_CHAT
        except Exception as e:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error as rollback_err:
                log.debug("Begin free turn rollback failed: %r", rollback_err)
            log.warning("Begin free turn failed | user_id=%s err=%r", user_id, e)
            return False


def calculate_credit_cost(prompt_tokens: int, completion_tokens: int) -> int:
    pricing = get_pricing()
    prompt = max(0, int(prompt_tokens))
    completion = max(0, int(completion_tokens))
    return (prompt * pricing["rate_input_token"]) + (completion * pricing["rate_output_token"])


def settle_free_usage(
    *,
    user_id: int,
    usage_date: str,
    prompt_tokens: int,
    completion_tokens: int,
    chat_id: int,
    model: str,
) -> int:
    now = time.time()
    prompt_tokens = max(0, int(prompt_tokens))
    completion_tokens = max(0, int(completion_tokens))
    cost_credits = calculate_credit_cost(prompt_tokens, completion_tokens)
    with db_session(DB_PATH) as con:
        con.execute(
            "UPDATE ai_free_usage SET credits_used = credits_used + ?, last_used_at = ? "
            "WHERE user_id = ? AND usage_date = ?",
            (cost_credits, now, int(user_id), str(usage_date)),
        )
        con.execute(
            """
            INSERT INTO caca_usage_logs (
                user_id, chat_id, reservation_id, prompt_tokens,
                completion_tokens, total_tokens, cost_credits, is_billed, model, created_at
            ) VALUES (?, ?, NULL, ?, ?, ?, ?, 0, ?, ?)
            """,
            (
                int(user_id), int(chat_id), prompt_tokens, completion_tokens,
                prompt_tokens + completion_tokens, cost_credits, str(model), now,
            ),
        )
        con.commit()
    return cost_credits


def _default_pricing() -> dict[str, int]:
    return {
        "rate_credit_per_rupiah": RATE_CREDIT_PER_RUPIAH,
        "rate_input_token": RATE_INPUT_TOKEN,
        "rate_output_token": RATE_OUTPUT_TOKEN,
        "custom_min": CUSTOM_MIN_AMOUNT,
        "custom_max": CUSTOM_MAX_AMOUNT,
    }


def get_pricing(refresh: bool = False) -> dict[str, int]:
    global _PRICING_CACHE
    if _PRICING_CACHE is not None and _PRICING_CACHE[0] == DB_PATH and not refresh:
        return dict(_PRICING_CACHE[1])
    pricing = _default_pricing()
    try:
        with db_session(DB_PATH) as con:
            rows = con.execute("SELECT key, value FROM ai_pricing").fetchall()
        for key, value in rows:
            if key in PRICE_SETTING_KEYS:
                pricing[key] = int(value)
    except Exception as e:
        log.warning("Read AI pricing failed | err=%r", e)
    _PRICING_CACHE = (DB_PATH, dict(pricing))
    return pricing


def set_pricing(**changes: int) -> dict[str, int]:
    global _PRICING_CACHE
    pricing = get_pricing()
    now = time.time()
    with db_session(DB_PATH) as con:
        for key, value in changes.items():
            if key not in PRICE_SETTING_KEYS or value is None:
                continue
            value = int(value)
            if value <= 0:
                raise ValueError(f"{key} must be positive.")
            con.execute(
                """
                INSERT INTO ai_pricing (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                  value=excluded.value,
                  updated_at=excluded.updated_at
                """,
                (key, value, now),
            )
            pricing[key] = value
        con.commit()
    _PRICING_CACHE = (DB_PATH, dict(pricing))
    return dict(pricing)


def _package_settings() -> dict[int, dict[str, int]]:
    settings: dict[int, dict[str, int]] = {}
    try:
        with db_session(DB_PATH) as con:
            rows = con.execute("SELECT key, value FROM ai_pricing WHERE key LIKE 'pkg_%'").fetchall()
    except Exception as e:
        log.warning("Read AI package pricing failed | err=%r", e)
        rows = []
    for key, value in rows:
        parts = str(key).split("_")
        if len(parts) != 3:
            continue
        try:
            base_key = int(parts[1])
        except ValueError:
            continue
        if base_key not in PRESET_PACKAGES or parts[2] not in ("price", "days", "bonus"):
            continue
        settings.setdefault(base_key, {})[parts[2]] = int(value)
    return settings


def preset_packages() -> dict[int, dict[str, int]]:
    rate = get_pricing()["rate_credit_per_rupiah"]
    overrides = _package_settings()
    packages: dict[int, dict[str, int]] = {}
    for key, pkg in PRESET_PACKAGES.items():
        override = overrides.get(int(key), {})
        price = int(override.get("price", key))
        bonus = int(override.get("bonus", pkg["bonus"]))
        days = int(override.get("days", pkg["days"]))
        base = price * rate
        packages[int(key)] = {
            "price": price,
            "base": base,
            "bonus": bonus,
            "total": base + bonus,
            "days": days,
        }
    return packages


def set_package_setting(key: int, field: str, value: int) -> dict[str, int]:
    key = int(key)
    if key not in PRESET_PACKAGES:
        raise ValueError("Unknown package.")
    if field not in ("price", "days", "bonus"):
        raise ValueError("Unknown package field.")
    value = int(value)
    if field == "bonus":
        if value < 0:
            raise ValueError("Bonus credits cannot be negative.")
    elif value <= 0:
        raise ValueError(f"{field} must be positive.")
    if field == "days" and value > 365:
        raise ValueError("Package validity cannot exceed 365 days.")
    with db_session(DB_PATH) as con:
        con.execute(
            """
            INSERT INTO ai_pricing (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
              value=excluded.value,
              updated_at=excluded.updated_at
            """,
            (f"pkg_{key}_{field}", value, time.time()),
        )
        con.commit()
    return preset_packages()[key]


def reset_pricing() -> dict[str, int]:
    global _PRICING_CACHE
    with db_session(DB_PATH) as con:
        con.execute("DELETE FROM ai_pricing")
        con.commit()
    _PRICING_CACHE = None
    return get_pricing(refresh=True)


def calculate_preset_package(amount: int) -> dict[str, Any] | None:
    pkg = preset_packages().get(int(amount))
    if not pkg:
        return None
    return dict(pkg)


def calculate_custom_package(amount: int, duration_days: int) -> dict[str, Any]:
    amount = int(amount)
    duration_days = int(duration_days)
    pricing = get_pricing()
    cmin = pricing["custom_min"]
    cmax = pricing["custom_max"]
    if not (cmin <= amount <= cmax):
        raise ValueError(f"Nominal custom harus antara Rp {cmin:,} dan Rp {cmax:,}.")
    if duration_days not in ALLOWED_CUSTOM_DAYS:
        raise ValueError(f"Durasi hari harus salah satu dari: {ALLOWED_CUSTOM_DAYS}.")

    base_credit = amount * pricing["rate_credit_per_rupiah"]
    bonus_credit = 0
    total_credit = base_credit

    return {
        "price": amount,
        "base": base_credit,
        "bonus": bonus_credit,
        "total": total_credit,
        "days": duration_days,
        "is_custom": 1,
    }


def save_invoice(
    *,
    short_id: str,
    qris_id: str,
    trx_id: str,
    user_id: int,
    chat_id: int,
    amount: int,
    credit_base: int,
    credit_bonus: int,
    credit_total: int,
    duration_days: int,
    is_custom: bool,
    created_at: float,
    deadline: float,
    base_amount: int | None = None,
    gateway_fee: int = 0,
    fee_bps: int = 0,
    qr_url: str | None = None,
) -> dict[str, Any]:
    base_target = int(base_amount) if base_amount is not None else int(amount)
    with db_session(DB_PATH) as con:
        con.execute(
            """
            INSERT OR REPLACE INTO caca_invoices (
                short_id, qris_id, trx_id, user_id, chat_id, message_id,
                amount, base_amount, gateway_fee, fee_bps,
                credit_base, credit_bonus, credit_total, duration_days,
                is_custom, status, created_at, deadline, paid_at, qr_url
            ) VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, NULL, ?)
            """,
            (
                short_id, qris_id, trx_id, int(user_id), int(chat_id),
                int(amount), base_target, int(gateway_fee), int(fee_bps),
                int(credit_base), int(credit_bonus), int(credit_total),
                int(duration_days), 1 if is_custom else 0,
                float(created_at), float(deadline), qr_url,
            ),
        )
        con.commit()
    return get_invoice(short_id) or {}


def get_invoice(short_id: str) -> dict[str, Any] | None:
    with db_session(DB_PATH) as con:
        con.row_factory = sqlite3.Row
        row = con.execute("SELECT * FROM caca_invoices WHERE short_id = ?", (short_id,)).fetchone()
        return dict(row) if row else None


def set_invoice_message_id(short_id: str, message_id: int | None):
    with db_session(DB_PATH) as con:
        con.execute("UPDATE caca_invoices SET message_id = ? WHERE short_id = ?", (message_id, short_id))
        con.commit()


def active_invoice_for_user(user_id: int) -> dict[str, Any] | None:
    with db_session(DB_PATH) as con:
        con.row_factory = sqlite3.Row
        row = con.execute(
            """
            SELECT * FROM caca_invoices
            WHERE user_id = ? AND status = 'PENDING' AND deadline > ?
            ORDER BY created_at DESC LIMIT 1
            """,
            (int(user_id), time.time()),
        ).fetchone()
        return dict(row) if row else None


def set_invoice_status(short_id: str, status: str):
    with db_session(DB_PATH) as con:
        con.execute("UPDATE caca_invoices SET status = ? WHERE short_id = ?", (status, short_id))
        con.commit()


def fulfill_payment(short_id: str, paid_at: float | None = None) -> bool:
    now = float(paid_at or time.time())
    with db_session(DB_PATH) as con:
        con.row_factory = sqlite3.Row
        inv = con.execute("SELECT * FROM caca_invoices WHERE short_id = ?", (short_id,)).fetchone()
        if not inv or inv["status"] == "PAID":
            return False

        duration_sec = int(inv["duration_days"]) * 86400
        expires_at = now + duration_sec

        try:
            con.execute("BEGIN IMMEDIATE")
            check_inv = con.execute("SELECT status FROM caca_invoices WHERE short_id = ?", (short_id,)).fetchone()
            if not check_inv or check_inv[0] == "PAID":
                con.execute("ROLLBACK")
                return False

            con.execute(
                "UPDATE caca_invoices SET status = 'PAID', paid_at = ? WHERE short_id = ?",
                (now, short_id),
            )
            con.execute(
                """
                INSERT INTO caca_credit_lots (
                    user_id, invoice_short_id, credit_base, credit_bonus,
                    credit_total, credit_used, credit_remaining,
                    issued_at, expires_at, duration_days, status
                ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, 'ACTIVE')
                """,
                (
                    int(inv["user_id"]), short_id, int(inv["credit_base"]),
                    int(inv["credit_bonus"]), int(inv["credit_total"]),
                    int(inv["credit_total"]), now, expires_at, int(inv["duration_days"]),
                ),
            )
            con.execute("COMMIT")
            log.info("Fulfill AI invoice PAID | short_id=%s user_id=%s total=%s expires_in=%sdays",
                     short_id, inv["user_id"], inv["credit_total"], inv["duration_days"])
        except Exception as e:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error as rollback_err:
                log.debug("Fulfill payment rollback failed: %r", rollback_err)
            log.error("Failed to fulfill payment | short_id=%s err=%r", short_id, e)
            raise

    try:
        from database import premium

        premium.add(int(inv["user_id"]), days=int(inv["duration_days"]))
    except Exception as pe:
        log.warning("Premium grant on AI credit failed | user_id=%s err=%r", inv["user_id"], pe)
    return True


def get_user_balance(user_id: int) -> dict[str, Any]:
    now = time.time()
    with db_session(DB_PATH) as con:
        con.row_factory = sqlite3.Row

        con.execute(
            "UPDATE caca_credit_lots SET status = 'EXPIRED' WHERE user_id = ? AND status = 'ACTIVE' AND expires_at <= ?",
            (int(user_id), now),
        )
        con.commit()

        rows = con.execute(
            """
            SELECT * FROM caca_credit_lots
            WHERE user_id = ? AND status = 'ACTIVE' AND expires_at > ? AND credit_remaining > 0
            ORDER BY expires_at ASC
            """,
            (int(user_id), now),
        ).fetchall()

        active_lots = [dict(r) for r in rows]
        available_credits = sum(lot["credit_remaining"] for lot in active_lots)

        row_exp = con.execute(
            """
            SELECT SUM(credit_remaining) as exp_sum FROM caca_credit_lots
            WHERE user_id = ? AND (status = 'EXPIRED' OR expires_at <= ?)
            """,
            (int(user_id), now),
        ).fetchone()
        expired_credits = int(row_exp["exp_sum"] or 0) if row_exp else 0

        stale_cutoff = now - 180
        con.execute(
            "UPDATE caca_reservations SET status = 'RELEASED' WHERE user_id = ? AND status = 'PENDING' AND expires_at <= ?",
            (int(user_id), stale_cutoff),
        )
        con.commit()

        row_res = con.execute(
            "SELECT SUM(reserved_credits) as res_sum FROM caca_reservations WHERE user_id = ? AND status = 'PENDING'",
            (int(user_id),),
        ).fetchone()
        reserved_credits = int(row_res["res_sum"] or 0) if row_res else 0

        effective_available = max(0, available_credits - reserved_credits)
        nearest_expiry = active_lots[0]["expires_at"] if active_lots else None

        return {
            "user_id": int(user_id),
            "available_credits": available_credits,
            "reserved_credits": reserved_credits,
            "effective_available": effective_available,
            "expired_credits": expired_credits,
            "active_lots": active_lots,
            "nearest_expiry": nearest_expiry,
        }


def admin_add_credit(
    admin_id: int,
    target_user_id: int,
    credits: int,
    duration_days: int = 7,
    reason: str = "manual add",
    *,
    extend_latest_lot: bool = False,
) -> dict:
    now = time.time()
    credits = int(credits)
    if credits <= 0:
        raise ValueError("credits must be positive")
    duration_days = int(duration_days or 0)
    expires_at = now + (duration_days * 86400)

    with db_session(DB_PATH) as con:
        con.row_factory = sqlite3.Row
        try:
            con.execute("BEGIN IMMEDIATE")
            target_lot = None
            if extend_latest_lot:
                target_lot = con.execute(
                    """
                    SELECT lot_id, credit_remaining, expires_at FROM caca_credit_lots
                    WHERE user_id = ? AND status = 'ACTIVE' AND expires_at > ?
                    ORDER BY expires_at ASC LIMIT 1
                    """,
                    (int(target_user_id), now),
                ).fetchone()

            if target_lot:
                new_expiry = max(float(target_lot["expires_at"]), expires_at)
                con.execute(
                    """
                    UPDATE caca_credit_lots
                    SET credit_remaining = credit_remaining + ?,
                        credit_total     = credit_total + ?,
                        expires_at       = ?,
                        status           = 'ACTIVE'
                    WHERE lot_id = ?
                    """,
                    (credits, credits, new_expiry, int(target_lot["lot_id"])),
                )
                lot_id = int(target_lot["lot_id"])
            else:
                cur = con.execute(
                    """
                    INSERT INTO caca_credit_lots (
                        user_id, invoice_short_id, credit_base, credit_bonus,
                        credit_total, credit_used, credit_remaining,
                        issued_at, expires_at, duration_days, status
                    ) VALUES (?, NULL, ?, 0, ?, 0, ?, ?, ?, ?, 'ACTIVE')
                    """,
                    (int(target_user_id), credits, credits, credits, now, expires_at, duration_days),
                )
                lot_id = cur.lastrowid

            con.execute(
                """
                INSERT INTO caca_audit_logs (
                    admin_id, target_user_id, action, amount_credits, duration_days, reason, created_at
                ) VALUES (?, ?, 'ADD', ?, ?, ?, ?)
                """,
                (int(admin_id), int(target_user_id), credits, duration_days, reason, now),
            )
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error as rollback_err:
                log.debug("Admin add credit rollback failed: %r", rollback_err)
            raise

    return {
        "lot_id": lot_id,
        "extended_existing": bool(target_lot),
        "credits_added": credits,
    }


def paid_preset_user_ids(price: int | None = None) -> list[int]:
    with db_session(DB_PATH) as con:
        if price is None:
            rows = con.execute(
                "SELECT DISTINCT user_id FROM caca_invoices WHERE status='PAID'"
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT DISTINCT user_id FROM caca_invoices WHERE status='PAID' AND base_amount=?",
                (int(price),),
            ).fetchall()
    return [int(r[0]) for r in rows if r and r[0] is not None]


def has_active_credit(user_id: int, min_credits: int = 1) -> bool:
    now = time.time()
    with db_session(DB_PATH) as con:
        row = con.execute(
            """
            SELECT SUM(credit_remaining) FROM caca_credit_lots
            WHERE user_id = ? AND status = 'ACTIVE' AND expires_at > ? AND credit_remaining > 0
            """,
            (int(user_id), now),
        ).fetchone()
        tot = int(row[0] or 0) if row else 0
        return tot >= min_credits


def reserve_credits(user_id: int, amount: int = 2000, timeout_sec: int = 120) -> str | None:
    now = time.time()
    res_id = f"res_{uuid.uuid4().hex[:12]}"
    exp_time = now + timeout_sec

    with db_session(DB_PATH) as con:
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "UPDATE caca_reservations SET status = 'RELEASED' WHERE user_id = ? AND status = 'PENDING' AND expires_at <= ?",
                (int(user_id), now),
            )
            row_avail = con.execute(
                """
                SELECT SUM(credit_remaining) FROM caca_credit_lots
                WHERE user_id = ? AND status = 'ACTIVE' AND expires_at > ? AND credit_remaining > 0
                """,
                (int(user_id), now),
            ).fetchone()
            avail = int(row_avail[0] or 0) if row_avail else 0

            row_res = con.execute(
                "SELECT SUM(reserved_credits) FROM caca_reservations WHERE user_id = ? AND status = 'PENDING'",
                (int(user_id),),
            ).fetchone()
            curr_res = int(row_res[0] or 0) if row_res else 0

            free = avail - curr_res
            if free <= 0:
                con.execute("ROLLBACK")
                return None

            reserve_amount = min(free, int(amount))
            con.execute(
                """
                INSERT INTO caca_reservations (reservation_id, user_id, reserved_credits, status, created_at, expires_at)
                VALUES (?, ?, ?, 'PENDING', ?, ?)
                """,
                (res_id, int(user_id), reserve_amount, now, exp_time),
            )
            con.execute("COMMIT")
            return res_id
        except Exception as e:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error as rollback_err:
                log.debug("Reserve credits rollback failed: %r", rollback_err)
            log.warning("Reserve credits failed | user_id=%s err=%r", user_id, e)
            return None


def release_reservation(reservation_id: str | None) -> None:
    if not reservation_id:
        return
    with db_session(DB_PATH) as con:
        con.execute(
            "UPDATE caca_reservations SET status = 'RELEASED' WHERE reservation_id = ? AND status = 'PENDING'",
            (reservation_id,),
        )
        con.commit()


def settle_usage(
    *,
    user_id: int,
    chat_id: int,
    reservation_id: str | None,
    prompt_tokens: int,
    completion_tokens: int,
    model: str,
    is_billed: bool = True,
) -> int:
    now = time.time()
    prompt_tokens = max(0, int(prompt_tokens))
    completion_tokens = max(0, int(completion_tokens))
    total_tokens = prompt_tokens + completion_tokens

    cost_credits = 0
    if is_billed:
        cost_credits = calculate_credit_cost(prompt_tokens, completion_tokens)

    with db_session(DB_PATH) as con:
        con.row_factory = sqlite3.Row
        try:
            con.execute("BEGIN IMMEDIATE")

            remaining_to_deduct = cost_credits
            if remaining_to_deduct > 0:
                lots = con.execute(
                    """
                    SELECT lot_id, credit_remaining, credit_used, expires_at FROM caca_credit_lots
                    WHERE user_id = ? AND status = 'ACTIVE' AND expires_at > ? AND credit_remaining > 0
                    ORDER BY expires_at ASC
                    """,
                    (int(user_id), now),
                ).fetchall()

                for lot in lots:
                    lid = lot["lot_id"]
                    rem = lot["credit_remaining"]
                    used = lot["credit_used"]

                    take = min(rem, remaining_to_deduct)
                    new_rem = rem - take
                    new_used = used + take
                    new_status = "DEPLETED" if new_rem == 0 else "ACTIVE"

                    con.execute(
                        "UPDATE caca_credit_lots SET credit_remaining = ?, credit_used = ?, status = ? WHERE lot_id = ?",
                        (new_rem, new_used, new_status, lid),
                    )
                    remaining_to_deduct -= take
                    if remaining_to_deduct <= 0:
                        break

            if reservation_id:
                con.execute(
                    "UPDATE caca_reservations SET status = 'SETTLED' WHERE reservation_id = ?",
                    (reservation_id,),
                )

            con.execute(
                """
                INSERT INTO caca_usage_logs (
                    user_id, chat_id, reservation_id, prompt_tokens,
                    completion_tokens, total_tokens, cost_credits, is_billed, model, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(user_id), int(chat_id), reservation_id, prompt_tokens,
                    completion_tokens, total_tokens, cost_credits, 1 if is_billed else 0,
                    str(model), now,
                ),
            )

            con.execute("COMMIT")
            return cost_credits
        except Exception as e:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error as rollback_err:
                log.debug("Settle usage rollback failed: %r", rollback_err)
            log.error("Settle usage failed | user_id=%s err=%r", user_id, e)
            raise


def admin_grant_credit(
    admin_id: int,
    target_user_id: int,
    credits: int,
    duration_days: int,
    reason: str,
) -> int:
    now = time.time()
    credits = int(credits)
    duration_days = int(duration_days)
    expires_at = now + (duration_days * 86400)

    with db_session(DB_PATH) as con:
        con.execute(
            """
            INSERT INTO caca_credit_lots (
                user_id, invoice_short_id, credit_base, credit_bonus,
                credit_total, credit_used, credit_remaining,
                issued_at, expires_at, duration_days, status
            ) VALUES (?, NULL, ?, 0, ?, 0, ?, ?, ?, ?, 'ACTIVE')
            """,
            (int(target_user_id), credits, credits, credits, now, expires_at, duration_days),
        )
        cur = con.execute("SELECT last_insert_rowid()")
        lot_id = cur.fetchone()[0]

        con.execute(
            """
            INSERT INTO caca_audit_logs (
                admin_id, target_user_id, action, amount_credits, duration_days, reason, created_at
            ) VALUES (?, ?, 'GRANT', ?, ?, ?, ?)
            """,
            (int(admin_id), int(target_user_id), credits, duration_days, reason, now),
        )
        con.commit()
        return lot_id


def get_admin_overview() -> dict[str, Any]:
    with db_session(DB_PATH) as con:
        row_inv = con.execute(
            """
            SELECT
                COUNT(*) as total_invoices,
                SUM(CASE WHEN status='PAID' THEN 1 ELSE 0 END) as paid_invoices,
                SUM(CASE WHEN status='PAID' THEN amount ELSE 0 END) as total_gross,
                SUM(CASE WHEN status='PAID' THEN base_amount ELSE 0 END) as total_net,
                SUM(CASE WHEN status='PAID' THEN gateway_fee ELSE 0 END) as total_fees,
                SUM(CASE WHEN status='PENDING' THEN 1 ELSE 0 END) as pending_invoices
            FROM caca_invoices
            """
        ).fetchone()

        row_lots = con.execute(
            """
            SELECT
                SUM(credit_total) as issued_sum,
                SUM(credit_used) as used_sum
            FROM caca_credit_lots
            """
        ).fetchone()

        row_usage = con.execute(
            """
            SELECT
                SUM(prompt_tokens) as p_tokens,
                SUM(completion_tokens) as c_tokens,
                SUM(total_tokens) as t_tokens,
                SUM(cost_credits) as billed_credits
            FROM caca_usage_logs
            """
        ).fetchone()

        return {
            "total_invoices": int(row_inv[0] or 0),
            "paid_invoices": int(row_inv[1] or 0),
            "total_gross": int(row_inv[2] or 0),
            "total_net": int(row_inv[3] or 0),
            "total_fees": int(row_inv[4] or 0),
            "pending_invoices": int(row_inv[5] or 0),
            "total_credits_issued": int(row_lots[0] or 0),
            "total_credits_used": int(row_lots[1] or 0),
            "total_tokens_consumed": int(row_usage[2] or 0),
            "total_billed_credits": int(row_usage[3] or 0),
            "freeai_enabled": is_freeai_enabled(),
        }


try:
    init_db()
except Exception as e:
    log.warning("caca_billing_db init_db failed at import | err=%r", e)
