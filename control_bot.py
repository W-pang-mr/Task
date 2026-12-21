import asyncio
import json
import logging
import os
import re
from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from telethon.errors import (
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    SessionPasswordNeededError,
)

import db
import worker

OWNER_ID = int(os.environ["OWNER_ID"])
IS_OWNER = F.from_user.id == OWNER_ID
router = Router()
log = logging.getLogger("control_bot")

PENDING: dict[int, dict] = {}
TASKS: set = set()

ORDERS_SQL = """
CREATE TABLE IF NOT EXISTS orders (
    id SERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL,
    username TEXT,
    bot_key TEXT NOT NULL,
    ref TEXT NOT NULL,
    count INT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TIMESTAMPTZ DEFAULT now()
)"""

# ---------- دکمه‌ها (style: primary آبی | success سبز | danger قرمز) ----------
B_ORDER = "🔥 ثبت سفارش"
B_ORDERS = "📦 سفارش‌ها"
B_ADD_ACC = "➕ اکانت جدید"
B_ADD_BOT = "🤖 بات جدید"
B_ACCS = "👥 اکانت‌ها"
B_BOTS = "🧩 بات‌ها"
B_LOG = "📊 گزارش"
B_WIZ = "🧭 کشف بات"
MENU_TEXTS = {B_ORDER, B_ORDERS, B_ADD_ACC, B_ADD_BOT, B_ACCS, B_BOTS, B_LOG, B_WIZ}

STATUS_FA = {
    "draft": "📝 ناتمام",
    "pending": "⏳ منتظر تایید",
    "running": "🚀 در حال اجرا",
    "done": "✅ تموم شد",
    "rejected": "❌ رد شد",
}


def rbtn(text, style=None):
    return KeyboardButton(text=text, **({"style": style} if style else {}))


def kb(rows):
    """هر دکمه: (متن, callback) یا (متن, callback, style)"""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=b[0], callback_data=b[1], **({"style": b[2]} if len(b) > 2 else {}))
         for b in r]
        for r in rows
    ])


OWNER_MENU = ReplyKeyboardMarkup(
    keyboard=[
        [rbtn(B_ORDER, "success")],
        [rbtn(B_ADD_ACC, "primary"), rbtn(B_ADD_BOT, "primary")],
        [rbtn(B_ACCS, "primary"), rbtn(B_BOTS, "primary")],
        [rbtn(B_LOG, "primary"), rbtn(B_ORDERS, "primary")],
        [rbtn(B_WIZ, "success")],
    ],
    resize_keyboard=True,
)
USER_MENU = ReplyKeyboardMarkup(
    keyboard=[[rbtn(B_ORDER, "success")], [rbtn(B_ORDERS, "primary")]],
    resize_keyboard=True,
)
CANCEL = kb([[("❌ لغو", "cancel", "danger")]])
BACK = kb([[("🔙 منو", "menu")]])


def menu_for(uid: int):
    return OWNER_MENU if uid == OWNER_ID else USER_MENU


def welcome(uid: int) -> str:
    if uid == OWNER_ID:
        return "👑🔥 رئیس اومد! پنل آماده‌ست، موتورها داغن 🏎💨\nامر بفرما 😎👇"
    return "🎉🥳 به به! مهمون عزیز اومد! 🚀\nبرای ثبت سفارش دکمه‌ی 🔥 رو بزن، بقیه‌ش با ما 😎👇"


class Add(StatesGroup):
    phone = State()
    proxy = State()
    code = State()
    password = State()


class AddBot(StatesGroup):
    script = State()


class Order(StatesGroup):
    ref = State()


async def try_delete(m: Message):
    try:
        await m.delete()
    except Exception:
        pass


async def drop_pending(uid: int):
    p = PENDING.pop(uid, None)
    if p:
        await p["client"].disconnect()


async def reset(state: FSMContext, uid: int):
    await state.clear()
    await drop_pending(uid)


async def all_bots():
    rows = await db.pool.fetch("SELECT key, data FROM bot_defs ORDER BY key")
    return [(r["key"], json.loads(r["data"])) for r in rows]


# ---------- راه‌اندازی و خطاها ----------
@router.startup()
async def ensure_schema():
    """جدول سفارش‌ها رو اگه نبود می‌سازه (مستقل از نسخه db.py)."""
    await db.pool.execute(ORDERS_SQL)
    # اگه سرور وسط کار ریستارت شده، اکانت‌های «در حال اجرا» دوباره آزاد بشن
    await db.pool.execute("UPDATE tasks SET status='failed', detail='سرور ریستارت شد' WHERE status='running'")


@router.error()
async def on_error(event: ErrorEvent):
    log.exception("handler error", exc_info=event.exception)
    e = event.exception
    upd = event.update
    try:
        who = (upd.callback_query or upd.message).from_user.id
        detail = f"\n🛠 {type(e).__name__}: {e}" if who == OWNER_ID else ""
        text = "💥 اوه اوه! یه خطای فنی خورد تو پرده 🙈 دوباره امتحان کن" + detail
        if upd.callback_query:
            await upd.callback_query.answer(text[:190], show_alert=True)
        elif upd.message:
            await upd.message.answer(text)
    except Exception:
        pass
    return True


# ---------- منو (این هندلرها باید اول باشن تا وسط فرایندها هم کار کنن) ----------
@router.message(Command("start", "menu"))
async def cmd_start(m: Message, state: FSMContext):
    await reset(state, m.from_user.id)
    await m.answer(welcome(m.from_user.id), reply_markup=menu_for(m.from_user.id))


@router.callback_query(F.data.in_({"menu", "cancel"}))
async def cb_menu(c: CallbackQuery, state: FSMContext):
    await reset(state, c.from_user.id)
    await c.message.answer(welcome(c.from_user.id), reply_markup=menu_for(c.from_user.id))
    await c.answer()


@router.message(F.text == B_ORDER)
async def t_order(m: Message, state: FSMContext):
    await reset(state, m.from_user.id)
    bots = await all_bots()
    if not bots:
        return await m.answer("😴💤 فعلاً هیچ باتی نیست، ربات‌ها رفتن مرخصی! بعداً سر بزن 🏖", reply_markup=BACK)
    btns = []
    for k, d in bots:
        if d.get("no_ref") and m.from_user.id != OWNER_ID:
            continue
        free = await worker.free_count(k)
        btns.append([(f"🤖 {d['bot']}  ⚡️{free}", f"pick:{k}", "primary")])
    btns.append([("🔙 منو", "menu")])
    await m.answer("🎯 تیر رو به کدوم بات می‌زنیم؟ 🏹\n(عدد کنار اسم = جای خالی ⚡️)", reply_markup=kb(btns))


@router.message(F.text == B_ORDERS)
async def t_orders(m: Message, state: FSMContext):
    await reset(state, m.from_user.id)
    if m.from_user.id == OWNER_ID:
        rows = await db.pool.fetch("SELECT * FROM orders WHERE status<>'draft' ORDER BY id DESC LIMIT 10")
        lines = [f"#{r['id']} 👤{r['user_id']} 🤖{r['bot_key']} 🔢{r['count']} {STATUS_FA[r['status']]}" for r in rows]
    else:
        rows = await db.pool.fetch(
            "SELECT * FROM orders WHERE user_id=$1 AND status<>'draft' ORDER BY id DESC LIMIT 5", m.from_user.id
        )
        lines = [f"#{r['id']} 🤖{r['bot_key']} 🔢{r['count']} {STATUS_FA[r['status']]}" for r in rows]
    await m.answer(
        "📦 سفارش‌ها:\n\n" + "\n".join(lines) if lines else "📭 هنوز سفارشی نداری، بزن بریم اولی رو ثبت کن 🔥",
        reply_markup=BACK,
    )


@router.message(IS_OWNER, F.text == B_ADD_ACC)
async def t_add_acc(m: Message, state: FSMContext):
    await reset(state, m.from_user.id)
    await state.set_state(Add.phone)
    await m.answer("📱 شماره‌ی اکانت رو بده بیاد (با کد کشور) 😎\nمثلا: +98912xxxxxxx", reply_markup=CANCEL)


@router.message(IS_OWNER, F.text == B_ACCS)
async def t_accs(m: Message, state: FSMContext):
    await reset(state, m.from_user.id)
    await show_accounts(m)


@router.message(IS_OWNER, F.text == B_ADD_BOT)
async def t_add_bot(m: Message, state: FSMContext):
    await reset(state, m.from_user.id)
    await state.set_state(AddBot.script)
    await m.answer("🧩 اسکریپتو پیست کن اینجا 👇", reply_markup=CANCEL)


@router.message(IS_OWNER, F.text == B_BOTS)
async def t_bots(m: Message, state: FSMContext):
    await reset(state, m.from_user.id)
    await show_bots(m)


async def show_bots(target: Message):
    bots = await all_bots()
    if not bots:
        return await target.answer("📭 هنوز باتی اضافه نکردی! 🤖 اولی رو بیار 🔥", reply_markup=BACK)
    lines, btns = [], []
    for k, d in bots:
        free = await worker.free_count(k)
        lines.append(f"🤖 {d['bot']} — ⚡️ جای خالی: {free}")
        btns.append([(f"♻️ ریست {d['bot']}", f"resetcap:{k}", "primary"), (f"🗑 {d['bot']}", f"delbot:{k}", "danger")])
    btns.append([("🔙 منو", "menu")])
    await target.answer(
        "🧩 لیست باتا:\n\n" + "\n".join(lines)
        + "\n\n♻️ ریست = پاک کردن سابقه‌ی استفاده (فقط برای تست 🧪)",
        reply_markup=kb(btns),
    )


@router.callback_query(IS_OWNER, F.data.startswith("resetcap:"))
async def cb_resetcap(c: CallbackQuery):
    await db.pool.execute("DELETE FROM tasks WHERE bot_key=$1", c.data.split(":")[1])
    await c.answer("♻️ ریست شد")
    await c.message.answer(
        "♻️ ظرفیت ریست شد! 🧪\n⚠️ حواست باشه: خود بات اون اکانت‌ها رو قبلاً دیده "
        "و ممکنه رفرال جدید حساب نکنه 🙈 برای جای خالی واقعی، اکانت تازه بیار ➕"
    )
    await show_bots(c.message)


@router.message(IS_OWNER, F.text == B_LOG)
async def t_log(m: Message, state: FSMContext):
    await reset(state, m.from_user.id)
    rows = await db.pool.fetch(
        """SELECT a.phone, t.bot_key, t.status, t.detail FROM tasks t
           JOIN accounts a ON a.id=t.account_id ORDER BY t.id DESC LIMIT 15"""
    )
    text = "\n".join(
        f"{'✅' if r['status'] == 'done' else '❌'} {r['phone']} | {r['bot_key']} {r['detail']}" for r in rows
    )
    await m.answer("📊 آخرین ماجراها:\n\n" + text if text else "📭 هنوز ماجرایی نیست 🦗", reply_markup=BACK)


# ---------- ثبت سفارش (همه کاربرها) ----------
@router.callback_query(F.data.startswith("pick:"))
async def cb_pick(c: CallbackQuery, state: FSMContext):
    key = c.data.split(":")[1]
    bd = await worker.get_bot(key)
    await c.answer()
    if not bd or (bd.get("no_ref") and c.from_user.id != OWNER_ID):
        return await c.message.answer("😕 این بات گم شده یا رفته مرخصی!", reply_markup=BACK)
    await reset(state, c.from_user.id)
    if bd.get("no_ref"):  # بات بدون رفرال: مستقیم می‌ره سراغ تعداد
        ref = "daily-" + datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return await offer_counts(c.message, c.from_user, key, ref)
    await state.set_state(Order.ref)
    await state.update_data(key=key)
    await c.message.answer(
        f"🔗 لینک رفرالتو بنداز بیاد 😎 برای {bd['bot']} 👇\n(لینک کامل یا فقط بخش بعد از start=)",
        reply_markup=CANCEL,
    )


async def offer_counts(target: Message, user, key: str, ref: str):
    free = await worker.free_count(key)
    if free == 0:
        if user.id == OWNER_ID:
            return await target.answer(
                "😅 ظرفیت پر شد رئیس! همه‌ی اکانتا قبلاً این بات رو دیدن 🙈\n"
                "➕ اکانت تازه بیار یا ♻️ ریست بزن (فقط برای تست 🧪)",
                reply_markup=BACK,
            )
        return await target.answer("😅 وای! ظرفیت این بات پر پره، جا نیست! 🚌💨\nبعداً بیا، شاید جا شد 🙏", reply_markup=BACK)
    # سفارش به‌صورت پیش‌نویس تو دیتابیس ذخیره می‌شه، پس با ریستارت سرور هم دکمه‌ها کار می‌کنن
    oid = await db.pool.fetchval(
        "INSERT INTO orders(user_id, username, bot_key, ref, count, status) VALUES($1,$2,$3,$4,0,'draft') RETURNING id",
        user.id, user.username, key, ref,
    )
    opts = sorted({i for i in (1, 2, 3, 5) if i <= free} | {free})
    await target.answer(
        f"🔢 چندتا رفرال بریزیم؟ 💸\n⚡️ جای خالی: {free}",
        reply_markup=kb([[(str(i), f"cnt:{oid}:{i}", "success") for i in opts], [("❌ لغو", "cancel", "danger")]]),
    )


@router.message(Order.ref)
async def got_ref(m: Message, state: FSMContext):
    key = (await state.get_data())["key"]
    bd = await worker.get_bot(key)
    ref = worker.parse_ref(m.text or "", bd["bot"]) if bd else None
    if not ref:
        return await m.answer("🤨 این چیه دادی؟! لینک رفرال همین بات رو بده 🔗🙏", reply_markup=CANCEL)
    await state.clear()
    await offer_counts(m, m.from_user, key, ref)


def make_notify(bot, uid: int):
    async def send(chat, text):
        try:
            await bot.send_message(chat, text)
        except Exception:
            pass

    async def notify(public, admin=None):
        text = admin or public
        if not text:
            return
        if uid == OWNER_ID:
            await send(OWNER_ID, text)
        else:
            if public:
                await send(uid, public)
            await send(OWNER_ID, f"👤 [{uid}] {text}")

    return notify


async def process_order(bot, oid: int):
    o = await db.pool.fetchrow("SELECT * FROM orders WHERE id=$1", oid)
    await db.pool.execute("UPDATE orders SET status='running' WHERE id=$1", oid)
    try:
        await worker.run_order(o["bot_key"], o["ref"], o["count"], make_notify(bot, o["user_id"]))
    finally:
        await db.pool.execute("UPDATE orders SET status='done' WHERE id=$1", oid)


def start_order(bot, oid: int):
    t = asyncio.create_task(process_order(bot, oid))
    TASKS.add(t)
    t.add_done_callback(TASKS.discard)


@router.callback_query(F.data.startswith("cnt:"))
async def cb_count(c: CallbackQuery):
    _, oid, n = c.data.split(":")
    u = c.from_user
    o = await db.pool.fetchrow(
        """UPDATE orders SET count=$1, status='pending'
           WHERE id=$2 AND user_id=$3 AND status='draft' RETURNING *""",
        min(max(int(n), 1), 100), int(oid), u.id,
    )
    if not o:
        return await c.answer("⌛️ این دکمه دیگه کار نمی‌کنه، سفارشو از اول بزن 🔄", show_alert=True)
    oid = o["id"]
    await c.answer("🎯 ثبت شد!")
    if u.id == OWNER_ID:
        await db.pool.execute("UPDATE orders SET status='running' WHERE id=$1", oid)
        await c.message.answer(f"🚀🔥 سفارش #{oid} پرتاب شد! کمربندا رو ببندین 😎", reply_markup=OWNER_MENU)
        return start_order(c.bot, oid)
    await c.message.answer(
        f"🎉🥳 سفارش #{oid} ثبت شد! ✅\n⏳ چند لحظه صبر کن تا تایید شه، بعدش ربات‌ها حمله می‌کنن 🤖⚔️ "
        "و نتیجه رو همین‌جا می‌بینی 📲",
        reply_markup=USER_MENU,
    )
    await c.bot.send_message(
        OWNER_ID,
        f"🛒💥 بوم! سفارش جدید #{oid}\n👤 @{u.username or '-'} ({u.id})\n"
        f"🤖 بات: {o['bot_key']}\n🔗 رفرال: {o['ref']}\n🔢 تعداد: {o['count']}",
        reply_markup=kb([[("✅ تایید", f"appr:{oid}", "success"), ("❌ رد", f"rej:{oid}", "danger")]]),
    )


@router.callback_query(IS_OWNER, F.data.startswith("appr:"))
async def cb_appr(c: CallbackQuery):
    oid = int(c.data.split(":")[1])
    r = await db.pool.execute("UPDATE orders SET status='running' WHERE id=$1 AND status='pending'", oid)
    if r == "UPDATE 0":
        return await c.answer("قبلاً رسیدگی شده 👌", show_alert=True)
    o = await db.pool.fetchrow("SELECT user_id FROM orders WHERE id=$1", oid)
    await c.answer("✅ تایید شد 💪")
    await c.message.answer(f"🚀 سفارش #{oid} راه افتاد!")
    if o["user_id"] != OWNER_ID:
        try:
            await c.bot.send_message(o["user_id"], f"🎊 سفارش #{oid} تایید شد! ربات‌ها دارن می‌دون 🏃‍♂️💨")
        except Exception:
            pass
    start_order(c.bot, oid)


@router.callback_query(IS_OWNER, F.data.startswith("rej:"))
async def cb_rej(c: CallbackQuery):
    oid = int(c.data.split(":")[1])
    r = await db.pool.execute("UPDATE orders SET status='rejected' WHERE id=$1 AND status='pending'", oid)
    if r == "UPDATE 0":
        return await c.answer("قبلاً رسیدگی شده 👌", show_alert=True)
    o = await db.pool.fetchrow("SELECT user_id FROM orders WHERE id=$1", oid)
    await c.answer("❌ رد شد")
    try:
        await c.bot.send_message(o["user_id"], f"😕 سفارش #{oid} رد شد. سوالی بود به ادمین بگو 🙏")
    except Exception:
        pass


# ---------- افزودن اکانت (فقط ادمین) ----------
@router.message(IS_OWNER, Add.phone)
async def got_phone(m: Message, state: FSMContext):
    await state.update_data(phone=m.text.strip().replace(" ", ""))
    await state.set_state(Add.proxy)
    await m.answer(
        "🌐 پروکسی اکانت رو بفرست\nمثلا: socks5://user:pass@host:port\nیا بزن بدون پروکسی 👇",
        reply_markup=kb([[("🚫 بدون پروکسی", "noproxy", "primary")], [("❌ لغو", "cancel", "danger")]]),
    )


async def send_code(target: Message, uid: int, state: FSMContext, proxy):
    phone = (await state.get_data())["phone"]
    client = worker.make_client("", proxy)
    try:
        await client.connect()
        sent = await client.send_code_request(phone)
    except Exception as e:
        await client.disconnect()
        await state.clear()
        return await target.answer(f"💥 خطا: {e}", reply_markup=BACK)
    PENDING[uid] = dict(client=client, phone=phone, proxy=proxy, hash=sent.phone_code_hash)
    await state.set_state(Add.code)
    await target.answer(
        "📩 کد اومد تو اپ تلگرامِ همون اکانت! 🎯\n"
        "⚠️ با خط تیره بنویس: 1-2-3-4-5\n"
        "(پشت‌سرهم بنویسی تلگرام جاسوسی می‌کنه و کدو می‌سوزونه 🕵️🔥)",
        reply_markup=CANCEL,
    )


@router.callback_query(IS_OWNER, Add.proxy, F.data == "noproxy")
async def cb_noproxy(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await send_code(c.message, c.from_user.id, state, None)


@router.message(IS_OWNER, Add.proxy)
async def got_proxy(m: Message, state: FSMContext):
    proxy = m.text.strip()
    await try_delete(m)
    await send_code(m, m.from_user.id, state, proxy)


@router.message(IS_OWNER, Add.code)
async def got_code(m: Message, state: FSMContext):
    p = PENDING.get(m.from_user.id)
    if not p:
        await state.clear()
        return await m.answer("😕 نشست گم شد! از اول شروع کن 🔄", reply_markup=BACK)
    code = re.sub(r"\D", "", m.text)
    await try_delete(m)
    try:
        await p["client"].sign_in(p["phone"], code, phone_code_hash=p["hash"])
    except SessionPasswordNeededError:
        await state.set_state(Add.password)
        return await m.answer("🔐 رمز دومرحله‌ای رو بده، قول می‌دیم لو ندیم 🤐", reply_markup=CANCEL)
    except PhoneCodeInvalidError:
        return await m.answer("❌ کد غلطه! یه بار دیگه 🔁😅", reply_markup=CANCEL)
    except PhoneCodeExpiredError:
        await drop_pending(m.from_user.id)
        await state.clear()
        return await m.answer("⌛️ کد مرد! 💀 از اول شروع کن 🔄", reply_markup=BACK)
    except Exception as e:
        await drop_pending(m.from_user.id)
        await state.clear()
        return await m.answer(f"💥 خطا: {e}", reply_markup=BACK)
    await finish(m, state)


@router.message(IS_OWNER, Add.password)
async def got_password(m: Message, state: FSMContext):
    p = PENDING.get(m.from_user.id)
    if not p:
        await state.clear()
        return await m.answer("😕 نشست گم شد! از اول شروع کن 🔄", reply_markup=BACK)
    pw = m.text
    await try_delete(m)
    try:
        await p["client"].sign_in(password=pw)
    except PasswordHashInvalidError:
        return await m.answer("❌ رمز غلط بود! دوباره 🔁", reply_markup=CANCEL)
    except Exception as e:
        await drop_pending(m.from_user.id)
        await state.clear()
        return await m.answer(f"💥 خطا: {e}", reply_markup=BACK)
    await finish(m, state)


async def finish(m: Message, state: FSMContext):
    p = PENDING.pop(m.from_user.id)
    me = await p["client"].get_me()
    sess = p["client"].session.save()
    await p["client"].disconnect()
    await db.pool.execute(
        """INSERT INTO accounts(phone, session, proxy) VALUES($1,$2,$3)
           ON CONFLICT (phone) DO UPDATE SET session=$2, proxy=$3, status='active'""",
        p["phone"], db.enc(sess), p["proxy"],
    )
    await state.clear()
    await m.answer(f"🎉🥳 اکانت اضافه شد! ✅ یه سرباز جدید 🪖\n👤 {me.first_name} ({p['phone']})", reply_markup=OWNER_MENU)


# ---------- اکانت‌ها و بات‌ها (فقط ادمین) ----------
async def show_accounts(target: Message):
    rows = await db.pool.fetch("SELECT id, phone, status FROM accounts ORDER BY id")
    if not rows:
        return await target.answer("📭 اکانتی نداری! ارتش خالیه 🪖 اولی رو اضافه کن ➕", reply_markup=BACK)
    text = "\n".join(f"{'✅' if r['status'] == 'active' else '☠️'} {r['phone']}" for r in rows)
    btns = [[(f"🗑 {r['phone']}", f"delacc:{r['id']}", "danger")] for r in rows] + [[("🔙 منو", "menu")]]
    await target.answer("👥 ارتش اکانت‌ها:\n\n" + text, reply_markup=kb(btns))


@router.callback_query(IS_OWNER, F.data.startswith("delacc:"))
async def cb_delacc(c: CallbackQuery):
    await db.pool.execute("DELETE FROM accounts WHERE id=$1", int(c.data.split(":")[1]))
    await c.answer("🗑 رفت پی کارش")
    await show_accounts(c.message)


@router.message(IS_OWNER, AddBot.script)
async def got_script(m: Message, state: FSMContext):
    txt = re.sub(r"^```(?:json)?|```$", "", m.text.strip(), flags=re.M).strip()
    try:
        d = json.loads(txt)
    except Exception as e:
        return await m.answer(f"💥 این JSON نیست که! 😵 {e}\nدوباره پیست کن 🔁", reply_markup=CANCEL)
    err = worker.validate(d)
    if err:
        return await m.answer(f"❌ {err}\nدرستش کن و دوباره بفرست 🔁", reply_markup=CANCEL)
    await db.pool.execute(
        "INSERT INTO bot_defs(key, data) VALUES($1,$2) ON CONFLICT (key) DO UPDATE SET data=$2",
        worker.bot_key(d), json.dumps(d, ensure_ascii=False),
    )
    await state.clear()
    await m.answer(f"🎉 بات اضافه شد: {d['bot']} 🤖🔥", reply_markup=OWNER_MENU)


@router.callback_query(IS_OWNER, F.data.startswith("delbot:"))
async def cb_delbot(c: CallbackQuery):
    await db.pool.execute("DELETE FROM bot_defs WHERE key=$1", c.data.split(":")[1])
    await c.answer("🗑 رفت پی کارش")
    await show_bots(c.message)


# ---------- دکمه‌های قدیمی/ناشناس (باید آخر باشه) ----------
@router.callback_query()
async def cb_stale(c: CallbackQuery):
    await c.answer("⌛️ این دکمه کهنه شده! از منو دوباره شروع کن 🔄", show_alert=True)
