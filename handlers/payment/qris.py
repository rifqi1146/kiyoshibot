import asyncio
import html
import io
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone

import qrcode
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from database import payment_db
from handlers.payment import notify as pay_notify
from utils import kiyoshipay

log = logging.getLogger(__name__)

PAYMENT_DEADLINE_SEC = 300
POLL_INTERVAL_SEC = 15

WIB = timezone(timedelta(hours=7))

_CHECK_LOCKS: dict[str, "asyncio.Lock"] = {}

PRODUCTS = {
    "premium": {
        "title": "Premium Membership",
        "header": "BUY PREMIUM - QRIS INVOICE",
        "deeplink": "buypremium",
        "success": (
            "<b>Your account is now PREMIUM.</b>\n"
            "You have unlimited downloads and full access to every premium feature.\n"
            "Use /premiumbenefit to see the full list."
        ),
    },
    "unblacklist": {
        "title": "Blacklist Removal",
        "header": "BLACKLIST REMOVAL - QRIS INVOICE",
        "deeplink": "rmblacklistme",
        "success": (
            "<b>You have been removed from the blacklist.</b>\n"
            "You can use the bot again. Please follow the rules."
        ),
    },
}

PRODUCT_NAMES = {key: value["title"] for key, value in PRODUCTS.items()}

def _get_lock(short_id: str):
    lock = _CHECK_LOCKS.get(short_id)
    if lock is None:
        lock = asyncio.Lock()
        _CHECK_LOCKS[short_id] = lock
    return lock

def _format_time_wib(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=WIB).strftime("%H:%M:%S")

def _format_datetime_wib(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=WIB).strftime("%Y-%m-%d %H:%M:%S")

def _render_qr_png(payload: str) -> bytes:
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=3,
    )
    qr.add_data(payload)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf.getvalue()

def _build_caption(
    product: str,
    *,
    status: str,
    amount: int,
    qris_id: str,
    trx_id: str,
    fee_amount: int,
    net_amount: int,
    created_at: float,
    deadline: float,
    last_checked: float | None = None,
) -> str:
    now = time.time()
    remaining = max(0, int(deadline - now))
    rem_m, rem_s = divmod(remaining, 60)
    header = PRODUCTS.get(product, PRODUCTS["premium"])["header"]

    return "\n".join([
        f"<b>{header}</b>",
        "",
        f"<b>Status:</b> <code>{status}</code>",
        f"<b>Amount:</b> <code>Rp {amount:,}</code>",
        f"<b>QRIS ID:</b> <code>{html.escape(qris_id)}</code>",
        f"<b>Trx ID:</b> <code>{html.escape(trx_id)}</code>",
        f"<b>Admin fee:</b> <code>Rp {fee_amount:,}</code>",
        f"<b>Net amount:</b> <code>Rp {net_amount:,}</code>",
        f"<b>Created:</b> <code>{_format_datetime_wib(created_at)} WIB</code>",
        f"<b>Expires in:</b> <code>{rem_m:02d}:{rem_s:02d}</code> (max 5 minutes)",
        f"<b>Last checked:</b> <code>{_format_time_wib(last_checked or now)} WIB</code>",
        "",
        "Scan the QR above with GoPay, OVO, DANA, ShopeePay, or any bank app.",
        "The bot refreshes the status automatically every 15 seconds.",
    ])

def _build_keyboard(product: str, short_id: str, qr_url: str | None) -> InlineKeyboardMarkup:
    top_row = [InlineKeyboardButton("Refresh Status", callback_data=f"qris:ref:{short_id}")]
    if qr_url:
        top_row.append(InlineKeyboardButton("Pay on Website", url=qr_url))
    return InlineKeyboardMarkup([
        top_row,
        [InlineKeyboardButton("Cancel", callback_data=f"qris:can:{short_id}")],
    ])

def _build_expired_caption(product: str, amount: int, trx_id: str) -> str:
    command = "/buypremium" if product == "premium" else "/rmblacklistme"
    return "\n".join([
        "<b>PAYMENT EXPIRED</b>",
        "",
        "<b>Status:</b> <code>EXPIRED</code>",
        f"<b>Trx ID:</b> <code>{html.escape(trx_id)}</code>",
        f"<b>Amount:</b> <code>Rp {amount:,}</code>",
        "",
        "The 5-minute payment window has ended.",
        f"Use {command} to create a new invoice.",
    ])

def _build_success_caption(product: str, amount: int, trx_id: str) -> str:
    body = PRODUCTS.get(product, PRODUCTS["premium"])["success"]
    return "\n".join([
        "<b>PAYMENT SUCCESSFUL</b>",
        "",
        "<b>Status:</b> <code>PAID</code>",
        f"<b>Trx ID:</b> <code>{html.escape(trx_id)}</code>",
        f"<b>Amount:</b> <code>Rp {amount:,}</code>",
        "",
        body,
    ])

def _job_name(short_id: str) -> str:
    return f"poll_payment:{short_id}"

def _stop_polling_job(context: ContextTypes.DEFAULT_TYPE, short_id: str):
    jq = getattr(context.application, "job_queue", None)
    if not jq:
        return
    removed = False
    for job in jq.get_jobs_by_name(_job_name(short_id)):
        job.schedule_removal()
        removed = True
    if removed:
        _CHECK_LOCKS.pop(short_id, None)

def _schedule_polling_job(app, short_id: str, chat_id: int, message_id: int, user_id: int):
    jq = getattr(app, "job_queue", None)
    if not jq:
        return
    name = _job_name(short_id)
    for job in jq.get_jobs_by_name(name):
        job.schedule_removal()

    jq.run_repeating(
        _poll_payment_job,
        interval=POLL_INTERVAL_SEC,
        first=POLL_INTERVAL_SEC,
        name=name,
        data={
            "short_id": short_id,
            "chat_id": chat_id,
            "message_id": message_id,
            "user_id": user_id,
        },
    )

async def _deliver_paid(inv: dict):
    product = inv.get("product") or "premium"
    user_id = int(inv["user_id"])
    if product == "unblacklist":
        from database import blacklist_db

        blacklist_db.remove_user(user_id)
        return
    from database import premium

    premium.premium_add(user_id)

async def _close_as_paid(context: ContextTypes.DEFAULT_TYPE, inv: dict):
    short_id = inv["short_id"]
    product = inv.get("product") or "premium"
    user_id = int(inv["user_id"])

    payment_db.mark_paid(short_id)
    await _deliver_paid(inv)
    _stop_polling_job(context, short_id)

    await pay_notify.notify_owner_event(
        context.bot, product, "success",
        user_id=user_id, trx_id=inv["trx_id"], amount=inv["amount"],
        base_amount=inv.get("net_amount"),
        fee_amount=inv.get("fee_amount"),
        details={"Product Title": PRODUCT_NAMES.get(product, product), "Reference": short_id},
    )

    try:
        await context.bot.edit_message_caption(
            chat_id=inv["chat_id"],
            message_id=inv["message_id"],
            caption=_build_success_caption(product, inv["amount"], inv["trx_id"]),
            parse_mode="HTML",
        )
    except Exception as e:
        log.debug("Failed to edit success caption | short_id=%s err=%r", short_id, e)

    log.info("Payment success | product=%s user_id=%s trx_id=%s amount=%s",
             product, user_id, inv["trx_id"], inv["amount"])

async def _close_as_expired(context: ContextTypes.DEFAULT_TYPE, inv: dict):
    short_id = inv["short_id"]
    product = inv.get("product") or "premium"
    payment_db.set_status(short_id, "EXPIRED")
    _stop_polling_job(context, short_id)
    await pay_notify.notify_owner_event(
        context.bot, product, "expired",
        user_id=inv.get("user_id"), trx_id=inv["trx_id"], amount=inv["amount"],
        base_amount=inv.get("net_amount"),
        fee_amount=inv.get("fee_amount"),
        details={"Product Title": PRODUCT_NAMES.get(product, product), "Reference": short_id,
                 "Reason": "5-minute payment window ended"},
    )
    try:
        await context.bot.edit_message_caption(
            chat_id=inv["chat_id"],
            message_id=inv["message_id"],
            caption=_build_expired_caption(product, inv["amount"], inv["trx_id"]),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("Try Again", callback_data=f"qris:new:{product}")]
            ]),
        )
    except Exception as e:
        log.debug("Failed to edit expired caption | short_id=%s err=%r", short_id, e)

async def _poll_payment_job(context: ContextTypes.DEFAULT_TYPE):
    data = context.job.data or {}
    short_id = data.get("short_id")
    if not short_id:
        context.job.schedule_removal()
        return

    inv = payment_db.get_by_short(short_id)
    if not inv or inv["status"] in ("PAID", "EXPIRED", "CANCELLED"):
        context.job.schedule_removal()
        return

    now = time.time()
    if now >= inv["deadline"]:
        await _close_as_expired(context, inv)
        return

    async with _get_lock(short_id):
        fresh = payment_db.get_by_short(short_id)
        if not fresh or fresh["status"] != "PENDING":
            context.job.schedule_removal()
            return

        try:
            res = await kiyoshipay.check_payment(trx_id=fresh["trx_id"] or fresh["qris_id"])
        except Exception as e:
            log.warning("Payment poll failed, keeping last status | short_id=%s err=%r", short_id, e)
            return

        if res.get("paid") or res.get("status") == "PAID":
            await _close_as_paid(context, fresh)
            return

        if res.get("status") == "EXPIRED":
            await _close_as_expired(context, fresh)
            return

        product = fresh.get("product") or "premium"
        try:
            await context.bot.edit_message_caption(
                chat_id=fresh["chat_id"],
                message_id=fresh["message_id"],
                caption=_build_caption(
                    product,
                    status="PENDING",
                    amount=fresh["amount"],
                    qris_id=fresh["qris_id"],
                    trx_id=fresh["trx_id"],
                    fee_amount=fresh["fee_amount"],
                    net_amount=fresh["net_amount"],
                    created_at=fresh["created_at"],
                    deadline=fresh["deadline"],
                    last_checked=now,
                ),
                parse_mode="HTML",
                reply_markup=_build_keyboard(product, short_id, fresh.get("qr_url") or fresh["qris_id"]),
            )
        except Exception:
            pass

async def _send_invoice(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    status_msg,
    data: dict,
    caption: str,
    markup,
):
    photo_input = None
    if data.get("qris_string"):
        try:
            photo_input = io.BytesIO(_render_qr_png(data["qris_string"]))
        except Exception as e:
            log.warning("Local QR render failed | err=%r", e)
    if photo_input is not None:
        try:
            sent = await context.bot.send_photo(
                chat_id=chat_id,
                photo=photo_input,
                caption=caption,
                parse_mode="HTML",
                reply_markup=markup,
            )
            try:
                await status_msg.delete()
            except Exception:
                pass
            return sent
        except Exception as e:
            log.warning("send_photo failed, falling back to text | err=%r", e)
    try:
        return await status_msg.edit_text(
            f"<b>Payment Page:</b> {data['qr_url']}\n\n{caption}",
            parse_mode="HTML",
            reply_markup=markup,
            disable_web_page_preview=False,
        )
    except Exception as e2:
        log.error("Failed to send payment message | err=%r", e2)
        return None

async def _resend_invoice(context: ContextTypes.DEFAULT_TYPE, chat_id: int, inv: dict) -> int | None:
    short_id = inv["short_id"]
    product = inv.get("product") or "premium"
    qr_url = inv.get("qr_url")
    caption = _build_caption(
        product,
        status="PENDING",
        amount=inv["amount"],
        qris_id=inv["qris_id"],
        trx_id=inv["trx_id"],
        fee_amount=inv["fee_amount"],
        net_amount=inv["net_amount"],
        created_at=inv["created_at"],
        deadline=inv["deadline"],
        last_checked=time.time(),
    )
    markup = _build_keyboard(product, short_id, qr_url)

    try:
        detail = await kiyoshipay.fetch_payment(inv["qris_id"] or inv["trx_id"])
        qris_str = str((detail.get("payment") or {}).get("qrString") or "").strip()
        if qris_str:
            sent = await context.bot.send_photo(
                chat_id=chat_id,
                photo=io.BytesIO(_render_qr_png(qris_str)),
                caption=caption,
                parse_mode="HTML",
                reply_markup=markup,
            )
            return sent.message_id
    except Exception as e:
        log.debug("Resend photo failed, falling back to text | err=%r", e)

    try:
        page_line = f"<b>Payment Page:</b> {qr_url}\n\n" if qr_url else ""
        sent = await context.bot.send_message(
            chat_id=chat_id,
            text=f"{page_line}{caption}",
            parse_mode="HTML",
            reply_markup=markup,
            disable_web_page_preview=False,
        )
        return sent.message_id
    except Exception as e:
        log.error("Failed to resend invoice | short_id=%s err=%r", short_id, e)
        return None

async def create_invoice(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    product: str,
    price: int,
    user_id: int,
    chat_id: int,
):
    msg = update.effective_message
    if not msg:
        return

    if not kiyoshipay.configured():
        return await msg.reply_text(
            "<b>Payment gateway is not configured.</b>\n"
            "Please contact the bot owner to enable payments.",
            parse_mode="HTML",
        )

    now = time.time()
    existing = payment_db.active_for_user(user_id, product)
    if existing and (existing["deadline"] - now) > 20:
        message_id = await _resend_invoice(context, chat_id, existing)
        if message_id:
            payment_db.set_message_id(existing["short_id"], message_id)
            _schedule_polling_job(context.application, existing["short_id"], chat_id, message_id, user_id)
        return

    status_msg = await msg.reply_text("Creating your QRIS invoice...", parse_mode="HTML")

    base_price = max(kiyoshipay.MIN_AMOUNT, int(price))
    log.info("Checkout | product=%s base=%s user=%s", product, base_price, user_id)

    try:
        data = await kiyoshipay.create_qris(base_price, username=str(user_id))
    except Exception as e:
        log.error("Failed to create QRIS invoice | product=%s err=%r", product, e)
        return await status_msg.edit_text(
            "<b>Failed to create the QRIS payment.</b>\n"
            f"<code>{html.escape(str(e))}</code>",
            parse_mode="HTML",
        )

    short_id = secrets.token_hex(6)
    created_at = data.get("created_at") or now
    deadline = now + PAYMENT_DEADLINE_SEC
    charged = int(data.get("amount") or base_price)
    fee_amount = int(
        data.get("fee_amount")
        if data.get("fee_amount") is not None
        else max(0, charged - base_price)
    )

    inv = payment_db.save_invoice(
        short_id=short_id,
        qris_id=data["qris_id"],
        trx_id=data.get("trx_id") or f"AXP-{short_id.upper()}",
        user_id=user_id,
        chat_id=chat_id,
        amount=charged,
        fee_amount=fee_amount,
        net_amount=base_price,
        created_at=created_at,
        provider_expires_at=data.get("expires_at"),
        deadline=deadline,
        qr_url=data.get("qr_url"),
        product=product,
    )

    caption = _build_caption(
        product,
        status="PENDING",
        amount=charged,
        qris_id=data["qris_id"],
        trx_id=data.get("trx_id") or "-",
        fee_amount=fee_amount,
        net_amount=base_price,
        created_at=created_at,
        deadline=deadline,
        last_checked=now,
    )
    markup = _build_keyboard(product, short_id, data["qr_url"])

    sent = await _send_invoice(context, chat_id, status_msg, data, caption, markup)
    if not sent:
        return

    payment_db.set_message_id(short_id, sent.message_id)
    _schedule_polling_job(context.application, short_id, chat_id, sent.message_id, user_id)
    await pay_notify.notify_owner_event(
        context.bot, product, "new",
        user_id=user_id, trx_id=(inv or {}).get("trx_id") or data.get("trx_id"),
        amount=(inv or {}).get("amount") or charged,
        base_amount=(inv or {}).get("net_amount") or base_price,
        fee_amount=inv["fee_amount"] if inv else fee_amount,
        details={"Product Title": PRODUCT_NAMES.get(product, product), "Reference": short_id},
    )

async def qris_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or not q.data:
        return
    user = update.effective_user
    if not user:
        return

    parts = q.data.split(":")
    if len(parts) < 2:
        return
    action = parts[1]

    if action == "open":
        if len(parts) < 4:
            return
        product = parts[2]
        target_uid = int(parts[3]) if parts[3].isdigit() else 0
        if int(user.id) != target_uid:
            return await q.answer("This is not your button.", show_alert=True)
        deeplink = PRODUCTS.get(product, PRODUCTS["premium"])["deeplink"]
        bot_user = await context.bot.get_me()
        return await q.answer(url=f"https://t.me/{bot_user.username}?start={deeplink}")

    if action == "new":
        product = parts[2] if len(parts) > 2 else "premium"
        await q.answer()
        if product == "unblacklist":
            from handlers.payment.unblacklist import rmblacklistme_pm_direct

            return await rmblacklistme_pm_direct(update, context)
        from handlers.payment.buypremium import buypremium_pm_direct

        return await buypremium_pm_direct(update, context)

    if len(parts) < 3:
        return
    short_id = parts[2]

    inv = payment_db.get_by_short(short_id)
    if not inv:
        return await q.answer("Invoice data not found.", show_alert=True)

    if int(user.id) != int(inv["user_id"]):
        return await q.answer("This payment does not belong to you.", show_alert=True)

    product = inv.get("product") or "premium"

    if action == "can":
        _stop_polling_job(context, short_id)
        try:
            await kiyoshipay.cancel_payment(inv["qris_id"] or inv["trx_id"])
        except Exception as e:
            log.debug("Remote cancel failed | short_id=%s err=%r", short_id, e)
        payment_db.set_status(short_id, "CANCELLED")
        await pay_notify.notify_owner_event(
            context.bot, product, "cancelled",
            user_id=inv.get("user_id"), trx_id=inv["trx_id"], amount=inv["amount"],
            base_amount=inv.get("net_amount"),
            fee_amount=inv.get("fee_amount"),
            details={"Product Title": PRODUCT_NAMES.get(product, product), "Reference": short_id},
        )
        try:
            await q.edit_message_caption(
                caption=(
                    "<b>PAYMENT CANCELLED</b>\n\n"
                    f"<b>Trx ID:</b> <code>{html.escape(inv['trx_id'])}</code>\n"
                    f"<b>Amount:</b> <code>Rp {inv['amount']:,}</code>\n\n"
                    "This invoice has been cancelled."
                ),
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("Try Again", callback_data=f"qris:new:{product}")]
                ]),
            )
        except Exception:
            pass
        return await q.answer("Invoice cancelled.", show_alert=False)

    if action != "ref":
        return

    if inv["status"] == "PAID":
        return await q.answer("Payment already confirmed.", show_alert=True)

    now = time.time()
    if now >= inv["deadline"]:
        await _close_as_expired(context, inv)
        return await q.answer("Invoice expired.", show_alert=True)

    async with _get_lock(short_id):
        try:
            res = await kiyoshipay.check_payment(trx_id=inv["trx_id"] or inv["qris_id"])
        except Exception as e:
            log.warning("Manual payment check failed | short_id=%s err=%r", short_id, e)
            return await q.answer(f"Could not check the payment status: {e}", show_alert=True)

        if res.get("paid") or res.get("status") == "PAID":
            await _close_as_paid(context, inv)
            return await q.answer("Payment received.", show_alert=True)

        if res.get("status") == "EXPIRED":
            await _close_as_expired(context, inv)
            return await q.answer("Invoice expired.", show_alert=True)

        remaining = max(0, int(inv["deadline"] - now))
        rem_m, rem_s = divmod(remaining, 60)
        try:
            await q.edit_message_caption(
                caption=_build_caption(
                    product,
                    status="PENDING",
                    amount=inv["amount"],
                    qris_id=inv["qris_id"],
                    trx_id=inv["trx_id"],
                    fee_amount=inv["fee_amount"],
                    net_amount=inv["net_amount"],
                    created_at=inv["created_at"],
                    deadline=inv["deadline"],
                    last_checked=now,
                ),
                parse_mode="HTML",
                reply_markup=_build_keyboard(product, short_id, inv.get("qr_url")),
            )
        except Exception:
            pass

        return await q.answer(f"Status: PENDING. Time left {rem_m:02d}:{rem_s:02d}.", show_alert=False)
