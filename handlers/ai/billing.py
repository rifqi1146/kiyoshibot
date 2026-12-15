import asyncio
import html
import io
import logging
import os
import re
import secrets
import tempfile
import time
import warnings
from datetime import datetime, timedelta, timezone

import qrcode
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from database import caca_billing_db as bill
from database import premium
from handlers.dl.constants import TMP_DIR
from handlers.payment import notify as pay_notify
from utils import kiyoshipay
from utils.config import OWNER_ID
from utils.menu_lock import guard_callback_owner, register_message_owner
from utils.rich_common import is_message_not_modified
from utils.rich_msg import edit_rich, send_rich, send_rich_with_media

log = logging.getLogger(__name__)

PAYMENT_DEADLINE_SEC = 300
POLL_INTERVAL_SEC = 15
WIB = timezone(timedelta(hours=7))
CUSTOM_FLOW_TTL = 300

_CUSTOM_FLOW: dict[int, dict] = {}
_CHECK_LOCKS: dict[str, asyncio.Lock] = {}
_QR_FILE_IDS: dict[str, str] = {}

_AMOUNT_RE = re.compile(r"^\s*(?:rp\.?\s*)?([\d.,]+)\s*$", re.IGNORECASE)


def _lock(short_id: str) -> asyncio.Lock:
    lk = _CHECK_LOCKS.get(short_id)
    if lk is None:
        lk = asyncio.Lock()
        _CHECK_LOCKS[short_id] = lk
    return lk


def _msg_id(res) -> int | None:
    if isinstance(res, dict):
        mid = res.get("message_id")
        return int(mid) if mid else None
    mid = getattr(res, "message_id", None)
    return int(mid) if mid else None


def _extract_qr_file_id(res) -> str | None:
    if not isinstance(res, dict):
        return None
    blocks = ((res.get("rich_message") or {}).get("blocks")) or []
    for block in blocks:
        if isinstance(block, dict) and block.get("type") == "photo":
            photos = block.get("photo") or []
            if photos and isinstance(photos[0], dict) and photos[0].get("file_id"):
                return str(photos[0]["file_id"])
    return None


def _fmt_credits(n: int) -> str:
    return f"{int(n):,}".replace(",", ".")


def _fmt_rp(n: int) -> str:
    return f"Rp {int(n):,}".replace(",", ".")


def _fmt_wib(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=WIB).strftime("%Y-%m-%d %H:%M WIB")


def _fmt_days(epoch: float) -> str:
    remaining = max(0, int(epoch - time.time()))
    d, rem = divmod(remaining, 86400)
    h = rem // 3600
    if d > 0:
        return f"{d}d {h}h"
    m = rem // 60
    return f"{h}h {m}m" if h > 0 else f"{m}m"


def _tg_time(epoch: float) -> str:
    ts = int(float(epoch))
    return f'<tg-time unix="{ts}" format="wDT">{html.escape(_fmt_wib(ts))}</tg-time>'


def _rich_table(headers: list[str], rows: list[list[str]], *, right_last: bool = False) -> str:
    ths = []
    for idx, head in enumerate(headers):
        align = ' align="right"' if (right_last and idx == len(headers) - 1) else ""
        ths.append(f"<th{align}>{html.escape(head)}</th>")
    body = []
    for row in rows:
        tds = []
        for idx, cell in enumerate(row):
            align = ' align="right"' if (right_last and idx == len(row) - 1) else ""
            tds.append(f"<td{align}>{cell}</td>")
        body.append("<tr>" + "".join(tds) + "</tr>")
    return f'<table bordered striped compact><tr>{"".join(ths)}</tr>{"".join(body)}</table>'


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


def parse_custom_amount(raw: str) -> int:
    text = (raw or "").strip()
    if not text:
        raise ValueError("Amount is empty.")
    m = _AMOUNT_RE.match(text)
    if not m:
        raise ValueError("Amount must be a whole number in rupiah (no letters or symbols).")
    digits = m.group(1)

    if re.search(r",\d{1,2}$", digits):
        raise ValueError("Amount must be a whole number (no decimals).")
    if re.search(r"\.\d{1,2}$", digits) and len(digits.replace(".", "")) <= 6:
        if not re.search(r"\.\d{3}$", digits):
            raise ValueError("Amount must be a whole number (no decimals).")

    clean = digits.replace(".", "").replace(",", "")
    if not clean.isdigit():
        raise ValueError("Amount must contain digits only.")
    amount = int(clean)
    if amount <= 0:
        raise ValueError("Amount must be greater than zero.")
    pricing = bill.get_pricing()
    cmin = pricing["custom_min"]
    cmax = pricing["custom_max"]
    if amount < cmin:
        raise ValueError(f"Minimum custom top-up is Rp {cmin:,}.".replace(",", "."))
    if amount > cmax:
        raise ValueError(f"Maximum custom top-up is Rp {cmax:,}.".replace(",", "."))
    return amount


def _packages_keyboard() -> InlineKeyboardMarkup:
    rows = []
    for key, pkg in sorted(bill.preset_packages().items()):
        rows.append([
            InlineKeyboardButton(
                f"{(_fmt_rp(pkg['price']) if pkg['price'] % 1000 or pkg['price'] < 1000 else f'Rp {pkg["price"] // 1000}rb')} -> {_fmt_credits(pkg['total'])} credit / {pkg['days']}d",
                callback_data=f"aibill:pkg:{key}",
            )
        ])
    rows.append([InlineKeyboardButton("Custom Amount & Duration", callback_data="aibill:custom")])
    rows.append([InlineKeyboardButton("My AI Status & Balance", callback_data="aibill:bal")])
    rows.append([InlineKeyboardButton("Close", callback_data="aibill:close:0")])
    return InlineKeyboardMarkup(rows)


def _balance_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Buy AI Credits", callback_data="aibill:new"),
            InlineKeyboardButton("Refresh", callback_data="aibill:bal"),
        ],
        [InlineKeyboardButton("Close", callback_data="aibill:close:0")],
    ])


def _confirm_keyboard(amount: int, days: int, is_custom: bool) -> InlineKeyboardMarkup:
    flag = "c" if is_custom else "p"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Confirm & Pay", callback_data=f"aibill:ok:{flag}:{amount}:{days}")],
        [InlineKeyboardButton("Back to Packages", callback_data="aibill:new")],
        [InlineKeyboardButton("Cancel", callback_data="aibill:cancel")],
    ])


def _duration_keyboard(amount: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(f"{d} days (+{d}d Premium)", callback_data=f"aibill:dur:{amount}:{d}")
            for d in bill.ALLOWED_CUSTOM_DAYS[:2]
        ],
        [
            InlineKeyboardButton(f"{d} days (+{d}d Premium)", callback_data=f"aibill:dur:{amount}:{d}")
            for d in bill.ALLOWED_CUSTOM_DAYS[2:]
        ],
        [InlineKeyboardButton("Cancel", callback_data="aibill:cancel")],
    ])


def _invoice_keyboard(short_id: str, qr_url: str | None) -> InlineKeyboardMarkup:
    top_row = [InlineKeyboardButton("Refresh Status", callback_data=f"aibill:ref:{short_id}")]
    if qr_url:
        top_row.append(InlineKeyboardButton("Pay on Website", url=qr_url))
    return InlineKeyboardMarkup([
        top_row,
        [InlineKeyboardButton("Cancel", callback_data=f"aibill:can:{short_id}")],
    ])


def _packages_rich(user_id: int) -> tuple[str, str]:
    free = bill.is_freeai_enabled()
    is_owner = int(user_id) in OWNER_ID
    free_usage = bill.get_free_usage(user_id)

    rich = [
        "<h1>AI Credit Top-Up</h1>",
        "<p>Unified AI credits for <code>/ask</code> and <code>/caca</code>, billed by actual tokens. "
        "Every top-up also unlocks <b>Premium</b> for its full validity period.</p>",
        "<hr/>",
        "<h3>Available Packages</h3>",
    ]
    pkg_rows = []
    plain_pkgs = []
    for _, pkg in sorted(bill.preset_packages().items()):
        bonus_str = f" (+{_fmt_credits(pkg['bonus'])})" if pkg["bonus"] else ""
        pkg_rows.append([
            f"<code>{_fmt_rp(pkg['price'])}</code>",
            f"<code>{_fmt_credits(pkg['total'])}</code>{html.escape(bonus_str)}",
            f"{pkg['days']} days + Premium",
        ])
        plain_pkgs.append(
            f"• <code>{_fmt_rp(pkg['price'])}</code> — <code>{_fmt_credits(pkg['total'])}</code> cr{bonus_str} ({pkg['days']}d + Premium)"
        )
    rich.append(_rich_table(["Price", "Credits", "Validity"], pkg_rows, right_last=True))

    note_rich = ""
    note_plain = ""
    if free:
        note_rich = "<aside>AI is currently FREE for everyone (/freeai is ON). Top-up is optional.</aside>"
        note_plain = "<i>AI is currently FREE for everyone (/freeai is ON). Top-up is optional.</i>"
    elif is_owner:
        note_rich = "<aside>You are the OWNER — unlimited free access. Top-up is optional for testing.</aside>"
        note_plain = "<i>You are the OWNER — you have unlimited free access. Top-up is optional for testing.</i>"
    else:
        note_rich = (
            f"<aside>Free tier today: <b>{_fmt_credits(free_usage['credits_remaining'])}</b> "
            f"of {_fmt_credits(free_usage['credits_limit'])} credits left, resetting at 00:00 WIB ({_tg_time(free_usage['resets_at'])}). "
            "Select a package below to top up via QRIS.</aside>"
        )
        note_plain = (
            f"<i>Free tier today: {_fmt_credits(free_usage['credits_remaining'])} of {_fmt_credits(free_usage['credits_limit'])} credits left "
            f"(resets {_fmt_wib(free_usage['resets_at'])}). Pick a package below to buy via QRIS.</i>"
        )

    rich.extend([note_rich, "<footer>KiyoshiBot AI Billing</footer>"])

    plain = [
        "<b>AI TOP-UP</b>",
        "",
        "Unified credits for <code>/ask</code> and <code>/caca</code>. Every top-up also unlocks <b>Premium</b> for its duration.",
        "",
        "<b>Packages</b>",
        *plain_pkgs,
    ]
    if note_plain:
        plain.extend(["", note_plain])
    return "".join(rich), "\n".join(plain)


def _packages_text(user_id: int) -> str:
    return _packages_rich(user_id)[1]


def _summary_rich(amount: int, base: int, bonus: int, total: int, days: int, is_custom: bool) -> tuple[str, str]:
    rows = [
        ["Package Price", f"<code>{_fmt_rp(amount)}</code>"],
        ["Base Credit", f"<code>{_fmt_credits(base)}</code>"],
        ["Bonus Credit", f"<code>{_fmt_credits(bonus)}</code>" if bonus else "<code>0</code>"],
        ["Total Credit", f"<code>{_fmt_credits(total)}</code>"],
        ["Credit Validity", f"<code>{days} days</code>"],
        ["Bonus Perk", f"<b>Premium ({days} days)</b>"],
    ]
    rich = [
        "<h1>Confirm AI Top-Up</h1>",
        "<p><i>Custom package — no preset bonus applied.</i></p>" if is_custom else "<p>Review your package details before generating the QRIS invoice.</p>",
        "<hr/>",
        _rich_table(["Item", "Details"], rows, right_last=True),
        "<aside>Gateway admin fee is added automatically when the QRIS invoice is created. "
        "Validity starts from the moment payment is verified.</aside>",
        "<footer>KiyoshiBot AI Billing</footer>",
    ]
    plain = [
        "<b>CONFIRM AI TOP-UP</b>",
        "",
        f"<b>Package price:</b> <code>{_fmt_rp(amount)}</code>",
        f"<b>Base credit:</b> <code>{_fmt_credits(base)}</code>",
        f"<b>Bonus:</b> <code>{_fmt_credits(bonus)}</code>" if bonus else "<b>Bonus:</b> <code>0</code> (custom has no bonus)",
        f"<b>Total credit:</b> <code>{_fmt_credits(total)}</code>",
        f"<b>Validity:</b> <code>{days} days</code> (+ <b>{days}d Premium</b>)",
        "",
        "<i>Gateway admin fee is added automatically when the QRIS invoice is created.</i>",
    ]
    if is_custom:
        plain.insert(2, "<i>Custom package — no preset bonus applied.</i>")
    return "".join(rich), "\n".join(plain)


def _invoice_rich(inv: dict, status: str = "PENDING", last_checked: float | None = None) -> tuple[str, str]:
    now = time.time()
    remaining = max(0, int(inv["deadline"] - now))
    rem_m, rem_s = divmod(remaining, 60)
    base_amt = int(inv.get("base_amount") or inv["amount"])
    fee_amt = int(inv.get("gateway_fee") or 0)
    bonus_note = f" (+{_fmt_credits(inv['credit_bonus'])} bonus)" if inv["credit_bonus"] else ""
    checked_str = datetime.fromtimestamp(last_checked or now, tz=WIB).strftime("%H:%M:%S WIB")

    rows = [
        ["Status", f"<code>{html.escape(status)}</code>"],
        ["Package Price", f"<code>{_fmt_rp(base_amt)}</code>"],
    ]
    if fee_amt:
        rows.append(["Admin Fee", f"<code>{_fmt_rp(fee_amt)}</code>"])
    rows.extend([
        ["Total to Pay", f"<b><code>{_fmt_rp(inv['amount'])}</code></b>"],
        ["AI Credits", f"<code>{_fmt_credits(inv['credit_total'])}</code>{html.escape(bonus_note)}"],
        ["Validity", f"<code>{inv['duration_days']} days</code> (+ Premium)"],
        ["QRIS ID", f"<code>{html.escape(str(inv['qris_id']))}</code>"],
        ["Trx ID", f"<code>{html.escape(str(inv['trx_id']))}</code>"],
        ["Expires In", f"<code>{rem_m:02d}:{rem_s:02d}</code>"],
        ["Last Checked", f"<code>{checked_str}</code>"],
    ])
    rich = [
        "<h1>AI Top-Up — QRIS Invoice</h1>",
        "<hr/>",
        _rich_table(["Field", "Value"], rows, right_last=True),
        "<aside>Scan the QR code with GoPay, OVO, DANA, ShopeePay, or any banking app. "
        "Credits and Premium activate automatically once verified.</aside>",
        "<footer>KiyoshiBot AI Billing</footer>",
    ]

    plain = [
        "<b>AI TOP-UP — QRIS INVOICE</b>",
        "",
        f"<b>Status:</b> <code>{html.escape(status)}</code>",
        f"<b>Package price:</b> <code>{_fmt_rp(base_amt)}</code>",
    ]
    if fee_amt:
        plain.append(f"<b>Admin fee:</b> <code>{_fmt_rp(fee_amt)}</code>")
    plain.extend([
        f"<b>Total to pay:</b> <code>{_fmt_rp(inv['amount'])}</code>",
        f"<b>Credit:</b> <code>{_fmt_credits(inv['credit_total'])}</code>{bonus_note}",
        f"<b>Validity:</b> <code>{inv['duration_days']} days</code> (+ Premium)",
        f"<b>QRIS ID:</b> <code>{html.escape(str(inv['qris_id']))}</code>",
        f"<b>Trx ID:</b> <code>{html.escape(str(inv['trx_id']))}</code>",
        f"<b>Expires in:</b> <code>{rem_m:02d}:{rem_s:02d}</code> (max 5 minutes)",
        f"<b>Last checked:</b> <code>{checked_str}</code>",
        "",
        "Scan the QR above with GoPay, OVO, DANA, ShopeePay, or any bank app.",
    ])
    return "".join(rich), "\n".join(plain)


def _success_rich(inv: dict, expires_at: float) -> tuple[str, str]:
    base_amt = int(inv.get("base_amount") or inv["amount"])
    fee_amt = int(inv.get("gateway_fee") or 0)
    rows = [
        ["Credits Added", f"<code>{_fmt_credits(inv['credit_total'])}</code>"],
        ["Total Paid", f"<code>{_fmt_rp(inv['amount'])}</code>"],
    ]
    if fee_amt:
        rows.append(["Package Value", f"<code>{_fmt_rp(base_amt)}</code>"])
    rows.extend([
        ["Premium Unlocked", f"<b>{inv['duration_days']} days</b>"],
        ["Expires At", _tg_time(expires_at)],
    ])
    rich = [
        "<h1>Payment Successful</h1>",
        "<p>Your AI credits and Premium membership are now active.</p>",
        "<hr/>",
        _rich_table(["Item", "Details"], rows, right_last=True),
        "<aside>Use /ask or /caca anytime, and /aisaldo to view your remaining balance.</aside>",
        "<footer>KiyoshiBot AI Billing</footer>",
    ]
    plain = [
        "<b>PAYMENT SUCCESSFUL</b>",
        "",
        f"<b>Credit added:</b> <code>{_fmt_credits(inv['credit_total'])}</code>",
        f"<b>Total paid:</b> <code>{_fmt_rp(inv['amount'])}</code>",
        f"<b>Valid for:</b> <code>{inv['duration_days']} days</code> (+ Premium)",
        f"<b>Expires at:</b> <code>{_fmt_wib(expires_at)}</code>",
        "",
        "You can keep chatting with /ask and /caca now.",
    ]
    return "".join(rich), "\n".join(plain)


def _expired_rich(inv: dict) -> tuple[str, str]:
    rows = [
        ["Trx ID", f"<code>{html.escape(str(inv['trx_id']))}</code>"],
        ["Amount", f"<code>{_fmt_rp(inv['amount'])}</code>"],
    ]
    rich = [
        "<h1>Invoice Expired</h1>",
        "<p>The 5-minute payment window has ended. No credit was issued.</p>",
        "<hr/>",
        _rich_table(["Field", "Value"], rows, right_last=True),
        "<footer>KiyoshiBot AI Billing</footer>",
    ]
    plain = "\n".join([
        "<b>INVOICE EXPIRED</b>",
        "",
        f"<b>Trx ID:</b> <code>{html.escape(str(inv['trx_id']))}</code>",
        f"<b>Amount:</b> <code>{_fmt_rp(inv['amount'])}</code>",
        "",
        "The 5-minute payment window has ended. No credit was issued.",
    ])
    return "".join(rich), plain


def _balance_rich(user_id: int) -> tuple[str, str]:
    uid = int(user_id)
    bal = bill.get_user_balance(uid)
    free_usage = bill.get_free_usage(uid)
    is_owner = uid in OWNER_ID
    free_mode = bill.is_freeai_enabled()
    is_prem = premium.is_premium(uid)
    prem_exp = premium.premium_expiry(uid)

    if is_owner:
        status_label = "OWNER — UNLIMITED ACCESS"
        credits_label = "Unlimited"
        prem_rich = "<code>Owner (Permanent)</code>"
        prem_plain = "<code>Owner (Permanent)</code>"
    elif free_mode:
        status_label = "FREE ACCESS — ACTIVE"
        credits_label = "Unlimited while free access is on"
        prem_rich = (
            f"<b>Active</b> (until {_tg_time(prem_exp)})"
            if prem_exp else ("<code>Active (Permanent)</code>" if is_prem else "<code>Inactive</code>")
        )
        prem_plain = (
            f"Active ({_fmt_days(prem_exp)} left)"
            if prem_exp else ("Active (Permanent)" if is_prem else "Inactive")
        )
    else:
        avail = bal["available_credits"]
        credits_label = _fmt_credits(avail)
        if avail >= bill.MIN_CREDITS_TO_CHAT:
            status_label = "PAID CREDITS — ACTIVE"
        elif free_usage["credits_remaining"] >= bill.MIN_CREDITS_TO_CHAT:
            status_label = "FREE TIER — ACTIVE"
        else:
            status_label = "NO ACTIVE ACCESS"
        if prem_exp:
            prem_rich = f"<b>Active</b> ({_fmt_days(prem_exp)} · {_tg_time(prem_exp)})"
            prem_plain = f"Active ({_fmt_days(prem_exp)} · {_fmt_wib(prem_exp)})"
        elif is_prem:
            prem_rich = "<code>Active (Permanent)</code>"
            prem_plain = "Active (Permanent)"
        else:
            prem_rich = "<code>Inactive</code>"
            prem_plain = "Inactive"

    summary_rows = [
        ["Status", f"<code>{html.escape(status_label)}</code>"],
        ["Available Credits", f"<code>{html.escape(credits_label)}</code>"],
        ["Free Tier Today", f"<code>{_fmt_credits(free_usage['credits_remaining'])} / {_fmt_credits(free_usage['credits_limit'])} cr left</code>"],
        ["Daily Reset", _tg_time(free_usage["resets_at"])],
        ["Premium Status", prem_rich],
    ]
    if not is_owner and not free_mode:
        if bal["reserved_credits"]:
            summary_rows.append(["Reserved", f"<code>{_fmt_credits(bal['reserved_credits'])}</code>"])
        if bal["expired_credits"]:
            summary_rows.append(["Expired Credits", f"<code>{_fmt_credits(bal['expired_credits'])}</code>"])

    rich = [
        "<h1>AI Status &amp; Credit Balance</h1>",
        "<p>Shared across <code>/ask</code> and <code>/caca</code>.</p>",
        "<hr/>",
        "<h3>Account Summary</h3>",
        _rich_table(["Field", "Value"], summary_rows, right_last=True),
    ]

    plain = [
        "<b>AI CREDIT BALANCE</b>",
        "",
        f"<b>Status:</b> <code>{status_label}</code>",
        f"<b>Available:</b> <code>{credits_label}</code>" + ("" if is_owner or free_mode else " credits"),
        f"<b>Free tier today:</b> <code>{_fmt_credits(free_usage['credits_remaining'])} / {_fmt_credits(free_usage['credits_limit'])} cr left</code>",
        f"<b>Daily reset:</b> {_fmt_wib(free_usage['resets_at'])}",
        f"<b>Premium:</b> {prem_plain}",
    ]
    if not is_owner and not free_mode:
        if bal["reserved_credits"]:
            plain.append(f"<b>In use (reserved):</b> <code>{_fmt_credits(bal['reserved_credits'])}</code> credits")
        if bal["expired_credits"]:
            plain.append(f"<b>Expired:</b> <code>{_fmt_credits(bal['expired_credits'])}</code> credits (unusable)")
    plain.append("")

    lots = bal["active_lots"]
    if lots:
        lot_rows = [
            [
                f"#{idx}",
                f"<code>{_fmt_credits(lot['credit_remaining'])}</code> / {_fmt_credits(lot['credit_total'])}",
                f"<b>{_fmt_days(lot['expires_at'])}</b> ({_tg_time(lot['expires_at'])})",
            ]
            for idx, lot in enumerate(lots[:10], start=1)
        ]
        rich.append("<h3>Active Credit Lots</h3>")
        rich.append(_rich_table(["Lot", "Remaining", "Expires"], lot_rows, right_last=True))
        if len(lots) > 10:
            rich.append(f"<p><i>... and {len(lots) - 10} more lots</i></p>")

        plain.append("<b>Active credit lots</b>")
        for lot in lots[:10]:
            plain.append(
                f"• <code>{_fmt_credits(lot['credit_remaining'])}</code> cr "
                f"— expires in <b>{_fmt_days(lot['expires_at'])}</b> ({_fmt_wib(lot['expires_at'])})"
            )
        if len(lots) > 10:
            plain.append(f"<i>... and {len(lots) - 10} more lots</i>")
        plain.append("")
    else:
        if is_owner:
            msg_note = "No purchased credit lots. Owner access does not need any."
        elif free_mode:
            msg_note = "No purchased credit lots. Free access is currently active."
        elif free_usage["credits_remaining"] >= bill.MIN_CREDITS_TO_CHAT:
            msg_note = "No purchased credit lots yet. Your daily free credits still cover a few chats."
        else:
            msg_note = "No active credit and today's free tier is used up. Top up or come back after 00:00 WIB."
        rich.append(f"<p><i>{html.escape(msg_note)}</i></p>")
        plain.append(f"<i>{html.escape(msg_note)}</i>")

    pricing = bill.get_pricing()
    rate_rows = [
        ["Exchange Rate", f"<code>Rp 1 = {pricing['rate_credit_per_rupiah']} credits</code>"],
        ["Token Pricing", f"<code>{pricing['rate_input_token']} in / {pricing['rate_output_token']} out cr/token</code>"],
        ["Applies To", "<code>/ask</code> and <code>/caca</code>"],
    ]
    rich.extend([
        "<h3>Rates &amp; Usage</h3>",
        _rich_table(["Rule", "Detail"], rate_rows, right_last=True),
        "<aside>Credits consume from the soonest-expiring lot first (FEFO). "
        "Every top-up also grants Premium for the purchased duration.</aside>",
        "<footer>KiyoshiBot AI Billing</footer>",
    ])
    plain.extend([
        "",
        f"<b>Rate:</b> <code>Rp 1 = {pricing['rate_credit_per_rupiah']} credits</code>",
        f"<b>AI usage:</b> input {pricing['rate_input_token']} cr/token, output {pricing['rate_output_token']} cr/token",
    ])
    return "".join(rich), "\n".join(plain)


def _balance_text(user_id: int) -> str:
    return _balance_rich(user_id)[1]


async def reply_no_credit(context: ContextTypes.DEFAULT_TYPE, msg, *, source: str = "caca"):
    uid = msg.from_user.id
    total_expired = 0
    free_usage = {
        "credits_used": bill.FREE_DAILY_CREDITS,
        "credits_limit": bill.FREE_DAILY_CREDITS,
        "credits_remaining": 0,
        "resets_at": bill.next_free_reset(),
    }
    try:
        bal = await asyncio.to_thread(bill.get_user_balance, uid)
        total_expired = bal.get("expired_credits", 0)
        free_usage = await asyncio.to_thread(bill.get_free_usage, uid)
    except Exception as e:
        log.warning("Balance read for no-credit notice failed | err=%r", e)

    rows = [
        ["Free Tier Today", f"<code>{_fmt_credits(free_usage['credits_remaining'])} / {_fmt_credits(free_usage['credits_limit'])} cr left</code>"],
        ["Daily Reset", _tg_time(free_usage["resets_at"])],
        ["Active Credits", "<code>0</code>"],
    ]
    if total_expired:
        rows.append(["Expired Credits", f"<code>{_fmt_credits(total_expired)}</code>"])
    rows.append(["Top-Up Bonus", "<b>Includes Premium for package validity</b>"])

    title = "AI Credit Exhausted"
    reset_note = f"Daily free credits reset at 00:00 WIB ({_fmt_wib(free_usage['resets_at'])})."
    lead = (
        f"Today's free credits and your Caca credits are used up. {reset_note} "
        "Top up via QRIS to keep going now."
        if source == "caca"
        else f"Today's free credits and your AI credits are used up. {reset_note} "
        "Top up via QRIS to keep using /ask and /caca now."
    )
    rich = (
        f"<h1>{title}</h1>"
        f"<p>{html.escape(lead)}</p>"
        "<hr/>"
        + _rich_table(["Status", "Value"], rows, right_last=True)
        + "<aside>Use /aitopup to buy credits or /aisaldo to view your account details.</aside>"
        "<footer>KiyoshiBot AI Billing</footer>"
    )
    plain_lines = [
        f"<b>{title}</b>",
        "",
        html.escape(lead),
        "",
        f"• <b>Free credits today:</b> <code>{_fmt_credits(free_usage['credits_remaining'])} / {_fmt_credits(free_usage['credits_limit'])} left</code>",
        f"• <b>Daily reset:</b> {_fmt_wib(free_usage['resets_at'])}",
    ]
    if total_expired:
        plain_lines.append(f"• <b>Expired Credits:</b> <code>{_fmt_credits(total_expired)}</code>")
    plain_lines.extend(["", "Use <code>/aitopup</code> or tap a button below."])
    plain = "\n".join(plain_lines)

    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Buy AI Credits", callback_data="aibill:new"),
            InlineKeyboardButton("Check Status", callback_data="aibill:bal"),
        ]
    ])
    sent = await send_rich(
        context.bot,
        msg.chat_id,
        rich,
        plain,
        kb,
        reply_to_message_id=msg.message_id,
        message_thread_id=getattr(msg, "message_thread_id", None),
    )
    mid = _msg_id(sent)
    if mid and msg.from_user:
        register_message_owner(msg.chat_id, mid, msg.from_user.id)
    return sent


async def aitopup_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return

    if chat.type in ("group", "supergroup") or int(chat.id) < 0:
        rich = (
            "<h1>Buy AI Credits</h1>"
            "<p>Open a private chat with the bot to choose a package and generate your QRIS invoice safely.</p>"
            "<aside>Credits work on both /ask and /caca, and every purchase unlocks Premium.</aside>"
            "<footer>KiyoshiBot AI Billing</footer>"
        )
        plain = (
            "<b>Buy AI Credits</b>\n\n"
            "Continue in direct message to create your private QRIS invoice safely."
        )
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("Open Top-up in DM", callback_data=f"aibill:open:{user.id}")
        ]])
        return await send_rich(
            context.bot,
            chat.id,
            rich,
            plain,
            kb,
            reply_to_message_id=msg.message_id,
            message_thread_id=getattr(msg, "message_thread_id", None),
        )

    rich, plain = _packages_rich(user.id)
    sent = await send_rich(
        context.bot,
        chat.id,
        rich,
        plain,
        _packages_keyboard(),
        reply_to_message_id=msg.message_id,
    )
    mid = _msg_id(sent)
    if mid:
        try:
            register_message_owner(chat.id, mid, user.id)
        except Exception as e:
            log.debug("register owner failed | err=%r", e)


async def aisaldo_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user:
        return
    rich, plain = _balance_rich(user.id)
    sent = await send_rich(
        context.bot,
        msg.chat_id,
        rich,
        plain,
        _balance_keyboard(),
        reply_to_message_id=msg.message_id,
        message_thread_id=getattr(msg, "message_thread_id", None),
    )
    mid = _msg_id(sent)
    if mid:
        try:
            register_message_owner(msg.chat_id, mid, user.id)
        except Exception as e:
            log.debug("register owner failed | err=%r", e)


async def freeai_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user or int(user.id) not in OWNER_ID:
        return

    args = [a.lower() for a in (context.args or [])]
    current = bill.is_freeai_enabled()

    if not args or args[0] not in ("enable", "disable", "status"):
        rich = (
            "<h1>Free AI Access</h1>"
            + _rich_table(
                ["Setting", "Value"],
                [
                    ["Current State", f"<code>{'ENABLED' if current else 'DISABLED'}</code>"],
                    ["Enable", "<code>/freeai enable</code>"],
                    ["Disable", "<code>/freeai disable</code>"],
                    ["Check Status", "<code>/freeai status</code>"],
                ],
                right_last=True,
            )
            + "<aside>Disabling free access keeps existing purchased credit lots untouched.</aside>"
            "<footer>KiyoshiBot AI Billing</footer>"
        )
        plain = (
            "<b>Free AI Access</b>\n\n"
            f"<b>Status:</b> <code>{'ENABLED' if current else 'DISABLED'}</code>\n\n"
            "<code>/freeai enable</code> — free access for everyone\n"
            "<code>/freeai disable</code> — back to paid credit mode\n"
            "<code>/freeai status</code> — show current status"
        )
        return await send_rich(context.bot, msg.chat_id, rich, plain, reply_to_message_id=msg.message_id)

    if args[0] == "status":
        state = "ENABLED" if current else "DISABLED"
        return await send_rich(
            context.bot,
            msg.chat_id,
            f"<h1>Free AI Access</h1><p>Current state: <code>{state}</code></p>",
            f"<b>Free AI access:</b> <code>{state}</code>",
            reply_to_message_id=msg.message_id,
        )

    enabled = args[0] == "enable"
    try:
        bill.set_freeai_enabled(enabled)
    except Exception as e:
        log.error("Failed to set freeai | err=%r", e)
        return await send_rich(
            context.bot,
            msg.chat_id,
            "<h1>Free AI Access</h1><p>Failed to update the setting.</p>",
            "<b>Failed to update the setting.</b>",
            reply_to_message_id=msg.message_id,
        )

    state = "ENABLED" if enabled else "DISABLED"
    note = (
        "Everyone can use /ask and /caca without spending credits."
        if enabled else
        "AI is back to credit/free-trial mode. Existing credit lots are untouched."
    )
    log.info("FreeAI %s by owner | user_id=%s", state, user.id)
    return await send_rich(
        context.bot,
        msg.chat_id,
        f"<h1>Free AI Access: {state}</h1><p>{html.escape(note)}</p><footer>KiyoshiBot AI Billing</footer>",
        f"<b>Free AI access is now {state}.</b>\n\n{html.escape(note)}",
        reply_to_message_id=msg.message_id,
    )


async def addcredit_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user or int(user.id) not in OWNER_ID:
        return

    from handlers.moderation.helpers import (
        display_name,
        display_name_from_token,
        mention_html,
        reply_in_topic,
        resolve_target_user_id,
        resolve_target_user_obj_for_display,
        resolve_user_obj_for_display_by_id,
    )

    args = context.args or []
    has_reply = bool(msg.reply_to_message and msg.reply_to_message.from_user)

    target_token: str | None = None
    amount_token: str | None = None
    days_token: str | None = None

    if has_reply:
        if not args:
            return await reply_in_topic(
                msg,
                "<b>Add AI Credit (via Reply)</b>\n\n"
                "Usage:\n"
                "<code>/addcredit &lt;credits&gt; [days]</code>\n\n"
                "Example: <code>/addcredit 300000</code>",
                parse_mode="HTML",
            )
        amount_token = args[0]
        if len(args) > 1:
            days_token = args[1]
    else:
        if len(args) < 2:
            return await reply_in_topic(
                msg,
                "<b>Add AI Credit</b>\n\n"
                "Usage:\n"
                "• Reply: <code>/addcredit &lt;credits&gt; [days]</code>\n"
                "• Target: <code>/addcredit &lt;@username | user_id&gt; &lt;credits&gt; [days]</code>\n\n"
                "Examples:\n"
                "<code>/addcredit @username 300000</code>\n"
                "<code>/addcredit 123456789 300000 30</code>",
                parse_mode="HTML",
            )
        target_token = args[0]
        amount_token = args[1]
        if len(args) > 2:
            days_token = args[2]

    target_id = await resolve_target_user_id(update, context, target_token)
    if not target_id:
        return await reply_in_topic(
            msg,
            "Could not resolve the target user. Send numeric ID or @username, or reply to their message.",
            parse_mode="HTML",
        )

    try:
        clean_amt = str(amount_token).replace(".", "").replace(",", "").strip()
        credits = int(clean_amt)
        if credits <= 0:
            raise ValueError
    except Exception:
        return await reply_in_topic(
            msg,
            "Invalid credit amount. Must be a positive integer, e.g. <code>300000</code>.",
            parse_mode="HTML",
        )

    days = 30
    if days_token:
        try:
            days = int(days_token)
            if days <= 0:
                raise ValueError
        except Exception:
            return await reply_in_topic(
                msg,
                "Invalid duration days. Must be positive, e.g. <code>30</code>.",
                parse_mode="HTML",
            )

    try:
        res = bill.admin_add_credit(
            admin_id=user.id,
            target_user_id=target_id,
            credits=credits,
            duration_days=days,
            reason="owner /addcredit",
            extend_latest_lot=True,
        )
    except Exception as e:
        log.error("Failed /addcredit | err=%r", e)
        return await reply_in_topic(msg, f"Failed to add credit: {html.escape(str(e))}")

    obj = await resolve_target_user_obj_for_display(update, context, target_token)
    if not obj:
        obj = await resolve_user_obj_for_display_by_id(update, context, int(target_id))
    name = display_name(obj) or display_name_from_token(target_token) or str(target_id)
    who = mention_html(int(target_id), name)

    bal = bill.get_user_balance(target_id)
    action_note = "added to existing lot" if res.get("extended_existing") else f"new lot (ID: {res.get('lot_id')})"

    log.info("/addcredit success | admin=%s target=%s credits=%s lot=%s",
             user.id, target_id, credits, res.get("lot_id"))

    rich = (
        "<h1>AI Credit Added</h1>"
        + _rich_table(
            ["Field", "Value"],
            [
                ["User", f"{who} (<code>{target_id}</code>)"],
                ["Added", f"<code>{_fmt_credits(credits)}</code> credits"],
                ["Validity", f"<code>{days} days</code> ({html.escape(action_note)})"],
                ["Total Balance", f"<code>{_fmt_credits(bal['available_credits'])}</code> credits"],
            ],
            right_last=True,
        )
        + "<footer>KiyoshiBot AI Billing</footer>"
    )
    plain = (
        "<b>Credit Added</b>\n\n"
        f"<b>User:</b> {who} (<code>{target_id}</code>)\n"
        f"<b>Added:</b> <code>{_fmt_credits(credits)}</code> credits\n"
        f"<b>Validity:</b> <code>{days} days</code> ({action_note})\n"
        f"<b>Total balance now:</b> <code>{_fmt_credits(bal['available_credits'])}</code> credits"
    )
    return await send_rich(
        context.bot,
        msg.chat_id,
        rich,
        plain,
        reply_to_message_id=msg.message_id,
        message_thread_id=getattr(msg, "message_thread_id", None),
    )


async def aiadmin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user or int(user.id) not in OWNER_ID:
        return

    args = context.args or []
    if args and args[0].lower() == "grant":
        if len(args) < 5:
            return await send_rich(
                context.bot,
                msg.chat_id,
                "<h1>AI Admin Grant</h1><p>Usage: <code>/aiadmin grant &lt;user_id&gt; &lt;credits&gt; &lt;days&gt; &lt;reason&gt;</code></p>",
                "<b>Usage:</b> <code>/aiadmin grant &lt;user_id&gt; &lt;credits&gt; &lt;days&gt; &lt;reason&gt;</code>",
                reply_to_message_id=msg.message_id,
            )
        try:
            target = int(args[1])
            credits = int(args[2])
            days = int(args[3])
            reason = " ".join(args[4:]).strip() or "manual grant"
            if credits <= 0 or days <= 0:
                raise ValueError("credits/days must be positive")
        except ValueError:
            return await send_rich(
                context.bot,
                msg.chat_id,
                "<h1>AI Admin Grant</h1><p>Invalid numbers.</p>",
                "<b>Invalid numbers.</b>",
                reply_to_message_id=msg.message_id,
            )

        try:
            lot_id = bill.admin_grant_credit(user.id, target, credits, days, reason)
        except Exception as e:
            log.error("Admin grant failed | err=%r", e)
            return await send_rich(
                context.bot,
                msg.chat_id,
                "<h1>AI Admin Grant</h1><p>Grant failed.</p>",
                "<b>Grant failed.</b>",
                reply_to_message_id=msg.message_id,
            )

        rich = (
            "<h1>AI Credit Granted</h1>"
            + _rich_table(
                ["Field", "Value"],
                [
                    ["User ID", f"<code>{target}</code>"],
                    ["Credits", f"<code>{_fmt_credits(credits)}</code>"],
                    ["Duration", f"<code>{days} days</code>"],
                    ["Lot ID", f"<code>{lot_id}</code>"],
                    ["Reason", html.escape(reason)],
                ],
                right_last=True,
            )
            + "<footer>KiyoshiBot AI Billing</footer>"
        )
        plain = (
            "<b>Credit granted</b>\n\n"
            f"<b>User:</b> <code>{target}</code>\n"
            f"<b>Credits:</b> <code>{_fmt_credits(credits)}</code>\n"
            f"<b>Days:</b> <code>{days}</code>\n"
            f"<b>Lot ID:</b> <code>{lot_id}</code>\n"
            f"<b>Reason:</b> {html.escape(reason)}"
        )
        return await send_rich(context.bot, msg.chat_id, rich, plain, reply_to_message_id=msg.message_id)

    ov = bill.get_admin_overview()
    free_state = "ENABLED" if ov["freeai_enabled"] else "DISABLED"
    rich = (
        "<h1>AI Billing Overview</h1>"
        f"<p>Global Free Access (<code>/freeai</code>): <code>{free_state}</code></p>"
        "<hr/>"
        "<h3>Invoices &amp; Revenue</h3>"
        + _rich_table(
            ["Metric", "Value"],
            [
                ["Total Invoices", f"<code>{ov['total_invoices']}</code>"],
                ["Paid / Pending", f"<code>{ov['paid_invoices']}</code> / <code>{ov['pending_invoices']}</code>"],
                ["Gross (Paid)", f"<code>{_fmt_rp(ov['total_gross'])}</code>"],
                ["Net Revenue", f"<code>{_fmt_rp(ov['total_net'])}</code>"],
                ["Gateway Fee", f"<code>{_fmt_rp(ov['total_fees'])}</code>"],
            ],
            right_last=True,
        )
        + "<h3>Credits &amp; Tokens</h3>"
        + _rich_table(
            ["Metric", "Value"],
            [
                ["Credits Issued", f"<code>{_fmt_credits(ov['total_credits_issued'])}</code>"],
                ["Credits Used", f"<code>{_fmt_credits(ov['total_credits_used'])}</code>"],
                ["Billed Usage", f"<code>{_fmt_credits(ov['total_billed_credits'])}</code>"],
                ["Total Tokens", f"<code>{_fmt_credits(ov['total_tokens_consumed'])}</code>"],
            ],
            right_last=True,
        )
        + "<aside>Manual grant: <code>/aiadmin grant &lt;user_id&gt; &lt;credits&gt; &lt;days&gt; &lt;reason&gt;</code></aside>"
        "<footer>KiyoshiBot AI Billing</footer>"
    )
    plain = (
        "<b>AI BILLING OVERVIEW</b>\n\n"
        f"<b>Free access:</b> <code>{free_state}</code>\n\n"
        "<b>Invoices</b>\n"
        f"• Total: <code>{ov['total_invoices']}</code> | Paid: <code>{ov['paid_invoices']}</code> | Pending: <code>{ov['pending_invoices']}</code>\n\n"
        "<b>Revenue (paid)</b>\n"
        f"• Gross: <code>{_fmt_rp(ov['total_gross'])}</code> | Net: <code>{_fmt_rp(ov['total_net'])}</code> | Fee: <code>{_fmt_rp(ov['total_fees'])}</code>\n\n"
        "<b>Credits &amp; Tokens</b>\n"
        f"• Issued: <code>{_fmt_credits(ov['total_credits_issued'])}</code> | Used: <code>{_fmt_credits(ov['total_credits_used'])}</code> | Tokens: <code>{_fmt_credits(ov['total_tokens_consumed'])}</code>\n\n"
        "<code>/aiadmin grant &lt;user_id&gt; &lt;credits&gt; &lt;days&gt; &lt;reason&gt;</code>"
    )
    return await send_rich(context.bot, msg.chat_id, rich, plain, reply_to_message_id=msg.message_id)


async def aibill_text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from telegram.ext import ApplicationHandlerStop

    msg = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not msg or not user or not chat:
        return

    flow = _CUSTOM_FLOW.get(int(chat.id))
    if not flow or flow.get("user_id") != int(user.id) or flow.get("stage") != "amount":
        return

    if time.time() - flow.get("created_at", 0) > CUSTOM_FLOW_TTL:
        _CUSTOM_FLOW.pop(int(chat.id), None)
        await send_rich(
            context.bot,
            chat.id,
            "<h1>Custom Top-Up Timed Out</h1><p>Start again with /aitopup.</p>",
            "<b>Custom top-up timed out.</b> Start again with /aitopup.",
            reply_to_message_id=msg.message_id,
        )
        raise ApplicationHandlerStop

    try:
        amount = parse_custom_amount(msg.text or "")
    except ValueError as e:
        pricing = bill.get_pricing()
        min_s = _fmt_rp(pricing["custom_min"])
        max_s = _fmt_rp(pricing["custom_max"])
        await send_rich(
            context.bot,
            chat.id,
            (
                "<h1>Invalid Amount</h1>"
                f"<p>{html.escape(str(e))}</p>"
                f"<aside>Send a whole rupiah amount between <code>{min_s}</code> and <code>{max_s}</code>, "
                "or run /aitopup to restart.</aside>"
            ),
            (
                f"<b>Invalid amount</b>\n\n{html.escape(str(e))}\n\n"
                f"Send a whole rupiah amount between <code>{min_s}</code> and <code>{max_s}</code>, "
                "or /aitopup to restart."
            ),
            reply_to_message_id=msg.message_id,
        )
        raise ApplicationHandlerStop

    flow.update({"stage": "duration", "amount": amount, "created_at": time.time()})
    base = amount * bill.get_pricing()["rate_credit_per_rupiah"]
    rich = (
        "<h1>Choose Validity</h1>"
        "<p>Pick how long this credit lot and its included Premium stay active.</p>"
        "<hr/>"
        + _rich_table(
            ["Item", "Value"],
            [
                ["Amount", f"<code>{_fmt_rp(amount)}</code>"],
                ["Credit", f"<code>{_fmt_credits(base)}</code> (no preset bonus)"],
            ],
            right_last=True,
        )
        + "<footer>KiyoshiBot AI Billing</footer>"
    )
    plain = (
        "<b>Choose validity</b>\n\n"
        f"<b>Amount:</b> <code>{_fmt_rp(amount)}</code>\n"
        f"<b>Credit:</b> <code>{_fmt_credits(base)}</code> (no preset bonus)\n\n"
        "Pick how long this credit lot stays valid."
    )
    sent = await send_rich(
        context.bot,
        chat.id,
        rich,
        plain,
        _duration_keyboard(amount),
        reply_to_message_id=msg.message_id,
    )
    mid = _msg_id(sent)
    if mid:
        try:
            register_message_owner(chat.id, mid, user.id)
        except Exception as e:
            log.debug("register owner failed | err=%r", e)
    raise ApplicationHandlerStop


def _job_name(short_id: str) -> str:
    return f"poll_aibill:{short_id}"


def _stop_polling(context: ContextTypes.DEFAULT_TYPE, short_id: str):
    jq = getattr(context.application, "job_queue", None)
    if not jq:
        return
    removed = False
    for job in jq.get_jobs_by_name(_job_name(short_id)):
        job.schedule_removal()
        removed = True
    if removed:
        _CHECK_LOCKS.pop(short_id, None)


async def _edit_invoice_pending(
    bot,
    inv: dict,
    rich_html: str,
    plain_html: str,
    markup: InlineKeyboardMarkup,
):
    short_id = inv["short_id"]
    fid = _QR_FILE_IDS.get(short_id)
    if fid:
        payload: dict = {
            "chat_id": inv["chat_id"],
            "message_id": inv["message_id"],
            "rich_message": {
                "html": f'<img src="tg://photo?id=qr"/>{rich_html}',
                "media": [{"id": "qr", "media": {"type": "photo", "media": fid}}],
            },
            "reply_markup": markup.to_dict(),
        }
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                return await bot.do_api_request("editMessageText", payload)
        except Exception as e:
            if is_message_not_modified(e):
                return None
            log.debug("editMessageText rich invoice fallback | short_id=%s err=%r", short_id, e)
    try:
        return await bot.edit_message_caption(
            chat_id=inv["chat_id"],
            message_id=inv["message_id"],
            caption=plain_html,
            parse_mode="HTML",
            reply_markup=markup if markup is not None else InlineKeyboardMarkup([]),
        )
    except Exception:
        return None


async def _edit_invoice_closed(
    bot,
    inv: dict,
    rich_html: str,
    plain_html: str,
    markup: InlineKeyboardMarkup | None = None,
):
    short_id = inv["short_id"]
    _QR_FILE_IDS.pop(short_id, None)
    payload: dict = {
        "chat_id": inv["chat_id"],
        "message_id": inv["message_id"],
        "rich_message": {"html": rich_html},
        "reply_markup": markup.to_dict() if markup is not None else {"inline_keyboard": []},
    }
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return await bot.do_api_request("editMessageText", payload)
    except Exception as e:
        if is_message_not_modified(e):
            return None
        log.debug("editMessageText closed invoice fallback | short_id=%s err=%r", short_id, e)
    try:
        return await bot.edit_message_caption(
            chat_id=inv["chat_id"],
            message_id=inv["message_id"],
            caption=plain_html,
            parse_mode="HTML",
            reply_markup=markup,
        )
    except Exception:
        try:
            return await bot.edit_message_text(
                chat_id=inv["chat_id"],
                message_id=inv["message_id"],
                text=plain_html,
                parse_mode="HTML",
                reply_markup=markup,
                disable_web_page_preview=True,
            )
        except Exception:
            return None


async def _close_as_paid(context: ContextTypes.DEFAULT_TYPE, inv: dict):
    short_id = inv["short_id"]
    newly = bill.fulfill_payment(short_id)
    _stop_polling(context, short_id)

    lot_expiry = time.time() + int(inv["duration_days"]) * 86400
    rich, plain = _success_rich(inv, lot_expiry)
    await _edit_invoice_closed(context.bot, inv, rich, plain)

    if newly:
        log.info("AI credit + Premium issued | user_id=%s trx_id=%s credits=%s days=%s",
                 inv["user_id"], inv["trx_id"], inv["credit_total"], inv["duration_days"])

    await pay_notify.notify_owner_event(
        context.bot, "ai", "success",
        user_id=inv["user_id"], trx_id=inv["trx_id"], amount=inv["amount"],
        base_amount=inv.get("base_amount"), fee_amount=inv.get("gateway_fee"),
        details={
            "Package": "Custom amount" if inv.get("is_custom") else "Preset package",
            "Credits": _fmt_credits(inv["credit_total"]),
            "Validity": f"{inv['duration_days']} days (+ Premium)",
            "Reference": short_id,
        },
    )


async def _close_as_expired(context: ContextTypes.DEFAULT_TYPE, inv: dict):
    short_id = inv["short_id"]
    bill.set_invoice_status(short_id, "EXPIRED")
    _stop_polling(context, short_id)
    await pay_notify.notify_owner_event(
        context.bot, "ai", "expired",
        user_id=inv["user_id"], trx_id=inv["trx_id"], amount=inv["amount"],
        base_amount=inv.get("base_amount"), fee_amount=inv.get("gateway_fee"),
        details={
            "Package": "Custom amount" if inv.get("is_custom") else "Preset package",
            "Credits": _fmt_credits(inv["credit_total"]),
            "Reference": short_id,
            "Reason": "5-minute payment window ended",
        },
    )
    rich, plain = _expired_rich(inv)
    await _edit_invoice_closed(
        context.bot,
        inv,
        rich,
        plain,
        InlineKeyboardMarkup([[InlineKeyboardButton("Top up again", callback_data="aibill:new")]]),
    )


async def _poll_job(context: ContextTypes.DEFAULT_TYPE):
    data = context.job.data or {}
    short_id = data.get("short_id")
    if not short_id:
        context.job.schedule_removal()
        return

    inv = bill.get_invoice(short_id)
    if not inv or inv["status"] in ("PAID", "EXPIRED", "CANCELLED"):
        _QR_FILE_IDS.pop(short_id, None)
        context.job.schedule_removal()
        return

    now = time.time()
    if now >= inv["deadline"]:
        await _close_as_expired(context, inv)
        return

    async with _lock(short_id):
        fresh = bill.get_invoice(short_id)
        if not fresh or fresh["status"] != "PENDING":
            context.job.schedule_removal()
            return
        try:
            res = await kiyoshipay.check_payment(trx_id=fresh["trx_id"] or fresh["qris_id"])
        except Exception as e:
            log.warning("AI payment poll failed, keeping status | short_id=%s err=%r", short_id, e)
            return
        if res.get("paid") or res.get("status") == "PAID":
            await _close_as_paid(context, fresh)
            return
        if res.get("status") == "EXPIRED":
            await _close_as_expired(context, fresh)
            return
        rich, plain = _invoice_rich(fresh, "PENDING", now)
        await _edit_invoice_pending(
            context.bot,
            fresh,
            rich,
            plain,
            _invoice_keyboard(short_id, fresh.get("qr_url")),
        )


async def _create_invoice(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    user_id: int,
    chat_id: int,
    amount: int,
    credit_base: int,
    credit_bonus: int,
    credit_total: int,
    duration_days: int,
    is_custom: bool,
    status_msg=None,
):
    msg = update.effective_message
    if not msg and status_msg is None:
        return

    if not kiyoshipay.configured():
        rich = "<h1>Payment Error</h1><p>Payment gateway is not configured. Contact the bot owner.</p>"
        plain = "<b>Payment gateway is not configured.</b>\nPlease contact the bot owner."
        if status_msg:
            return await edit_rich(context.bot, chat_id, status_msg.message_id, rich, plain)
        return await send_rich(context.bot, chat_id, rich, plain, reply_to_message_id=msg.message_id)

    if status_msg is None:
        res_wait = await send_rich(
            context.bot,
            chat_id,
            "<p>Creating your QRIS invoice...</p>",
            "Creating your QRIS invoice...",
            reply_to_message_id=msg.message_id,
        )
        wait_mid = _msg_id(res_wait)
    else:
        wait_mid = status_msg.message_id

    try:
        data = await kiyoshipay.create_qris(amount, username=str(user_id))
    except Exception as e:
        log.error("Failed to create AI QRIS | err=%r", e)
        rich = f"<h1>Payment Failed</h1><p>Could not create the QRIS payment: <code>{html.escape(str(e))}</code></p>"
        plain = f"<b>Failed to create the QRIS payment.</b>\n<code>{html.escape(str(e))}</code>"
        if wait_mid:
            await edit_rich(context.bot, chat_id, wait_mid, rich, plain)
        return

    charged = int(data.get("amount") or amount)
    real_fee = int(
        data.get("fee_amount")
        if data.get("fee_amount") is not None
        else max(0, charged - amount)
    )
    now = time.time()
    short_id = secrets.token_hex(6)
    created_at = data.get("created_at") or now
    deadline = now + PAYMENT_DEADLINE_SEC

    bill.save_invoice(
        short_id=short_id,
        qris_id=data["qris_id"],
        trx_id=data.get("trx_id") or f"AI-{short_id.upper()}",
        user_id=user_id,
        chat_id=chat_id,
        amount=charged,
        base_amount=amount,
        gateway_fee=real_fee,
        fee_bps=0,
        credit_base=credit_base,
        credit_bonus=credit_bonus,
        credit_total=credit_total,
        duration_days=duration_days,
        is_custom=is_custom,
        created_at=created_at,
        deadline=deadline,
        qr_url=data.get("qr_url"),
    )

    inv = bill.get_invoice(short_id)
    rich, plain = _invoice_rich(inv, "PENDING", now)
    markup = _invoice_keyboard(short_id, data["qr_url"])

    qr_bytes = None
    if data.get("qris_string"):
        try:
            qr_bytes = _render_qr_png(data["qris_string"])
        except Exception as e:
            log.warning("Local QR render failed | err=%r", e)

    sent_mid = None
    if qr_bytes is not None:
        os.makedirs(TMP_DIR, exist_ok=True)
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(dir=TMP_DIR, prefix="aiqr_", suffix=".png", delete=False) as tf:
                tf.write(qr_bytes)
                tmp_path = tf.name
            res = await send_rich_with_media(
                context.bot,
                chat_id,
                [{"type": "photo", "path": tmp_path}],
                rich,
                markup,
            )
            sent_mid = _msg_id(res)
            fid = _extract_qr_file_id(res)
            if fid:
                _QR_FILE_IDS[short_id] = fid
            if wait_mid:
                try:
                    await context.bot.delete_message(chat_id=chat_id, message_id=wait_mid)
                except Exception:
                    pass
        except Exception as e:
            log.warning("send_rich_with_media failed, fallback send_photo | err=%r", e)
            try:
                sent = await context.bot.send_photo(
                    chat_id=chat_id,
                    photo=io.BytesIO(qr_bytes),
                    caption=plain,
                    parse_mode="HTML",
                    reply_markup=markup,
                )
                sent_mid = sent.message_id
                if wait_mid:
                    try:
                        await context.bot.delete_message(chat_id=chat_id, message_id=wait_mid)
                    except Exception:
                        pass
            except Exception as e2:
                log.warning("send_photo fallback failed | err=%r", e2)
        finally:
            if tmp_path and os.path.isfile(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    if sent_mid is None:
        rich_link = f'<p><b>Payment Page:</b> <a href="{html.escape(data["qr_url"], quote=True)}">Open Checkout</a></p>' + rich
        plain_link = f"<b>Payment Page:</b> {data['qr_url']}\n\n{plain}"
        if wait_mid:
            await edit_rich(context.bot, chat_id, wait_mid, rich_link, plain_link, markup)
            sent_mid = wait_mid
        else:
            res = await send_rich(context.bot, chat_id, rich_link, plain_link, markup)
            sent_mid = _msg_id(res)

    if sent_mid:
        bill.set_invoice_message_id(short_id, sent_mid)
        register_message_owner(chat_id, sent_mid, user_id)
        await pay_notify.notify_owner_event(
            context.bot, "ai", "new",
            user_id=user_id, trx_id=(inv or {}).get("trx_id") or data.get("trx_id"),
            amount=(inv or {}).get("amount") or data.get("amount"),
            base_amount=(inv or {}).get("base_amount") or amount,
            fee_amount=inv["gateway_fee"] if inv else real_fee,
            details={
                "Package": "Custom amount" if is_custom else "Preset package",
                "Credits": _fmt_credits(credit_total),
                "Validity": f"{duration_days} days (+ Premium)",
                "Reference": short_id,
            },
        )
        jq = getattr(context.application, "job_queue", None)
        if jq:
            for job in jq.get_jobs_by_name(_job_name(short_id)):
                job.schedule_removal()
            jq.run_repeating(
                _poll_job,
                interval=POLL_INTERVAL_SEC,
                first=POLL_INTERVAL_SEC,
                name=_job_name(short_id),
                data={"short_id": short_id, "chat_id": chat_id, "message_id": sent_mid, "user_id": user_id},
            )


async def _handle_aibill_new_or_menu(update: Update, context: ContextTypes.DEFAULT_TYPE, q, user):
    await q.answer()
    chat = update.effective_chat
    if chat and (chat.type in ("group", "supergroup") or int(chat.id) < 0):
        return await edit_rich(
            context.bot,
            chat.id,
            q.message.message_id,
            "<h1>Buy AI Credits</h1><p>Open the bot in DM to top up: /aitopup</p>",
            "<b>Buy AI Credits</b>\n\nOpen the bot in DM to top up: /aitopup",
        )
    rich, plain = _packages_rich(user.id)
    await edit_rich(context.bot, chat.id, q.message.message_id, rich, plain, _packages_keyboard())


async def _handle_aibill_custom(update: Update, context: ContextTypes.DEFAULT_TYPE, q, user):
    chat = update.effective_chat
    if not chat:
        return
    if chat.type in ("group", "supergroup") or int(chat.id) < 0:
        return await q.answer("Custom top-up must be done in private chat.", show_alert=True)
    _CUSTOM_FLOW[int(chat.id)] = {
        "user_id": int(user.id),
        "stage": "amount",
        "created_at": time.time(),
    }
    await q.answer()
    pricing = bill.get_pricing()
    min_s = _fmt_rp(pricing["custom_min"])
    max_s = _fmt_rp(pricing["custom_max"])
    rich = (
        "<h1>Custom AI Top-Up</h1>"
        "<p>Send the top-up amount in rupiah as a whole number.</p>"
        "<hr/>"
        + _rich_table(
            ["Limit", "Value"],
            [
                ["Minimum", f"<code>{min_s}</code>"],
                ["Maximum", f"<code>{max_s}</code>"],
                ["Rate", f"<code>Rp 1 = {bill.get_pricing()['rate_credit_per_rupiah']} credits</code>"],
            ],
            right_last=True,
        )
        + "<aside>Custom packages never receive preset credit bonuses, but still unlock Premium for the chosen duration.</aside>"
        "<footer>KiyoshiBot AI Billing</footer>"
    )
    plain = (
        "<b>CUSTOM TOP-UP</b>\n\n"
        "Send the top-up amount in rupiah (whole number).\n\n"
        f"<b>Minimum:</b> <code>{min_s}</code>\n"
        f"<b>Maximum:</b> <code>{max_s}</code>\n"
        f"<b>Rate:</b> <code>Rp 1 = {bill.get_pricing()['rate_credit_per_rupiah']} credit</code>\n\n"
        "<i>Custom packages never receive preset bonuses.</i>"
    )
    await edit_rich(
        context.bot,
        chat.id,
        q.message.message_id,
        rich,
        plain,
        InlineKeyboardMarkup([[InlineKeyboardButton("Cancel", callback_data="aibill:cancel")]]),
    )


async def _handle_aibill_pkg(context: ContextTypes.DEFAULT_TYPE, q, parts: list[str]):
    if len(parts) < 3:
        return await q.answer()
    try:
        key = int(parts[2])
    except ValueError:
        return await q.answer("Invalid package.", show_alert=True)
    pkg = bill.calculate_preset_package(key)
    if not pkg:
        return await q.answer("Unknown package.", show_alert=True)
    await q.answer()
    rich, plain = _summary_rich(pkg["price"], pkg["base"], pkg["bonus"], pkg["total"], pkg["days"], False)
    await edit_rich(
        context.bot,
        q.message.chat_id,
        q.message.message_id,
        rich,
        plain,
        _confirm_keyboard(key, pkg["days"], False),
    )


async def _handle_aibill_dur(context: ContextTypes.DEFAULT_TYPE, q, parts: list[str]):
    if len(parts) < 4:
        return await q.answer()
    try:
        amount = int(parts[2])
        days = int(parts[3])
    except ValueError:
        return await q.answer("Invalid selection.", show_alert=True)
    try:
        pkg = bill.calculate_custom_package(amount, days)
    except ValueError as e:
        return await q.answer(str(e), show_alert=True)
    await q.answer()
    rich, plain = _summary_rich(pkg["price"], pkg["base"], pkg["bonus"], pkg["total"], pkg["days"], True)
    await edit_rich(
        context.bot,
        q.message.chat_id,
        q.message.message_id,
        rich,
        plain,
        _confirm_keyboard(pkg["price"], pkg["days"], True),
    )


async def _handle_aibill_ok(update: Update, context: ContextTypes.DEFAULT_TYPE, q, user, parts: list[str]):
    if len(parts) < 5:
        return await q.answer("Invalid order.", show_alert=True)
    kind, amount_s, days_s = parts[2], parts[3], parts[4]
    try:
        amount = int(amount_s)
        days = int(days_s)
    except ValueError:
        return await q.answer("Invalid order.", show_alert=True)

    if kind == "p":
        pkg = bill.calculate_preset_package(amount)
        if not pkg:
            return await q.answer("Unknown package.", show_alert=True)
        if days != pkg["days"]:
            return await q.answer("Package duration mismatch.", show_alert=True)
        amount = pkg["price"]
        base, bonus, total, duration = pkg["base"], pkg["bonus"], pkg["total"], pkg["days"]
        is_custom = False
    elif kind == "c":
        try:
            pkg = bill.calculate_custom_package(amount, days)
        except ValueError as e:
            return await q.answer(str(e), show_alert=True)
        base, bonus, total, duration = pkg["base"], pkg["bonus"], pkg["total"], pkg["days"]
        is_custom = True
    else:
        return await q.answer("Invalid order kind.", show_alert=True)

    chat = update.effective_chat
    if not chat:
        return await q.answer()
    if chat.type in ("group", "supergroup") or int(chat.id) < 0:
        return await q.answer("Payment must be created in private chat.", show_alert=True)

    _CUSTOM_FLOW.pop(int(chat.id), None)
    await q.answer()
    await edit_rich(
        context.bot,
        chat.id,
        q.message.message_id,
        "<p><b>Creating your QRIS invoice...</b></p>",
        "<b>Creating your QRIS invoice...</b>",
    )
    return await _create_invoice(
        update, context,
        user_id=int(user.id), chat_id=int(chat.id),
        amount=amount, credit_base=base, credit_bonus=bonus,
        credit_total=total, duration_days=duration, is_custom=is_custom,
        status_msg=q.message,
    )


async def _handle_aibill_invoice_action(context: ContextTypes.DEFAULT_TYPE, q, user, action: str, parts: list[str]):
    if len(parts) < 3:
        return await q.answer()
    short_id = parts[2]
    inv = bill.get_invoice(short_id)
    if not inv:
        return await q.answer("Invoice not found.", show_alert=True)
    if int(user.id) != int(inv["user_id"]):
        return await q.answer("This payment does not belong to you.", show_alert=True)

    if action == "can":
        _stop_polling(context, short_id)
        if inv["status"] == "PENDING":
            try:
                await kiyoshipay.cancel_payment(inv["qris_id"] or inv["trx_id"])
            except Exception as e:
                log.debug("Remote cancel failed | short_id=%s err=%r", short_id, e)
            bill.set_invoice_status(short_id, "CANCELLED")
            await pay_notify.notify_owner_event(
                context.bot, "ai", "cancelled",
                user_id=inv["user_id"], trx_id=inv["trx_id"], amount=inv["amount"],
                base_amount=inv.get("base_amount"), fee_amount=inv.get("gateway_fee"),
                details={
                    "Package": "Custom amount" if inv.get("is_custom") else "Preset package",
                    "Credits": _fmt_credits(inv["credit_total"]),
                    "Reference": short_id,
                },
            )
        await q.answer("Invoice cancelled.")
        await _edit_invoice_closed(
            context.bot,
            inv,
            "<h1>Payment Cancelled</h1><p>No credit or Premium was issued.</p><footer>KiyoshiBot AI Billing</footer>",
            "<b>PAYMENT CANCELLED</b>\n\nNo credit was issued.",
        )
        return

    if inv["status"] == "PAID":
        return await q.answer("Payment already confirmed. Credit issued.", show_alert=True)

    now = time.time()
    if now >= inv["deadline"]:
        await _close_as_expired(context, inv)
        return await q.answer("Invoice expired.", show_alert=True)

    async with _lock(short_id):
        try:
            res = await kiyoshipay.check_payment(trx_id=inv["trx_id"] or inv["qris_id"])
        except Exception as e:
            log.warning("Manual AI check failed | short_id=%s err=%r", short_id, e)
            return await q.answer(f"Could not check the payment status: {e}", show_alert=True)

        if res.get("paid") or res.get("status") == "PAID":
            await _close_as_paid(context, inv)
            return await q.answer("Payment received. Credits and Premium added.", show_alert=True)
        if res.get("status") == "EXPIRED":
            await _close_as_expired(context, inv)
            return await q.answer("Invoice expired.", show_alert=True)

        remaining = max(0, int(inv["deadline"] - now))
        rem_m, rem_s = divmod(remaining, 60)
        rich, plain = _invoice_rich(inv, "PENDING", now)
        await _edit_invoice_pending(
            context.bot,
            inv,
            rich,
            plain,
            _invoice_keyboard(short_id, inv.get("qr_url")),
        )
        return await q.answer(f"Status: PENDING. Time left {rem_m:02d}:{rem_s:02d}.", show_alert=False)


async def aibill_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or not q.data:
        return
    user = update.effective_user
    if not user:
        return

    parts = q.data.split(":")
    action = parts[1] if len(parts) > 1 else ""

    if action == "open":
        target = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        if int(user.id) != target:
            return await q.answer("This is not your button.", show_alert=True)
        me = await context.bot.get_me()
        return await q.answer(url=f"https://t.me/{me.username or ''}?start=aitopup")

    if not q.message:
        return await q.answer()

    if not await guard_callback_owner(q):
        return

    if action in ("new", "menu"):
        return await _handle_aibill_new_or_menu(update, context, q, user)

    if action == "close":
        try:
            await q.message.delete()
        except Exception:
            pass
        return await q.answer()

    if action == "cancel":
        chat = update.effective_chat
        if chat:
            _CUSTOM_FLOW.pop(int(chat.id), None)
        await q.answer("Cancelled.")
        await edit_rich(
            context.bot,
            q.message.chat_id,
            q.message.message_id,
            "<h1>Top-Up Cancelled</h1><p>No invoice was created.</p>",
            "<b>Top-up cancelled.</b> No invoice was created.",
        )
        return

    if action == "bal":
        await q.answer()
        rich, plain = _balance_rich(user.id)
        await edit_rich(context.bot, q.message.chat_id, q.message.message_id, rich, plain, _balance_keyboard())
        return

    if action == "custom":
        return await _handle_aibill_custom(update, context, q, user)

    if action == "pkg":
        return await _handle_aibill_pkg(context, q, parts)

    if action == "dur":
        return await _handle_aibill_dur(context, q, parts)

    if action == "ok":
        return await _handle_aibill_ok(update, context, q, user, parts)

    if action in ("ref", "can"):
        return await _handle_aibill_invoice_action(context, q, user, action, parts)

    return await q.answer()


_PKG_TAGS = {3000: "3k", 5000: "5k", 10000: "10k", 20000: "20k", 30000: "30k"}
_PKG_ALIASES = {
    "1": 3000, "p1": 3000, "3k": 3000, "3rb": 3000, "3000": 3000,
    "2": 5000, "p2": 5000, "5k": 5000, "5rb": 5000, "5000": 5000,
    "3": 10000, "p3": 10000, "10k": 10000, "10rb": 10000, "10000": 10000,
    "4": 20000, "p4": 20000, "20k": 20000, "20rb": 20000, "20000": 20000,
    "5": 30000, "p5": 30000, "30k": 30000, "30rb": 30000, "30000": 30000,
}


def _resolve_pkg_key(raw: str) -> int | None:
    key = (raw or "").strip().lower().replace("rp", "").replace(".", "").replace(",", "").replace(" ", "")
    return _PKG_ALIASES.get(key)


def _parse_price_num(raw: str) -> int | None:
    text = (raw or "").strip().lower().replace("rp", "").replace("_", "").replace(" ", "")
    if not text:
        return None
    mult = 1
    if text.endswith("rb"):
        mult = 1000
        text = text[:-2]
    elif text.endswith("jt"):
        mult = 1000000
        text = text[:-2]
    elif text.endswith("k"):
        mult = 1000
        text = text[:-1]
    elif text.endswith("m"):
        mult = 1000000
        text = text[:-1]
    if mult > 1:
        try:
            return int(round(float(text.replace(",", ".")) * mult))
        except Exception:
            return None
    try:
        return int(text.replace(".", "").replace(",", ""))
    except Exception:
        return None


def _aiprice_overview_rich() -> tuple[str, str]:
    pkgs = bill.preset_packages()
    pricing = bill.get_pricing()
    pkg_rows = []
    plain_pkgs = []
    for key in sorted(pkgs):
        pkg = pkgs[key]
        tag = _PKG_TAGS.get(key, str(key))
        pkg_rows.append([
            f"<code>{tag}</code>",
            f"<code>{_fmt_rp(pkg['price'])}</code>",
            f"<code>{_fmt_credits(pkg['total'])}</code> (+{_fmt_credits(pkg['bonus'])})",
            f"{pkg['days']}d",
        ])
        plain_pkgs.append(
            f"• <code>{tag}</code>: {_fmt_rp(pkg['price'])} — {_fmt_credits(pkg['total'])} cr "
            f"(+{_fmt_credits(pkg['bonus'])}) / {pkg['days']}d"
        )

    rate_rows = [
        ["Exchange Rate", f"<code>Rp 1 = {pricing['rate_credit_per_rupiah']} credits</code>"],
        ["Token Cost", f"<code>{pricing['rate_input_token']} in / {pricing['rate_output_token']} out cr/token</code>"],
        ["Custom Range", f"<code>{_fmt_rp(pricing['custom_min'])} – {_fmt_rp(pricing['custom_max'])}</code>"],
    ]
    rich = (
        "<h1>AI Pricing Control</h1>"
        "<p>Edit package prices, bonus credits, validity days, and token rates live from chat.</p>"
        "<hr/>"
        "<h3>Preset Packages</h3>"
        + _rich_table(["Slot", "Price", "Credits (Bonus)", "Days"], pkg_rows, right_last=True)
        + "<h3>Rates &amp; Custom Limits</h3>"
        + _rich_table(["Setting", "Value"], rate_rows, right_last=True)
        + "<aside>Tap a slot button below, or run /aiprice &lt;slot&gt; &lt;price&gt; [days] [bonus].</aside>"
        "<footer>KiyoshiBot AI Pricing</footer>"
    )
    plain = "\n".join([
        "<b>AI Pricing Control</b>",
        "",
        *plain_pkgs,
        "",
        f"<b>Rate:</b> Rp 1 = {pricing['rate_credit_per_rupiah']} cr | "
        f"{pricing['rate_input_token']} in / {pricing['rate_output_token']} out",
        f"<b>Custom:</b> {_fmt_rp(pricing['custom_min'])} – {_fmt_rp(pricing['custom_max'])}",
    ])
    return rich, plain


def _aiprice_keyboard() -> InlineKeyboardMarkup:
    pkgs = bill.preset_packages()
    keys = sorted(pkgs)
    row1 = [
        InlineKeyboardButton(
            f"{_PKG_TAGS[k]} ({_fmt_rp(pkgs[k]['price'])})",
            callback_data=f"aiprice:pkg:{k}",
        )
        for k in keys[:3]
    ]
    row2 = [
        InlineKeyboardButton(
            f"{_PKG_TAGS[k]} ({_fmt_rp(pkgs[k]['price'])})",
            callback_data=f"aiprice:pkg:{k}",
        )
        for k in keys[3:]
    ]
    row2.append(InlineKeyboardButton("Rates & Limits", callback_data="aiprice:rate"))
    row3 = [
        InlineKeyboardButton("Reset Default", callback_data="aiprice:reset"),
        InlineKeyboardButton("Close", callback_data="aiprice:close"),
    ]
    return InlineKeyboardMarkup([row1, row2, row3])


def _aiprice_slot_rich(key: int) -> tuple[str, str]:
    pkg = bill.preset_packages()[key]
    tag = _PKG_TAGS.get(key, str(key))
    slot_no = list(_PKG_TAGS).index(key) + 1 if key in _PKG_TAGS else 0
    rows = [
        ["Slot", f"<code>{tag}</code> (alias: <code>{slot_no}</code>)"],
        ["Price", f"<code>{_fmt_rp(pkg['price'])}</code>"],
        ["Base Credit", f"<code>{_fmt_credits(pkg['base'])}</code>"],
        ["Bonus Credit", f"<code>{_fmt_credits(pkg['bonus'])}</code>"],
        ["Total Credit", f"<code>{_fmt_credits(pkg['total'])}</code>"],
        ["Validity (+Premium)", f"<code>{pkg['days']} days</code>"],
    ]
    rich = (
        f"<h1>Edit AI Package — {tag}</h1>"
        + _rich_table(["Field", "Current"], rows, right_last=True)
        + "<h3>Commands</h3>"
        f"<pre><code>/aiprice {tag} &lt;price&gt; [days] [bonus]</code></pre>"
        f"<pre><code>/aiprice {tag} days &lt;days&gt;</code></pre>"
        f"<pre><code>/aiprice {tag} bonus &lt;credits&gt;</code></pre>"
        "<aside>Amounts support 20000, 20k, 20rb, or Rp 20.000.</aside>"
        "<footer>KiyoshiBot AI Pricing</footer>"
    )
    plain = "\n".join([
        f"<b>Edit AI Package — {tag}</b>",
        f"Price: {_fmt_rp(pkg['price'])} | Bonus: {_fmt_credits(pkg['bonus'])} | Days: {pkg['days']}",
        "",
        f"<code>/aiprice {tag} &lt;price&gt; [days] [bonus]</code>",
        f"<code>/aiprice {tag} days &lt;days&gt;</code>",
        f"<code>/aiprice {tag} bonus &lt;credits&gt;</code>",
    ])
    return rich, plain


def _aiprice_help_rich() -> tuple[str, str]:
    rich = (
        "<h1>Set AI Pricing</h1>"
        "<p>Update package prices, days, bonuses, token rates, or custom top-up bounds.</p>"
        "<hr/>"
        "<h3>Commands</h3>"
        "<ul>"
        "<li><code>/aiprice &lt;slot&gt; &lt;price&gt; [days] [bonus]</code></li>"
        "<li><code>/aiprice &lt;slot&gt; price|days|bonus &lt;value&gt;</code></li>"
        "<li><code>/aiprice rate &lt;cr_per_rp&gt; [in_cr] [out_cr]</code></li>"
        "<li><code>/aiprice custom &lt;min_rp&gt; &lt;max_rp&gt;</code></li>"
        "<li><code>/aiprice reset</code></li>"
        "</ul>"
        "<aside>Slots: 1/3k, 2/5k, 3/10k, 4/20k, 5/30k. Amounts accept 5000, 5k, 5rb, or Rp 5.000.</aside>"
        "<footer>KiyoshiBot AI Pricing</footer>"
    )
    plain = "\n".join([
        "<b>Set AI Pricing</b>",
        "",
        "• <code>/aiprice &lt;slot&gt; &lt;price&gt; [days] [bonus]</code>",
        "• <code>/aiprice &lt;slot&gt; price|days|bonus &lt;value&gt;</code>",
        "• <code>/aiprice rate &lt;cr_per_rp&gt; [in_cr] [out_cr]</code>",
        "• <code>/aiprice custom &lt;min_rp&gt; &lt;max_rp&gt;</code>",
        "• <code>/aiprice reset</code>",
    ])
    return rich, plain


def _aiprice_updated_rich(key: int) -> tuple[str, str]:
    pkg = bill.preset_packages()[key]
    tag = _PKG_TAGS.get(key, str(key))
    rows = [
        ["Price", f"<code>{_fmt_rp(pkg['price'])}</code>"],
        ["Base Credit", f"<code>{_fmt_credits(pkg['base'])}</code>"],
        ["Bonus Credit", f"<code>{_fmt_credits(pkg['bonus'])}</code>"],
        ["Total Credit", f"<code>{_fmt_credits(pkg['total'])}</code>"],
        ["Validity (+Premium)", f"<code>{pkg['days']} days</code>"],
    ]
    rich = (
        f"<h1>AI Package Updated — {tag}</h1>"
        + _rich_table(["Field", "New Value"], rows, right_last=True)
        + "<aside>New pricing applies to every new invoice immediately.</aside>"
        "<footer>KiyoshiBot AI Pricing</footer>"
    )
    plain = "\n".join([
        f"<b>AI Package Updated — {tag}</b>",
        f"Price: {_fmt_rp(pkg['price'])} | Credits: {_fmt_credits(pkg['total'])} | Days: {pkg['days']}",
    ])
    return rich, plain


async def aiprice_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user or int(user.id) not in OWNER_ID:
        return

    args = context.args or []
    if not args:
        rich, plain = _aiprice_overview_rich()
        return await send_rich(
            context.bot, chat.id, rich, plain, _aiprice_keyboard(),
            reply_to_message_id=msg.message_id,
            message_thread_id=getattr(msg, "message_thread_id", None),
        )

    head = args[0].strip().lower()
    if head == "reset":
        bill.reset_pricing()
        rich, plain = _aiprice_overview_rich()
        rich = "<p><b>Reset all AI prices and rates to defaults.</b></p>" + rich
        plain = "<b>Reset all AI prices and rates to defaults.</b>\n\n" + plain
        return await send_rich(
            context.bot, chat.id, rich, plain, _aiprice_keyboard(),
            reply_to_message_id=msg.message_id,
            message_thread_id=getattr(msg, "message_thread_id", None),
        )

    if head == "rate":
        if len(args) < 2:
            rich, plain = _aiprice_help_rich()
            return await send_rich(context.bot, chat.id, rich, plain, _aiprice_keyboard(), reply_to_message_id=msg.message_id)
        changes = {}
        cr_per_rp = _parse_price_num(args[1])
        if cr_per_rp is None or cr_per_rp <= 0:
            return await send_rich(context.bot, chat.id, "<h1>Invalid Rate</h1><p>Credit per Rp 1 must be positive.</p>", "<b>Invalid rate.</b>", reply_to_message_id=msg.message_id)
        changes["rate_credit_per_rupiah"] = cr_per_rp
        if len(args) >= 3:
            in_cr = _parse_price_num(args[2])
            if in_cr is None or in_cr <= 0:
                return await send_rich(context.bot, chat.id, "<h1>Invalid Rate</h1><p>Input token cost must be positive.</p>", "<b>Invalid input cost.</b>", reply_to_message_id=msg.message_id)
            changes["rate_input_token"] = in_cr
        if len(args) >= 4:
            out_cr = _parse_price_num(args[3])
            if out_cr is None or out_cr <= 0:
                return await send_rich(context.bot, chat.id, "<h1>Invalid Rate</h1><p>Output token cost must be positive.</p>", "<b>Invalid output cost.</b>", reply_to_message_id=msg.message_id)
            changes["rate_output_token"] = out_cr
        bill.set_pricing(**changes)
        rich, plain = _aiprice_overview_rich()
        return await send_rich(context.bot, chat.id, rich, plain, _aiprice_keyboard(), reply_to_message_id=msg.message_id)

    if head == "custom":
        if len(args) < 3:
            rich, plain = _aiprice_help_rich()
            return await send_rich(context.bot, chat.id, rich, plain, _aiprice_keyboard(), reply_to_message_id=msg.message_id)
        cmin = _parse_price_num(args[1])
        cmax = _parse_price_num(args[2])
        if not cmin or not cmax or cmin <= 0 or cmin >= cmax:
            return await send_rich(
                context.bot, chat.id,
                "<h1>Invalid Custom Bounds</h1><p>Minimum must be positive and smaller than maximum.</p>",
                "<b>Invalid custom bounds.</b>",
                reply_to_message_id=msg.message_id,
            )
        bill.set_pricing(custom_min=cmin, custom_max=cmax)
        rich, plain = _aiprice_overview_rich()
        return await send_rich(context.bot, chat.id, rich, plain, _aiprice_keyboard(), reply_to_message_id=msg.message_id)

    pkg_key = _resolve_pkg_key(args[0])
    if not pkg_key:
        rich, plain = _aiprice_help_rich()
        return await send_rich(context.bot, chat.id, rich, plain, _aiprice_keyboard(), reply_to_message_id=msg.message_id)

    if len(args) == 1:
        rich, plain = _aiprice_slot_rich(pkg_key)
        return await send_rich(context.bot, chat.id, rich, plain, _aiprice_keyboard(), reply_to_message_id=msg.message_id)

    sub = args[1].strip().lower()
    try:
        if sub in ("price", "days", "bonus"):
            if len(args) < 3:
                rich, plain = _aiprice_slot_rich(pkg_key)
                return await send_rich(context.bot, chat.id, rich, plain, _aiprice_keyboard(), reply_to_message_id=msg.message_id)
            val = _parse_price_num(args[2])
            if val is None:
                raise ValueError("Invalid numeric value.")
            bill.set_package_setting(pkg_key, sub, val)
        else:
            price_val = _parse_price_num(args[1])
            if price_val is None or price_val <= 0:
                raise ValueError("Invalid package price.")
            bill.set_package_setting(pkg_key, "price", price_val)
            if len(args) >= 3:
                days_val = _parse_price_num(args[2])
                if days_val is None:
                    raise ValueError("Invalid days value.")
                bill.set_package_setting(pkg_key, "days", days_val)
            if len(args) >= 4:
                bonus_val = _parse_price_num(args[3])
                if bonus_val is None:
                    raise ValueError("Invalid bonus value.")
                bill.set_package_setting(pkg_key, "bonus", bonus_val)
    except ValueError as e:
        return await send_rich(
            context.bot, chat.id,
            f"<h1>Invalid Input</h1><p>{html.escape(str(e))}</p>",
            f"<b>Invalid input:</b> {html.escape(str(e))}",
            reply_to_message_id=msg.message_id,
        )

    rich, plain = _aiprice_updated_rich(pkg_key)
    return await send_rich(
        context.bot, chat.id, rich, plain,
        InlineKeyboardMarkup([
            [InlineKeyboardButton("All Packages", callback_data="aiprice:back")],
            [InlineKeyboardButton("Close", callback_data="aiprice:close")],
        ]),
        reply_to_message_id=msg.message_id,
    )


async def aiprice_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or not q.data:
        return
    user = update.effective_user
    if not user or int(user.id) not in OWNER_ID:
        return await q.answer("Owner only.", show_alert=True)
    if not q.message:
        return await q.answer()

    parts = q.data.split(":")
    action = parts[1] if len(parts) > 1 else ""

    if action == "close":
        try:
            await q.message.delete()
        except Exception:
            pass
        return await q.answer()

    if action == "back":
        await q.answer()
        rich, plain = _aiprice_overview_rich()
        return await edit_rich(context.bot, q.message.chat_id, q.message.message_id, rich, plain, _aiprice_keyboard())

    if action == "reset":
        bill.reset_pricing()
        await q.answer("Pricing reset to defaults.")
        rich, plain = _aiprice_overview_rich()
        return await edit_rich(context.bot, q.message.chat_id, q.message.message_id, rich, plain, _aiprice_keyboard())

    if action == "rate":
        await q.answer()
        p = bill.get_pricing()
        rich = (
            "<h1>Edit AI Rates &amp; Limits</h1>"
            + _rich_table(
                ["Setting", "Current"],
                [
                    ["Exchange Rate", f"<code>Rp 1 = {p['rate_credit_per_rupiah']} credits</code>"],
                    ["Input Token Cost", f"<code>{p['rate_input_token']} credit/token</code>"],
                    ["Output Token Cost", f"<code>{p['rate_output_token']} credit/token</code>"],
                    ["Custom Range", f"<code>{_fmt_rp(p['custom_min'])} – {_fmt_rp(p['custom_max'])}</code>"],
                ],
                right_last=True,
            )
            + "<h3>Commands</h3>"
            "<pre><code>/aiprice rate &lt;cr_per_rp&gt; [in_cr] [out_cr]</code></pre>"
            "<pre><code>/aiprice custom &lt;min_rp&gt; &lt;max_rp&gt;</code></pre>"
            "<footer>KiyoshiBot AI Pricing</footer>"
        )
        plain = "\n".join([
            "<b>Edit AI Rates &amp; Limits</b>",
            "",
            "<code>/aiprice rate &lt;cr_per_rp&gt; [in_cr] [out_cr]</code>",
            "<code>/aiprice custom &lt;min_rp&gt; &lt;max_rp&gt;</code>",
        ])
        return await edit_rich(
            context.bot, q.message.chat_id, q.message.message_id, rich, plain,
            InlineKeyboardMarkup([[InlineKeyboardButton("Back", callback_data="aiprice:back")]]),
        )

    if action == "pkg" and len(parts) >= 3 and parts[2].isdigit():
        pkg_key = int(parts[2])
        if pkg_key not in bill.PRESET_PACKAGES:
            return await q.answer("Unknown slot.", show_alert=True)
        await q.answer()
        rich, plain = _aiprice_slot_rich(pkg_key)
        return await edit_rich(
            context.bot, q.message.chat_id, q.message.message_id, rich, plain,
            InlineKeyboardMarkup([[InlineKeyboardButton("Back", callback_data="aiprice:back")]]),
        )

    return await q.answer()
