"""🧭 کشف بات: یه بات رو با یکی از اکانت‌ها استارت می‌زنه، چیزهای قابل‌انجام رو نشون می‌ده،
هر چیزی که انتخاب کنی رو همون لحظه انجام می‌ده و آخرش از کارهات اسکریپت می‌سازه."""
import asyncio
import json
import re
import time

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

import db
import worker
from control_bot import B_WIZ, BACK, IS_OWNER, MENU_TEXTS, OWNER_MENU, kb

router = Router()
SESS: dict[int, "Sess"] = {}
IDLE_SECONDS = 420  # بعد از ۷ دقیقه بی‌حرکتی نشست بسته می‌شه (رم)
WZ_CANCEL = kb([[("❌ لغو", "wz:x", "danger")]])

# همه‌ی چیزهای کلیک‌شدنی صفحه‌ی مینی‌اپ
SCAN_JS = r"""() => {
  const out = [], seen = new Set();
  const vis = e => {
    const r = e.getBoundingClientRect(), s = getComputedStyle(e);
    return r.width > 10 && r.height > 10 && s.visibility !== 'hidden' && s.display !== 'none'
      && r.bottom > 0 && r.top < innerHeight && r.right > 0 && r.left < innerWidth;
  };
  document.querySelectorAll('*').forEach(e => {
    if (out.length >= 40) return;
    const tag = e.tagName.toLowerCase(), role = e.getAttribute('role');
    const clickable = ['button', 'a', 'summary'].includes(tag) || role === 'button' || role === 'tab'
      || e.onclick || getComputedStyle(e).cursor === 'pointer';
    if (!clickable || !vis(e)) return;
    const t = (e.innerText || e.value || e.getAttribute('aria-label') || '').trim().replace(/\s+/g, ' ').slice(0, 40);
    if (!t || seen.has(t)) return;
    seen.add(t);
    out.push({t, href: e.href || ''});
  });
  return out;
}"""


class Wz(StatesGroup):
    bot = State()
    proof = State()


class Sess:
    def __init__(self, uid, tgbot, bot, mode, client, row):
        self.uid, self.tgbot, self.bot, self.mode = uid, tgbot, bot, mode
        self.client, self.row = client, row
        self.pw = self.browser = self.ctx = self.page = self.task = None
        self.holds_sem = False
        self.in_app = False
        self.busy = False
        self.items: list[dict] = []
        self.chat_steps: list[dict] = []   # کارهای داخل چت بات (کلیک دکمه، جوین)
        self.app_joins: list[str] = []     # جوین‌هایی که توی مینی‌اپ پیدا شد
        self.actions: list[dict] = []      # کلیک‌های داخل مینی‌اپ
        self.webapp: dict | None = None    # {"button": متن} یا {"menu": True}
        self.popups: list[str] = []        # لینک تلگرامی که با کلیک باز شد
        self.opt = "ref"
        self.last = time.time()

    @property
    def count(self) -> int:
        return (len(self.chat_steps) + len(self.app_joins)
                + sum(1 for a in self.actions if "click" in a) + (1 if self.webapp else 0))


# ---------- مدیریت نشست ----------
async def close_sess(uid: int):
    s = SESS.pop(uid, None)
    if not s:
        return
    if s.task and s.task is not asyncio.current_task():
        s.task.cancel()
    for closer in (
        (s.browser.close() if s.browser else None),
        (s.pw.stop() if s.pw else None),
        s.client.disconnect(),
    ):
        if closer:
            try:
                await closer
            except Exception:
                pass
    if s.holds_sem:
        worker.WEB_SEM.release()


async def watchdog(uid: int):
    while True:
        await asyncio.sleep(30)
        s = SESS.get(uid)
        if not s:
            return
        if time.time() - s.last > IDLE_SECONDS:
            tg = s.tgbot
            await close_sess(uid)
            try:
                await tg.send_message(uid, "⌛️ نشست کشف چون بی‌حرکت بود بسته شد 🔒")
            except Exception:
                pass
            return


async def open_session(uid, tgbot, bot_name, mode) -> Sess:
    row = await db.pool.fetchrow("SELECT * FROM accounts WHERE status='active' ORDER BY id LIMIT 1")
    if not row:
        raise RuntimeError("اکانت فعالی نداری؛ اول یه اکانت اضافه کن ➕")
    client = worker.make_client(db.dec(row["session"]), row["proxy"])
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise RuntimeError("سشن اکانت مرده")
    s = Sess(uid, tgbot, bot_name, mode, client, row)
    SESS[uid] = s
    s.task = asyncio.create_task(watchdog(uid))
    await client.send_message(bot_name, "/start")
    await asyncio.sleep(5)
    return s


# ---------- اسکن ----------
def chan_target(url: str) -> str | None:
    """از لینک تلگرامی، هدف جوین رو درمیاره (یوزرنیم یا لینک دعوت). بات/لینک نامعتبر = None."""
    if not url or "start=" in url:
        return None
    m = worker.LINK.search(url)
    if not m:
        return None
    invite, name = m.group(1), m.group(2)
    if invite:
        return url
    low = name.lower()
    if low in worker.SKIP_NAMES or low.endswith("bot") or not worker.USERNAME.fullmatch(name):
        return None
    return name


async def scan_chat(s: Sess) -> list[dict]:
    items, seen = [], set()

    def add(it):
        key = (it["k"], it["t"])
        if key not in seen:
            seen.add(key)
            items.append(it)

    msgs = [m for m in await s.client.get_messages(s.bot, limit=6) if not m.out][:3]
    for m in msgs:
        for b in worker._flat_buttons(m):
            raw, url = b.button, getattr(b.button, "url", None)
            if type(raw).__name__ in ("KeyboardButtonWebView", "KeyboardButtonSimpleWebView"):
                add({"k": "webapp", "t": b.text})
            elif url:
                tgt = chan_target(url)
                if tgt:
                    add({"k": "join", "t": tgt, "label": b.text})
            else:
                add({"k": "click", "t": b.text})
        for ent, txt in m.get_entities_text():
            tgt = chan_target(getattr(ent, "url", None) or txt)
            if tgt:
                add({"k": "join", "t": tgt})
    if s.mode == "app":
        try:
            from telethon import utils
            from telethon.tl.functions.users import GetFullUserRequest

            user = utils.get_input_user(await s.client.get_input_entity(s.bot))
            full = await s.client(GetFullUserRequest(user))
            mb = getattr(full.full_user.bot_info, "menu_button", None)
            if getattr(mb, "url", None):
                add({"k": "webapp", "t": "منوی بات", "menu": True})
        except Exception:
            pass
        items.sort(key=lambda i: i["k"] != "webapp")
    else:
        items = [i for i in items if i["k"] != "webapp"]
    return items


async def scan_app(s: Sess) -> list[dict]:
    items, seen = [], set()
    for el in await s.page.evaluate(SCAN_JS):
        tgt = chan_target(el.get("href", ""))
        it = {"k": "join", "t": tgt, "label": el["t"]} if tgt else {"k": "click", "t": el["t"]}
        if (it["k"], it["t"]) not in seen:
            seen.add((it["k"], it["t"]))
            items.append(it)
    for url in s.popups:
        tgt = chan_target(url)
        if tgt and ("join", tgt) not in seen:
            seen.add(("join", tgt))
            items.append({"k": "join", "t": tgt, "label": f"لینک پیداشده: {tgt}"})
    return items


async def scan(s: Sess) -> list[dict]:
    return (await (scan_app(s) if s.in_app else scan_chat(s)))[:30]


# ---------- انجام کار ----------
async def on_popup(s: Sess, p):
    """وقتی مینی‌اپ لینک تلگرامی (مثلا کانال) باز کنه، لینکش رو ثبت می‌کنیم."""
    try:
        await p.wait_for_load_state("commit", timeout=8000)
    except Exception:
        pass
    url = p.url or ""
    if "t.me" in url or "telegram.me" in url:
        s.popups.append(url)
    try:
        await p.close()
    except Exception:
        pass


async def open_app(s: Sess, it: dict):
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        raise RuntimeError("Playwright نصب نیست (باید با Dockerfile دیپلوی بشه)")
    step = {"menu": True} if it.get("menu") else {"button": it["t"]}
    url = await worker.webview_url(s.client, s.bot, step, "")
    await worker.WEB_SEM.acquire()
    s.holds_sem = True
    s.pw = await async_playwright().start()
    s.browser = await s.pw.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
    s.ctx = await s.browser.new_context(
        user_agent=worker.MOBILE_UA, viewport={"width": 390, "height": 844},
        is_mobile=True, has_touch=True, proxy=worker.pw_proxy(s.row["proxy"]),
    )
    s.page = await s.ctx.new_page()
    s.ctx.on("page", lambda p: asyncio.create_task(on_popup(s, p)))
    await s.page.goto(url, wait_until="domcontentloaded", timeout=45000)
    await asyncio.sleep(8)
    s.in_app = True
    s.webapp = step
    return []


async def app_click(s: Sess, text: str):
    try:
        await s.page.get_by_text(text, exact=True).first.click(timeout=6000)
    except Exception:
        await s.page.get_by_text(text).first.click(timeout=6000)


async def do_item(s: Sess, it: dict) -> list[str]:
    k = it["k"]
    if k == "webapp":
        return await open_app(s, it)
    if k == "join":
        notes = await worker.join_targets(s.client, [it["t"]])
        if s.in_app:
            if it["t"] not in s.app_joins:
                s.app_joins.append(it["t"])
            s.popups = [u for u in s.popups if chan_target(u) != it["t"]]
        else:
            s.chat_steps.append({"do": "join", "targets": [it["t"]], "label": "جوین " + it["t"][:30]})
        return notes
    if s.in_app:
        await app_click(s, it["t"])
        s.actions += [{"click": it["t"]}, {"wait": 2}]
        await asyncio.sleep(2.5)
        return []
    msg, btn = await worker.find_button(s.client, s.bot, it["t"], timeout=6)
    if not msg:
        raise RuntimeError("دکمه پیدا نشد")
    try:
        await btn.click()
    except Exception as e:
        if "Timeout" not in type(e).__name__:
            raise
    s.chat_steps.append({"do": "click_button", "text": it["t"]})
    await asyncio.sleep(3)
    return []


def build_script(s: Sess, opt: str, proof: str) -> dict:
    start = {"do": "start", "label": "استارت"}
    if opt != "ref":
        start["param"] = ""
    steps = [start, {"do": "wait", "sec": [4, 6]}]
    for st in s.chat_steps:
        steps += [st, {"do": "wait", "sec": [3, 5]}]
    if s.app_joins:
        steps += [{"do": "join", "targets": list(s.app_joins), "label": "جوین کانال‌های مینی‌اپ"},
                  {"do": "wait", "sec": [3, 5]}]
    if s.webapp:
        w = {"do": "open_webapp", **s.webapp, "label": "مینی‌اپ", "wait": [8, 12], "actions": list(s.actions)}
        if opt == "ref":
            w["start_param"] = "{ref}"
        steps.append(w)
    d = {"bot": "@" + s.bot, "notify_steps": True, "multi_account_proof": proof, "steps": steps}
    if opt != "ref":
        d["no_ref"] = True
    if opt == "daily":
        d["daily"] = True
    return d


# ---------- نمایش ----------
def keyboard(s: Sess):
    rows, row = [], []
    for i, it in enumerate(s.items):
        emoji = {"click": "🖱", "join": "📢", "webapp": "🌐"}[it["k"]]
        row.append(((emoji + " " + (it.get("label") or it["t"]))[:32], f"wz:i:{i}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([("💾 ذخیره", "wz:save", "success"), ("🔄 اسکن", "wz:rescan", "primary")])
    rows.append([("❌ لغو", "wz:x", "danger")])
    return kb(rows)


async def show(msg: Message, s: Sess, note: str = ""):
    s.items = await scan(s)
    if s.in_app:
        where, ctxt = "🌐 داخل مینی‌اپ", await worker.page_text(s.page)
    else:
        last = await worker.last_msg(s.client, s.bot, timeout=3)
        where, ctxt = "💬 چت بات", ((last.raw_text or "") if last else "")
    text = f"🧭 {where} | کارهای ثبت‌شده: {s.count}\n"
    if note:
        text += note + "\n"
    if ctxt:
        text += f"\n📄 {ctxt[:350]}\n"
    text += ("\nیکی رو انتخاب کن تا همین الان انجامش بدم 👇" if s.items
             else "\n😶 چیزی پیدا نشد. 🔄 اسکن بزن یا 💾 ذخیره کن.")
    await msg.answer(text, reply_markup=keyboard(s))


# ---------- هندلرها ----------
@router.message(IS_OWNER, F.text == B_WIZ)
async def wz_entry(m: Message, state: FSMContext):
    await close_sess(m.from_user.id)
    await state.clear()
    await state.set_state(Wz.bot)
    await m.answer("🧭 یوزرنیم بات رو بفرست (مثلا @SomeBot) 👇", reply_markup=WZ_CANCEL)


@router.message(IS_OWNER, Wz.bot, ~F.text.in_(MENU_TEXTS))
async def wz_bot(m: Message, state: FSMContext):
    name = (m.text or "").strip().lstrip("@")
    if not re.fullmatch(r"[A-Za-z0-9_]{4,32}", name):
        return await m.answer("🤨 یوزرنیم درست نیست! مثلا @SomeBot", reply_markup=WZ_CANCEL)
    await state.update_data(bot=name)
    await m.answer(
        "🎛 این بات مینی‌اپ داره؟",
        reply_markup=kb([[("📱 با مینی‌اپ", "wz:mode:app", "success"), ("💬 بدون مینی‌اپ", "wz:mode:chat", "primary")],
                         [("❌ لغو", "wz:x", "danger")]]),
    )


@router.callback_query(IS_OWNER, F.data.startswith("wz:mode:"))
async def wz_mode(c: CallbackQuery, state: FSMContext):
    name = (await state.get_data()).get("bot")
    await c.answer()
    if not name:
        return await c.message.answer("⌛️ نشست گم شد، از 🧭 دوباره شروع کن", reply_markup=BACK)
    await state.clear()
    await c.message.answer("⏳ دارم با یکی از اکانتا استارت می‌زنم و شناسایی می‌کنم... 🔍")
    try:
        s = await open_session(c.from_user.id, c.bot, name, c.data.split(":")[2])
        await show(c.message, s)
    except Exception as e:
        await close_sess(c.from_user.id)
        await c.message.answer(f"💥 نشد: {e}", reply_markup=BACK)


@router.callback_query(IS_OWNER, F.data.startswith("wz:i:"))
async def wz_item(c: CallbackQuery):
    s = SESS.get(c.from_user.id)
    if not s:
        return await c.answer("⌛️ نشست بسته شده، از 🧭 دوباره شروع کن", show_alert=True)
    if s.busy:
        return await c.answer("⏳ صبر کن، کار قبلی هنوز تموم نشده")
    i = int(c.data.split(":")[2])
    if i >= len(s.items):
        return await c.answer("لیست عوض شده، 🔄 اسکن بزن", show_alert=True)
    s.busy, s.last = True, time.time()
    await c.answer("⏳ انجام می‌شه...")
    try:
        notes = await do_item(s, s.items[i])
        await show(c.message, s, "✅ انجام شد" + (" | " + "; ".join(notes) if notes else ""))
    except Exception as e:
        await c.message.answer(f"💥 نشد: {e}")
        try:
            await show(c.message, s)
        except Exception:
            pass
    finally:
        s.busy = False


@router.callback_query(IS_OWNER, F.data == "wz:rescan")
async def wz_rescan(c: CallbackQuery):
    s = SESS.get(c.from_user.id)
    if not s:
        return await c.answer("⌛️ نشست بسته شده", show_alert=True)
    s.last = time.time()
    await c.answer("🔄")
    try:
        await show(c.message, s)
    except Exception as e:
        await c.message.answer(f"💥 اسکن نشد: {e}")


@router.callback_query(IS_OWNER, F.data == "wz:save")
async def wz_save(c: CallbackQuery):
    s = SESS.get(c.from_user.id)
    if not s:
        return await c.answer("⌛️ نشست بسته شده", show_alert=True)
    if s.count == 0:
        return await c.answer("هنوز هیچ کاری انتخاب نکردی!", show_alert=True)
    s.last = time.time()
    await c.answer()
    await c.message.answer(
        "💾 این بات چه جوری اجرا بشه؟",
        reply_markup=kb([[("🔗 با لینک رفرال", "wz:fin:ref", "success")],
                         [("🚫 بدون رفرال", "wz:fin:noref", "primary"), ("📆 روزانه", "wz:fin:daily", "primary")]]),
    )


@router.callback_query(IS_OWNER, F.data.startswith("wz:fin:"))
async def wz_fin(c: CallbackQuery, state: FSMContext):
    s = SESS.get(c.from_user.id)
    if not s:
        return await c.answer("⌛️ نشست بسته شده", show_alert=True)
    s.opt = c.data.split(":")[2]
    await c.answer()
    await state.set_state(Wz.proof)
    await c.message.answer(
        "📜 لینک یا توضیح مدرکی که نشون می‌ده این بات چندحسابی رو مجاز می‌دونه بفرست (اجباریه) 👇",
        reply_markup=WZ_CANCEL,
    )


@router.message(IS_OWNER, Wz.proof, ~F.text.in_(MENU_TEXTS))
async def wz_proof(m: Message, state: FSMContext):
    s = SESS.get(m.from_user.id)
    if not s:
        await state.clear()
        return await m.answer("⌛️ نشست بسته شده", reply_markup=BACK)
    proof = (m.text or "").strip()
    d = build_script(s, s.opt, proof)
    err = worker.validate(d)
    if err:
        return await m.answer(f"❌ {err}\nدوباره بفرست 🔁", reply_markup=WZ_CANCEL)
    await db.pool.execute(
        "INSERT INTO bot_defs(key, data) VALUES($1,$2) ON CONFLICT (key) DO UPDATE SET data=$2",
        worker.bot_key(d), json.dumps(d, ensure_ascii=False),
    )
    await state.clear()
    await close_sess(m.from_user.id)
    await m.answer(f"🎉 اسکریپت {d['bot']} ساخته و ذخیره شد! 🤖🔥", reply_markup=OWNER_MENU)
    text = json.dumps(d, ensure_ascii=False, indent=1)
    if len(text) < 3500:
        await m.answer(text)


@router.callback_query(IS_OWNER, F.data == "wz:x")
async def wz_cancel(c: CallbackQuery, state: FSMContext):
    await close_sess(c.from_user.id)
    await state.clear()
    await c.answer("لغو شد")
    await c.message.answer("🧭 کشف بات لغو شد.", reply_markup=OWNER_MENU)
