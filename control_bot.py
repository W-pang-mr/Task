import asyncio
import json
import os
import re

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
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
router = Router()
router.message.filter(F.from_user.id == OWNER_ID)
router.callback_query.filter(F.from_user.id == OWNER_ID)

PENDING: dict[int, dict] = {}
TASKS: set = set()

# ---------- دکمه‌ها (style: primary آبی | success سبز | danger قرمز) ----------
B_RUN = "▶️ اجرا"
B_ADD_ACC = "➕ افزودن اکانت"
B_ADD_BOT = "🤖 افزودن بات"
B_ACCS = "📋 اکانت‌ها"
B_BOTS = "📚 بات‌ها"
B_LOG = "📜 گزارش"


def rbtn(text, style=None):
    return KeyboardButton(text=text, **({"style": style} if style else {}))


def kb(rows):
    """هر دکمه: (متن, callback) یا (متن, callback, style)"""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=b[0], callback_data=b[1], **({"style": b[2]} if len(b) > 2 else {}))
         for b in r]
        for r in rows
    ])


MENU = ReplyKeyboardMarkup(
    keyboard=[
        [rbtn(B_RUN, "success")],
        [rbtn(B_ADD_ACC, "primary"), rbtn(B_ADD_BOT, "primary")],
        [rbtn(B_ACCS, "primary"), rbtn(B_BOTS, "primary")],
        [rbtn(B_LOG, "primary")],
    ],
    resize_keyboard=True,
)
CANCEL = kb([[("❌ لغو", "cancel", "danger")]])
BACK = kb([[("🔙 منو", "menu")]])


class Add(StatesGroup):
    phone = State()
    proxy = State()
    code = State()
    password = State()


class AddBot(StatesGroup):
    script = State()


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


# ---------- منوی اصلی (این هندلرها باید اول باشن تا وسط فرایندها هم کار کنن) ----------
@router.message(Command("start", "menu"))
async def cmd_start(m: Message, state: FSMContext):
    await reset(state, m.from_user.id)
    await m.answer("منوی اصلی:", reply_markup=MENU)


@router.callback_query(F.data.in_({"menu", "cancel"}))
async def cb_menu(c: CallbackQuery, state: FSMContext):
    await reset(state, c.from_user.id)
    await c.message.answer("منوی اصلی:", reply_markup=MENU)
    await c.answer()


@router.message(F.text == B_ADD_ACC)
async def t_add_acc(m: Message, state: FSMContext):
    await reset(state, m.from_user.id)
    await state.set_state(Add.phone)
    await m.answer("شماره رو با کد کشور بفرست، مثلا +98912xxxxxxx", reply_markup=CANCEL)


@router.message(F.text == B_ACCS)
async def t_accs(m: Message, state: FSMContext):
    await reset(state, m.from_user.id)
    await show_accounts(m)


@router.message(F.text == B_ADD_BOT)
async def t_add_bot(m: Message, state: FSMContext):
    await reset(state, m.from_user.id)
    await state.set_state(AddBot.script)
    await m.answer("اسکریپت JSON که ازم گرفتی رو همین‌جا پیست کن.", reply_markup=CANCEL)


@router.message(F.text == B_BOTS)
async def t_bots(m: Message, state: FSMContext):
    await reset(state, m.from_user.id)
    bots = await all_bots()
    if not bots:
        return await m.answer("باتی نیست.", reply_markup=BACK)
    btns = [[(f"🗑 حذف {d['bot']}", f"delbot:{k}", "danger")] for k, d in bots] + [[("🔙 منو", "menu")]]
    await m.answer("بات‌های ثبت‌شده:\n" + "\n".join(d["bot"] for _, d in bots), reply_markup=kb(btns))


@router.message(F.text == B_RUN)
async def t_run(m: Message, state: FSMContext):
    await reset(state, m.from_user.id)
    bots = await all_bots()
    if not bots:
        return await m.answer("اول یه بات اضافه کن.", reply_markup=BACK)
    btns = [[(d["bot"], f"pick:{k}", "primary")] for k, d in bots] + [[("🔙 منو", "menu")]]
    await m.answer("کدوم بات؟", reply_markup=kb(btns))


@router.message(F.text == B_LOG)
async def t_log(m: Message, state: FSMContext):
    await reset(state, m.from_user.id)
    rows = await db.pool.fetch(
        """SELECT a.phone, t.bot_key, t.status, t.detail FROM tasks t
           JOIN accounts a ON a.id=t.account_id ORDER BY t.id DESC LIMIT 15"""
    )
    text = "\n".join(
        f"{'✅' if r['status'] == 'done' else '❌'} {r['phone']} | {r['bot_key']} {r['detail']}" for r in rows
    ) or "خالیه."
    await m.answer(text, reply_markup=BACK)


# ---------- افزودن اکانت ----------
@router.message(Add.phone)
async def got_phone(m: Message, state: FSMContext):
    await state.update_data(phone=m.text.strip().replace(" ", ""))
    await state.set_state(Add.proxy)
    await m.answer(
        "پروکسی این اکانت رو بفرست، مثلا:\nsocks5://user:pass@host:port\nیا دکمه زیر رو بزن.",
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
        return await target.answer(f"خطا: {e}", reply_markup=BACK)
    PENDING[uid] = dict(client=client, phone=phone, proxy=proxy, hash=sent.phone_code_hash)
    await state.set_state(Add.code)
    await target.answer(
        "کد داخل اپ تلگرام همون اکانت میاد.\n"
        "کد رو با خط تیره بنویس، مثلا 1-2-3-4-5\n"
        "(پشت‌سرهم بفرستی تلگرام باطلش می‌کنه).",
        reply_markup=CANCEL,
    )


@router.callback_query(Add.proxy, F.data == "noproxy")
async def cb_noproxy(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await send_code(c.message, c.from_user.id, state, None)


@router.message(Add.proxy)
async def got_proxy(m: Message, state: FSMContext):
    proxy = m.text.strip()
    await try_delete(m)
    await send_code(m, m.from_user.id, state, proxy)


@router.message(Add.code)
async def got_code(m: Message, state: FSMContext):
    p = PENDING.get(m.from_user.id)
    if not p:
        await state.clear()
        return await m.answer("نشست پیدا نشد.", reply_markup=BACK)
    code = re.sub(r"\D", "", m.text)
    await try_delete(m)
    try:
        await p["client"].sign_in(p["phone"], code, phone_code_hash=p["hash"])
    except SessionPasswordNeededError:
        await state.set_state(Add.password)
        return await m.answer("رمز دو مرحله‌ای رو بفرست.", reply_markup=CANCEL)
    except PhoneCodeInvalidError:
        return await m.answer("کد اشتباهه، دوباره بفرست.", reply_markup=CANCEL)
    except PhoneCodeExpiredError:
        await drop_pending(m.from_user.id)
        await state.clear()
        return await m.answer("کد منقضی شد. دوباره از اول.", reply_markup=BACK)
    except Exception as e:
        await drop_pending(m.from_user.id)
        await state.clear()
        return await m.answer(f"خطا: {e}", reply_markup=BACK)
    await finish(m, state)


@router.message(Add.password)
async def got_password(m: Message, state: FSMContext):
    p = PENDING.get(m.from_user.id)
    if not p:
        await state.clear()
        return await m.answer("نشست پیدا نشد.", reply_markup=BACK)
    pw = m.text
    await try_delete(m)
    try:
        await p["client"].sign_in(password=pw)
    except PasswordHashInvalidError:
        return await m.answer("رمز اشتباهه، دوباره بفرست.", reply_markup=CANCEL)
    except Exception as e:
        await drop_pending(m.from_user.id)
        await state.clear()
        return await m.answer(f"خطا: {e}", reply_markup=BACK)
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
    await m.answer(f"✅ اضافه شد: {me.first_name} ({p['phone']})", reply_markup=MENU)


# ---------- اکانت‌ها ----------
async def show_accounts(target: Message):
    rows = await db.pool.fetch("SELECT id, phone, status FROM accounts ORDER BY id")
    if not rows:
        return await target.answer("اکانتی نیست.", reply_markup=BACK)
    text = "\n".join(f"{'✅' if r['status'] == 'active' else '☠️'} {r['phone']}" for r in rows)
    btns = [[(f"🗑 حذف {r['phone']}", f"delacc:{r['id']}", "danger")] for r in rows] + [[("🔙 منو", "menu")]]
    await target.answer(text, reply_markup=kb(btns))


@router.callback_query(F.data.startswith("delacc:"))
async def cb_delacc(c: CallbackQuery):
    await db.pool.execute("DELETE FROM accounts WHERE id=$1", int(c.data.split(":")[1]))
    await c.answer("حذف شد")
    await show_accounts(c.message)


# ---------- بات‌ها ----------
@router.message(AddBot.script)
async def got_script(m: Message, state: FSMContext):
    txt = re.sub(r"^```(?:json)?|```$", "", m.text.strip(), flags=re.M).strip()
    try:
        d = json.loads(txt)
    except Exception as e:
        return await m.answer(f"JSON خرابه: {e}\nدوباره پیست کن.", reply_markup=CANCEL)
    err = worker.validate(d)
    if err:
        return await m.answer(f"❌ {err}\nاصلاح کن و دوباره پیست کن.", reply_markup=CANCEL)
    await db.pool.execute(
        "INSERT INTO bot_defs(key, data) VALUES($1,$2) ON CONFLICT (key) DO UPDATE SET data=$2",
        worker.bot_key(d), json.dumps(d, ensure_ascii=False),
    )
    await state.clear()
    await m.answer(f"✅ بات اضافه شد: {d['bot']}", reply_markup=MENU)


async def all_bots():
    rows = await db.pool.fetch("SELECT key, data FROM bot_defs ORDER BY key")
    return [(r["key"], json.loads(r["data"])) for r in rows]


@router.callback_query(F.data.startswith("delbot:"))
async def cb_delbot(c: CallbackQuery):
    await db.pool.execute("DELETE FROM bot_defs WHERE key=$1", c.data.split(":")[1])
    await c.answer("حذف شد")
    await c.message.answer("بات حذف شد.", reply_markup=BACK)


# ---------- اجرا ----------
@router.callback_query(F.data.startswith("pick:"))
async def cb_pick(c: CallbackQuery):
    key = c.data.split(":")[1]
    n = await db.pool.fetchval("SELECT count(*) FROM accounts WHERE status='active'")
    await c.message.answer(
        f"چندتا اکانت؟ (اکانت فعال: {n})",
        reply_markup=kb([
            [(str(i), f"go:{key}:{i}", "success") for i in (1, 2, 3, 5)] + [("همه", f"go:{key}:9999", "success")],
            [("🔙 منو", "menu")],
        ]),
    )
    await c.answer()


@router.callback_query(F.data.startswith("go:"))
async def cb_go(c: CallbackQuery):
    _, key, n = c.data.split(":")

    async def notify(t: str):
        await c.message.answer(t)

    t = asyncio.create_task(worker.run_order(key, int(n), notify))
    TASKS.add(t)
    t.add_done_callback(TASKS.discard)
    await c.message.answer("🚀 سفارش شروع شد. نتیجه هر اکانت همین‌جا میاد.")
    await c.answer()
