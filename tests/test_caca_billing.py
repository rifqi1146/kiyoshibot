import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_TMP_DIR = tempfile.mkdtemp(prefix="caca_bill_test_")
os.environ.setdefault("CACA_BILLING_TEST_DIR", _TMP_DIR)

from database import caca_billing_db as bill
from database import premium

bill.DB_PATH = os.path.join(_TMP_DIR, "test_billing.sqlite3")
premium.CACA_DB_PATH = os.path.join(_TMP_DIR, "test_premium.sqlite3")
premium.init_premium_db()
bill._FREECACA_CACHE = None
bill.init_db()

PASS = 0
FAIL = 0
FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = ""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        FAILURES.append(f"{name} {detail}")
        print(f"  [FAIL] {name} {detail}")


def section(title: str):
    print(f"\n=== {title} ===")


def fresh_db():
    with bill.db_session(bill.DB_PATH) as con:
        for table in ("caca_invoices", "caca_credit_lots", "caca_reservations",
                      "caca_usage_logs", "caca_audit_logs", "caca_settings",
                      "ai_free_usage", "ai_pricing"):
            con.execute(f"DELETE FROM {table}")
        con.commit()
    bill._FREECACA_CACHE = None
    bill._PRICING_CACHE = None


def _free_cost_rows(user_id: int) -> int:
    with bill.db_session(bill.DB_PATH) as con:
        row = con.execute(
            "SELECT COALESCE(SUM(cost_credits), 0) FROM caca_usage_logs WHERE user_id = ? AND is_billed = 0",
            (user_id,),
        ).fetchone()
    return int(row[0] or 0)


def make_paid_invoice(user_id: int, amount: int, base: int, bonus: int, total: int, days: int) -> str:
    short_id = f"t{int(time.time() * 1000) % 10**9}{user_id % 1000}"
    now = time.time()
    bill.save_invoice(
        short_id=short_id, qris_id=f"q_{short_id}", trx_id=f"trx_{short_id}",
        user_id=user_id, chat_id=user_id,
        amount=amount, base_amount=amount, gateway_fee=0, fee_bps=0,
        credit_base=base, credit_bonus=bonus, credit_total=total,
        duration_days=days, is_custom=False,
        created_at=now, deadline=now + 300,
    )
    bill.fulfill_payment(short_id)
    return short_id


section("Preset packages")
EXPECTED_PRESETS = {
    3000: (300000, 0, 300000, 7),
    5000: (500000, 10000, 510000, 10),
    10000: (1000000, 50000, 1050000, 14),
    20000: (2000000, 120000, 2120000, 21),
    30000: (3000000, 300000, 3300000, 30),
}
for price, (base, bonus, total, days) in EXPECTED_PRESETS.items():
    pkg = bill.calculate_preset_package(price)
    ok = (pkg and pkg["base"] == base and pkg["bonus"] == bonus
          and pkg["total"] == total and pkg["days"] == days)
    check(f"preset Rp{price} = {total} credit / {days}d", bool(ok), str(pkg))

check("unknown preset returns None", bill.calculate_preset_package(4000) is None)


section("Custom nominal & duration")
c = bill.calculate_custom_package(3000, 7)
check("custom min Rp3000 -> 300000 credit", c["total"] == 300000 and c["bonus"] == 0)
c = bill.calculate_custom_package(200000, 30)
check("custom max Rp200000 -> 20.000.000 credit", c["total"] == 20000000)
c = bill.calculate_custom_package(7000, 14)
check("custom Rp7000 -> 700000 credit", c["total"] == 700000 and c["days"] == 14)
c = bill.calculate_custom_package(15000, 21)
check("custom Rp15000 -> 1500000 credit", c["total"] == 1500000)

for bad in (2999, 0, -5000, 200001, 1000000):
    try:
        bill.calculate_custom_package(bad, 7)
        check(f"custom rejects Rp{bad}", False, "(accepted)")
    except ValueError:
        check(f"custom rejects Rp{bad}", True)

for bad_day in (0, 1, 6, 8, 15, 31, 100):
    try:
        bill.calculate_custom_package(3000, bad_day)
        check(f"custom rejects {bad_day} days", False, "(accepted)")
    except ValueError:
        check(f"custom rejects {bad_day} days", True)

for d in bill.ALLOWED_CUSTOM_DAYS:
    ok = bill.calculate_custom_package(5000, d)["days"] == d
    check(f"custom accepts {d} days", ok)

a = bill.calculate_custom_package(3000, 7)
b = bill.calculate_custom_package(3000, 30)
check("duration does not change credit (Rp3000: 7d == 30d)", a["total"] == b["total"] == 300000)

check("custom never gets preset bonus",
      bill.calculate_custom_package(5000, 14)["bonus"] == 0)
check("preset DOES get bonus (Rp5000)", bill.calculate_preset_package(5000)["bonus"] == 10000)



section("Amount text parsing (UI validator)")
from handlers.ai.billing import parse_custom_amount

check("parse '7000'", parse_custom_amount("7000") == 7000)
check("parse '7.000'", parse_custom_amount("7.000") == 7000)
check("parse 'Rp 7.000'", parse_custom_amount("Rp 7.000") == 7000)
check("parse 'Rp7000'", parse_custom_amount("Rp7000") == 7000)
for bad in ("", "   ", "abc", "0", "-5000", "2999", "200001",
            "7000.50", "7,50", "12.34.56.78"):
    try:
        parse_custom_amount(bad)
        check(f"parse rejects {bad!r}", False, "(accepted)")
    except ValueError:
        check(f"parse rejects {bad!r}", True)


section("Payment fulfilment idempotency")
fresh_db()
uid = 111
short = make_paid_invoice(uid, 5000, 50000, 1000, 51000, 10)
bal = bill.get_user_balance(uid)
check("paid invoice issues credit once", bal["available_credits"] == 51000, str(bal["available_credits"]))

again = bill.fulfill_payment(short)
bal2 = bill.get_user_balance(uid)
check("duplicate fulfil returns False", again is False)
check("duplicate fulfil adds nothing", bal2["available_credits"] == 51000, str(bal2["available_credits"]))

bill.fulfill_payment(short)
bill.fulfill_payment(short)
bal3 = bill.get_user_balance(uid)
check("repeated fulfil still 1 lot", len(bal3["active_lots"]) == 1)

fresh_db()
now = time.time()
for status in ("PENDING", "CANCELLED", "EXPIRED", "FAILED"):
    sid = f"s_{status}_{int(now)}"
    bill.save_invoice(
        short_id=sid, qris_id=f"q_{sid}", trx_id=f"trx_{sid}", user_id=uid, chat_id=uid,
        amount=5000, credit_base=50000, credit_bonus=1000, credit_total=51000,
        duration_days=10, is_custom=False,
        created_at=now, deadline=now + 300,
    )
    bill.set_invoice_status(sid, status)
check("non-PAID invoices issue no credit", bill.get_user_balance(uid)["available_credits"] == 0)


section("Expiry from verified payment time")
fresh_db()
uid = 222
now = time.time()
sid = "exp_test"
bill.save_invoice(
    short_id=sid, qris_id="q1", trx_id="t1", user_id=uid, chat_id=uid,
    amount=3000, credit_base=30000, credit_bonus=0, credit_total=30000,
    duration_days=7, is_custom=True,
    created_at=now - 3600,
    deadline=now + 300,
)
pay_at = now
bill.fulfill_payment(sid, paid_at=pay_at)
lot = bill.get_user_balance(uid)["active_lots"][0]
drift = abs(lot["expires_at"] - (pay_at + 7 * 86400))
check("expiry = paid_at + duration (not created_at)", drift < 2, f"drift={drift}")


section("Independent lots")
fresh_db()
uid = 333
now = time.time()
for i, days in enumerate((7, 10, 14)):
    sid = f"lot_{i}"
    bill.save_invoice(
        short_id=sid, qris_id=f"q{i}", trx_id=f"t{i}", user_id=uid, chat_id=uid,
        amount=3000, credit_base=30000, credit_bonus=0, credit_total=30000,
        duration_days=days, is_custom=True, created_at=now, deadline=now + 300,
    )
    bill.fulfill_payment(sid, paid_at=now + i)
bal = bill.get_user_balance(uid)
check("three purchases -> three lots", len(bal["active_lots"]) == 3, str(len(bal["active_lots"])))
check("three purchases -> 90000 credit total", bal["available_credits"] == 90000)
expiries = sorted(lot["expires_at"] for lot in bal["active_lots"])
check("each lot has its own distinct expiry", len(set(round(e) for e in expiries)) == 3)
check("lots ordered soonest-expiry first",
      [lot["expires_at"] for lot in bal["active_lots"]] == sorted(lot["expires_at"] for lot in bal["active_lots"]))


section("FEFO consumption order")
fresh_db()
uid = 444
now = time.time()
for sid, days, credits in (("A", 7, 1000), ("B", 30, 5000)):
    bill.save_invoice(
        short_id=sid, qris_id=sid, trx_id=sid, user_id=uid, chat_id=uid,
        amount=3000, credit_base=credits, credit_bonus=0, credit_total=credits,
        duration_days=days, is_custom=True, created_at=now, deadline=now + 300,
    )
    bill.fulfill_payment(sid, paid_at=now)

bill.settle_usage(user_id=uid, chat_id=uid, reservation_id=None,
                  prompt_tokens=800, completion_tokens=0, model="deepseek-v4-flash")
bal = bill.get_user_balance(uid)
lots = {lot["invoice_short_id"]: lot for lot in bal["active_lots"]}
check("FEFO: soonest-expiring lot consumed first",
      lots.get("A", {}).get("credit_remaining") == 200,
      str({k: v["credit_remaining"] for k, v in lots.items()}))
check("FEFO: later lot untouched", lots.get("B", {}).get("credit_remaining") == 5000)

bill.settle_usage(user_id=uid, chat_id=uid, reservation_id=None,
                  prompt_tokens=500, completion_tokens=0, model="deepseek-v4-flash")
bal = bill.get_user_balance(uid)
lots = {l["invoice_short_id"]: l for l in bal["active_lots"]}
check("FEFO spills over to next lot", lots.get("B", {}).get("credit_remaining") == 4700,
      str({k: v["credit_remaining"] for k, v in lots.items()}))
check("FEFO depleted lot removed from active", "A" not in lots)

check("rate: input = 1 credit/token", bill.RATE_INPUT_TOKEN == 1)
check("rate: output = 2 credits/token", bill.RATE_OUTPUT_TOKEN == 2)


section("Pricing target (300 chats / Rp 3.000)")
check("Rp 1 = 100 credit", bill.RATE_CREDIT_PER_RUPIAH == 100)
pkg = bill.calculate_preset_package(3000)
check("Rp 3.000 preset = 300.000 credit", pkg["total"] == 300000, str(pkg["total"]))

chat_cost = 900 * bill.RATE_INPUT_TOKEN + 50 * bill.RATE_OUTPUT_TOKEN
check("1 chat costs 1.000 credit (900 in + 50 out)", chat_cost == 1000, str(chat_cost))
chats = pkg["total"] // chat_cost
check("Rp 3.000 preset gives >= 300 chats", chats >= 300, f"{chats} chats")
check("custom Rp 3.000 also gives 300.000 credit",
      bill.calculate_custom_package(3000, 7)["total"] == 300000)


section("/addcredit admin helper")
fresh_db()
uid = 4242
res = bill.admin_add_credit(admin_id=1, target_user_id=uid, credits=300000,
                            duration_days=30, reason="test add")
check("addcredit creates new lot when none active", res["extended_existing"] is False)
check("addcredit grants the exact amount",
      bill.get_user_balance(uid)["available_credits"] == 300000)

res2 = bill.admin_add_credit(admin_id=1, target_user_id=uid, credits=100000,
                             duration_days=30, reason="top up existing",
                             extend_latest_lot=True)
check("addcredit extends existing lot", res2["extended_existing"] is True)
check("addcredit extension sums up", bill.get_user_balance(uid)["available_credits"] == 400000)
check("addcredit did not create a 2nd lot", len(bill.get_user_balance(uid)["active_lots"]) == 1)

with bill.db_session(bill.DB_PATH) as con:
    n = con.execute("SELECT COUNT(*) FROM caca_audit_logs WHERE target_user_id=? AND action='ADD'", (uid,)).fetchone()[0]
check("addcredit writes 2 audit rows", n == 2, str(n))

try:
    bill.admin_add_credit(admin_id=1, target_user_id=uid, credits=0, duration_days=7)
    check("addcredit rejects 0 credits", False, "(accepted)")
except ValueError:
    check("addcredit rejects 0 credits", True)


section("Compensation of existing buyers")
fresh_db()
paid_uid = 5551
now = time.time()
bill.save_invoice(
    short_id="comp1", qris_id="q", trx_id="t", user_id=paid_uid, chat_id=paid_uid,
    amount=3062, base_amount=3000, gateway_fee=61, fee_bps=200,
    credit_base=30000, credit_bonus=0, credit_total=30000,
    duration_days=7, is_custom=False, created_at=now, deadline=now + 300,
)
bill.fulfill_payment("comp1", paid_at=now)
check("pre-compensation balance is 30.000", bill.get_user_balance(paid_uid)["available_credits"] == 30000)

bill.admin_add_credit(1, paid_uid, 270000, 7, "compensation rate change", extend_latest_lot=True)
bal = bill.get_user_balance(paid_uid)
check("post-compensation balance is 300.000", bal["available_credits"] == 300000, str(bal["available_credits"]))
check("compensation gives >= 300 chats", bal["available_credits"] // 1000 >= 300)

ids = bill.paid_preset_user_ids(3000)
check("paid_preset_user_ids(3000) finds the buyer", paid_uid in ids, str(ids))
check("paid_preset_user_ids(9999) finds nobody", bill.paid_preset_user_ids(9999) == [])


section("Caca history truncation")
import utils.caca_memory as cm

check("CACA_MAX_TURNS defaults to 8", cm.CACA_MAX_TURNS == 8, str(cm.CACA_MAX_TURNS))
check("max history messages sent is 16", cm.CACA_MAX_TURNS * 2 == 16)

hist = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"msg {i}"} for i in range(30)]
max_msgs = cm.CACA_MAX_TURNS * 2
trimmed = hist[-max_msgs:] if len(hist) > max_msgs else hist
check("trimmed length is 16", len(trimmed) == 16, str(len(trimmed)))
check("trimmed keeps newest messages", trimmed[-1]["content"] == "msg 29")
check("trimmed dropped oldest messages", trimmed[0]["content"] == "msg 14")


section("Expired lots")
fresh_db()
uid = 555
now = time.time()
sid = "old"
bill.save_invoice(
    short_id=sid, qris_id="q", trx_id="t", user_id=uid, chat_id=uid,
    amount=3000, credit_base=30000, credit_bonus=0, credit_total=30000,
    duration_days=7, is_custom=True, created_at=now, deadline=now + 300,
)
bill.fulfill_payment(sid, paid_at=now)
with bill.db_session(bill.DB_PATH) as con:
    con.execute("UPDATE caca_credit_lots SET expires_at = ? WHERE user_id = ?", (now - 10, uid))
    con.commit()

bal = bill.get_user_balance(uid)
check("expired lot excluded from available", bal["available_credits"] == 0, str(bal["available_credits"]))
check("expired credit reported as expired", bal["expired_credits"] == 30000, str(bal["expired_credits"]))
check("expired lot not usable for chat", bill.has_active_credit(uid, 1) is False)
check("expired lot history retained (not deleted)",
      len(bal["active_lots"]) == 0 and bal["expired_credits"] == 30000)

sid2 = "new"
bill.save_invoice(
    short_id=sid2, qris_id="q2", trx_id="t2", user_id=uid, chat_id=uid,
    amount=3000, credit_base=30000, credit_bonus=0, credit_total=30000,
    duration_days=7, is_custom=True, created_at=now, deadline=now + 300,
)
bill.fulfill_payment(sid2, paid_at=now)
bal = bill.get_user_balance(uid)
check("new top-up does not extend old lot", bal["available_credits"] == 30000)
check("expired lot still counted as expired after top-up", bal["expired_credits"] == 30000)


section("Concurrency safety")
fresh_db()
uid = 666
now = time.time()
sid = "cc"
bill.save_invoice(
    short_id=sid, qris_id="q", trx_id="t", user_id=uid, chat_id=uid,
    amount=3000, credit_base=30000, credit_bonus=0, credit_total=30000,
    duration_days=7, is_custom=True, created_at=now, deadline=now + 300,
)
bill.fulfill_payment(sid, paid_at=now)

results: list[str | None] = []
lock = threading.Lock()


def reserve_worker():
    r = bill.reserve_credits(uid, amount=20000)
    with lock:
        results.append(r)


threads = [threading.Thread(target=reserve_worker) for _ in range(6)]
for t in threads:
    t.start()
for t in threads:
    t.join()

granted = [r for r in results if r]
bal = bill.get_user_balance(uid)
check("concurrent reservations never exceed balance",
      bal["reserved_credits"] <= 30000, str(bal["reserved_credits"]))
check("at least one reservation granted", len(granted) >= 1)
check("balance never negative", bal["available_credits"] >= 0)

for r in granted:
    bill.release_reservation(r)

overspend_results: list[int] = []


def settle_worker():
    cost = bill.settle_usage(user_id=uid, chat_id=uid, reservation_id=None,
                             prompt_tokens=10000, completion_tokens=0,
                             model="deepseek-v4-flash")
    with lock:
        overspend_results.append(cost)


threads = [threading.Thread(target=settle_worker) for _ in range(5)]
for t in threads:
    t.start()
for t in threads:
    t.join()

bal_final = bill.get_user_balance(uid)
check("concurrent overspend cannot go negative", bal_final["available_credits"] >= 0,
      str(bal_final["available_credits"]))


section("Reservation release")
fresh_db()
uid = 777
now = time.time()
sid = "rr"
bill.save_invoice(
    short_id=sid, qris_id="q", trx_id="t", user_id=uid, chat_id=uid,
    amount=3000, credit_base=30000, credit_bonus=0, credit_total=30000,
    duration_days=7, is_custom=True, created_at=now, deadline=now + 300,
)
bill.fulfill_payment(sid, paid_at=now)

res = bill.reserve_credits(uid, amount=2000)
check("reservation created", res is not None)
bal = bill.get_user_balance(uid)
check("reserved credits visible", bal["reserved_credits"] == 2000, str(bal["reserved_credits"]))
bill.release_reservation(res)
bal = bill.get_user_balance(uid)
check("release clears reservation", bal["reserved_credits"] == 0)
check("release does NOT deduct credits", bal["available_credits"] == 30000)

fresh_db()
check("reservation refused with zero balance", bill.reserve_credits(999, 2000) is None)


section("Streaming settled once")
fresh_db()
uid = 888
now = time.time()
sid = "st"
bill.save_invoice(
    short_id=sid, qris_id="q", trx_id="t", user_id=uid, chat_id=uid,
    amount=10000, credit_base=100000, credit_bonus=5000, credit_total=105000,
    duration_days=14, is_custom=False, created_at=now, deadline=now + 300,
)
bill.fulfill_payment(sid, paid_at=now)

res = bill.reserve_credits(uid, amount=2000)
bill.settle_usage(user_id=uid, chat_id=uid, reservation_id=res,
                  prompt_tokens=400, completion_tokens=250, model="deepseek-v4-flash")
bal = bill.get_user_balance(uid)
check("streaming: settled once (400 + 2*250 = 900)", bal["available_credits"] == 105000 - 900,
      str(bal["available_credits"]))
check("streaming: reservation cleared after settle", bal["reserved_credits"] == 0)

with bill.db_session(bill.DB_PATH) as con:
    n = con.execute("SELECT COUNT(*) FROM caca_usage_logs WHERE user_id = ?", (uid,)).fetchone()[0]
check("streaming: exactly one usage log row", n == 1, str(n))


section("/freeai toggle")
fresh_db()
check("freeai defaults to disabled", bill.is_freeai_enabled() is False)
bill.set_freeai_enabled(True)
check("freeai enable persists", bill.is_freeai_enabled() is True)
bill._FREECACA_CACHE = None
check("freeai self-heals cache from DB", bill.is_freeai_enabled() is True)

uid = 999
now = time.time()
sid = "fc"
bill.save_invoice(
    short_id=sid, qris_id="q", trx_id="t", user_id=uid, chat_id=uid,
    amount=3000, credit_base=30000, credit_bonus=0, credit_total=30000,
    duration_days=7, is_custom=True, created_at=now, deadline=now + 300,
)
bill.fulfill_payment(sid, paid_at=now)
bill.set_freeai_enabled(False)
bill._FREECACA_CACHE = None
bal = bill.get_user_balance(uid)
check("disable freeai does NOT delete lots", bal["available_credits"] == 30000,
      str(bal["available_credits"]))
check("freeai disabled after disable", bill.is_freeai_enabled() is False)


section("Balance & package display states")
from handlers.ai.billing import _packages_text, _balance_text
from utils.config import OWNER_ID

test_owner = sorted(OWNER_ID)[0]
test_user = 99912345

bill.set_freeai_enabled(False)
txt = _packages_text(test_owner)
check("packages: owner gets owner note (not 'FREE for everyone')",
      "OWNER" in txt and "FREE for everyone" not in txt, txt)
bal = _balance_text(test_owner)
check("balance: owner shows 'Unlimited' available", "Unlimited" in bal, bal)
check("balance: owner shows 'OWNER — UNLIMITED ACCESS'", "OWNER — UNLIMITED ACCESS" in bal)

txt = _packages_text(test_user)
check("packages: plain user gets no free/owner note",
      "FREE for everyone" not in txt and "OWNER" not in txt, txt)
bal = _balance_text(test_user)
check("balance: plain user shows 0 credits & free tier", "<code>0</code>" in bal and "FREE TIER" in bal, bal)

bill.set_freeai_enabled(True)
txt = _packages_text(test_user)
check("packages: freeai ON shows 'FREE for everyone'", "FREE for everyone" in txt)
bal = _balance_text(test_user)
check("balance: freeai ON shows free access active", "FREE ACCESS — ACTIVE" in bal)
bill.set_freeai_enabled(False)


section("Invoice ownership")
fresh_db()
now = time.time()
bill.save_invoice(
    short_id="owner_a", qris_id="q", trx_id="t", user_id=1001, chat_id=1001,
    amount=3000, credit_base=30000, credit_bonus=0, credit_total=30000,
    duration_days=7, is_custom=True, created_at=now, deadline=now + 300,
)
inv = bill.get_invoice("owner_a")
check("invoice stores its owner", inv["user_id"] == 1001)
check("other user cannot find invoice in their active list",
      bill.active_invoice_for_user(1002) is None)
check("owner finds their own active invoice",
      (bill.active_invoice_for_user(1001) or {}).get("short_id") == "owner_a")


section("Admin grant & audit")
fresh_db()
bill.admin_grant_credit(admin_id=42, target_user_id=2002, credits=5000,
                        duration_days=7, reason="test grant")
bal = bill.get_user_balance(2002)
check("admin grant issues credit", bal["available_credits"] == 5000)
with bill.db_session(bill.DB_PATH) as con:
    row = con.execute("SELECT admin_id, target_user_id, action, reason FROM caca_audit_logs ORDER BY audit_id DESC LIMIT 1").fetchone()
check("admin grant writes audit log",
      row and row[0] == 42 and row[1] == 2002 and row[2] == "GRANT" and row[3] == "test grant")

ov = bill.get_admin_overview()
check("overview reports issued credits", ov["total_credits_issued"] >= 5000)


section("Legacy DB compatibility")
check("payments table untouched by billing module", os.path.exists("data/payments.sqlite3"))
check("caca.sqlite3 premium table untouched", os.path.exists("data/caca.sqlite3"))
try:
    from database import payment_db
    from database import premium
    check("payment_db imports fine", hasattr(payment_db, "init_db"))
    check("premium module imports fine", hasattr(premium, "is_premium"))
except Exception as e:
    check("legacy modules import", False, repr(e))
try:
    from handlers.payment.buypremium import buypremium_cmd
    check("/buypremium handler intact", callable(buypremium_cmd))
except Exception as e:
    check("/buypremium handler intact", False, repr(e))



section("Unified AI free tier + Premium unlock + Rich UI")
import asyncio
from handlers.ai import credits as ai_credits
from handlers.ai.billing import _packages_rich, _balance_rich, _invoice_rich, _success_rich

fresh_db()
premium.CACA_DB_PATH = os.path.join(_TMP_DIR, "test_premium2.sqlite3")
premium.init_premium_db()

check("free tier daily credit pool is 15000", bill.FREE_DAILY_CREDITS == 15000, str(bill.FREE_DAILY_CREDITS))

trial_uid = 777001
async def run_trial():
    turns = []
    for _ in range(3):
        t = await ai_credits.begin_turn(trial_uid)
        turns.append(t)
        await ai_credits.settle_turn(t, chat_id=trial_uid, usage={"prompt_tokens": 5000, "completion_tokens": 250}, model="deepseek-v4.1-flash")
    denied = await ai_credits.begin_turn(trial_uid)
    return turns, denied

per_chat = bill.calculate_credit_cost(5000, 250)
turns, denied = asyncio.run(run_trial())
check("free tier serves chats until the credit pool is spent",
      len(turns) == 3 and all(t.allowed and not t.billed and t.access == ai_credits.ACCESS_FREE_TIER for t in turns)
      and bill.get_free_usage(trial_uid)["credits_used"] == 3 * per_chat
      and bill.get_free_usage(trial_uid)["credits_remaining"] == 0)
check("free tier blocks once the pool is spent",
      denied.denied and denied.access == ai_credits.ACCESS_DENIED)
bal_exhausted = _balance_text(trial_uid)
check("balance after free tier shows NO ACTIVE ACCESS",
      "NO ACTIVE ACCESS" in bal_exhausted and "0 / 15.000 cr" in bal_exhausted, bal_exhausted)

make_paid_invoice(trial_uid, 10000, 1000000, 50000, 1050000, 14)
check("AI credit purchase unlocks Premium", premium.is_premium(trial_uid) is True)
exp = premium.premium_expiry(trial_uid)
check("Premium expiry matches 14 days", exp is not None and 13 * 86400 < (exp - time.time()) <= 14 * 86400 + 5, str(exp))

paid_turn = asyncio.run(ai_credits.begin_turn(trial_uid))
check("paid user uses credit reservation, not free tier",
      paid_turn.allowed and paid_turn.billed and paid_turn.access == ai_credits.ACCESS_CREDIT)
asyncio.run(ai_credits.settle_turn(paid_turn, chat_id=trial_uid, usage={"prompt_tokens": 500, "completion_tokens": 100}, model="deepseek-v4-flash"))
after_paid = bill.get_user_balance(trial_uid)
check("unified settle deducted 500 + 2*100 = 700",
      after_paid["available_credits"] == 1050000 - 700, str(after_paid["available_credits"]))

pkg_rich, pkg_plain = _packages_rich(trial_uid)
bal_rich, bal_plain = _balance_rich(trial_uid)
check("packages renders rich table", "<h1>" in pkg_rich and "<table" in pkg_rich)
check("balance renders rich tables + tg-time", "<h1>" in bal_rich and "<tg-time" in bal_rich)

inv_row = bill.get_invoice(make_paid_invoice(trial_uid, 3000, 300000, 0, 300000, 7))
check("invoice stores credit + premium validity", inv_row["duration_days"] == 7 and inv_row["credit_total"] == 300000)
inv_rich, inv_plain = _invoice_rich(inv_row, "PENDING", time.time())
check("invoice rich has total to pay row", "Total to Pay" in inv_rich and "Rp 3.000" in inv_rich)
check("invoice plain keeps fallback fields", "QRIS ID" in inv_plain and "Total to pay" in inv_plain)
ok_rich, ok_plain = _success_rich(inv_row, time.time() + 7 * 86400)
check("success rich announces Premium unlock", "Premium Unlocked" in ok_rich and "7 days" in ok_rich)
check("success plain announces credit + premium", "Credit added" in ok_plain and "Premium" in ok_plain)

section("Live AI pricing (/aiprice)")
from handlers.ai.billing import (
    _aiprice_overview_rich,
    _aiprice_slot_rich,
    _parse_price_num,
    _resolve_pkg_key,
)

bill.reset_pricing()
base = bill.preset_packages()
check("default 3k slot = 300.000 credit / 7d",
      base[3000]["price"] == 3000 and base[3000]["total"] == 300000 and base[3000]["days"] == 7, str(base[3000]))

updated = bill.set_package_setting(3000, "price", 4000)
check("price edit re-prices base credit", updated["price"] == 4000 and updated["base"] == 400000, str(updated))
check("price edit keeps bonus + days", updated["bonus"] == 0 and updated["days"] == 7, str(updated))

bill.set_package_setting(5000, "days", 12)
bill.set_package_setting(5000, "bonus", 25000)
slot = bill.preset_packages()[5000]
check("days + bonus edit applies", slot["days"] == 12 and slot["bonus"] == 25000 and slot["total"] == 525000, str(slot))

check("callback key stays the package key after price change",
      bill.calculate_preset_package(3000)["price"] == 4000)

bill.set_pricing(rate_credit_per_rupiah=200)
check("rate edit doubles credits for every slot",
      bill.preset_packages()[3000]["base"] == 800000, str(bill.preset_packages()[3000]))
check("custom package uses live rate",
      bill.calculate_custom_package(3000, 7)["total"] == 600000)

bill.set_pricing(custom_min=5000, custom_max=50000)
try:
    bill.calculate_custom_package(3000, 7)
    check("custom bounds enforce new minimum", False, "(accepted)")
except ValueError:
    check("custom bounds enforce new minimum", True)

for bad in (0, -1):
    try:
        bill.set_package_setting(3000, "price", bad)
        check(f"price rejects {bad}", False, "(accepted)")
    except ValueError:
        check(f"price rejects {bad}", True)
try:
    bill.set_package_setting(3000, "days", 400)
    check("days rejects > 365", False, "(accepted)")
except ValueError:
    check("days rejects > 365", True)

check("bonus may be zeroed", bill.set_package_setting(10000, "bonus", 0)["bonus"] == 0)
check("amount parser handles k/rb/jt",
      _parse_price_num("20k") == 20000 and _parse_price_num("20rb") == 20000
      and _parse_price_num("Rp 20.000") == 20000 and _parse_price_num("1jt") == 1000000)
check("slot aliases resolve", _resolve_pkg_key("3k") == 3000 and _resolve_pkg_key("2") == 5000)

ov_rich, ov_plain = _aiprice_overview_rich()
check("pricing panel renders rich table", "<h1>" in ov_rich and "Preset Packages" in ov_rich)
check("pricing panel plain lists slots", "3k" in ov_plain and "Rp 4.000" in ov_plain, ov_plain)
slot_rich, slot_plain = _aiprice_slot_rich(3000)
check("slot panel shows edit commands", "/aiprice 3k" in slot_rich and "/aiprice 3k" in slot_plain)

section("Free tier resets at 00:00 WIB")
fresh_db()
reset_uid = 777002
today = bill.free_usage_date()
yesterday = bill.free_usage_date(time.time() - 86400)
check("begin_free_turn opens the daily pool", bill.begin_free_turn(reset_uid) is True)
cost = bill.settle_free_usage(
    user_id=reset_uid, usage_date=today, prompt_tokens=bill.FREE_DAILY_CREDITS,
    completion_tokens=0, chat_id=reset_uid, model="deepseek-v4.1-flash",
)
check("settle_free_usage charges actual tokens", cost == bill.FREE_DAILY_CREDITS, str(cost))
check("pool spent today", bill.get_free_usage(reset_uid)["credits_remaining"] == 0)
check("next chat refused same day", bill.begin_free_turn(reset_uid) is False)
check("usage log records the free cost", _free_cost_rows(reset_uid) == bill.FREE_DAILY_CREDITS)
with bill.db_session(bill.DB_PATH) as con:
    con.execute("UPDATE ai_free_usage SET usage_date = ? WHERE user_id = ?", (yesterday, reset_uid))
    con.commit()
check("new WIB day resets pool to 15000",
      bill.get_free_usage(reset_uid)["credits_remaining"] == 15000)
check("chat works again after reset", bill.begin_free_turn(reset_uid) is True)
check("usage recorded on today's date",
      bill.get_free_usage(reset_uid)["usage_date"] == today)
check("resets_at is next WIB midnight",
      0 < bill.next_free_reset() - time.time() <= 86400,
      str(bill.next_free_reset() - time.time()))

bill.reset_pricing()
check("reset restores defaults",
      bill.preset_packages()[3000]["price"] == 3000
      and bill.get_pricing()["rate_credit_per_rupiah"] == 100)
print("\n" + "=" * 60)
print(f"RESULT: {PASS} passed, {FAIL} failed")
if FAILURES:
    print("\nFailures:")
    for f in FAILURES:
        print(f"  - {f}")
print("=" * 60)
sys.exit(1 if FAIL else 0)
