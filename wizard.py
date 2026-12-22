"""🧭 کشف بات: یه بات رو با یکی از اکانت‌ها استارت می‌زنه، چیزهای قابل‌انجام رو نشون می‌ده،
هر چیزی که انتخاب کنی رو همون لحظه انجام می‌ده و آخرش از کارهات اسکریپت می‌سازه."""
import asyncio
import json
import re
import time

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Message

import db
import worker
from control_bot import B_WIZ, BACK, IS_OWNER, MENU_TEXTS, OWNER_MENU, kb

router = Router()
SESS: dict[int, "Sess"] = {}
IDLE_SECONDS = 600  # بعد از ۱۰ دقیقه بی‌حرکتی نشست بسته می‌شه (رم)
WZ_CANCEL = kb([[("❌ لغو", "wz:x", "danger")]])

# تلگرام جعلی: لینک‌هایی که مینی‌اپ باز می‌کنه و دکمه‌ی اصلی تلگرام رو ثبت می‌کنه
BRIDGE_JS = r"""
window.__wz = {links: [], main: null};
const add = EventTarget.prototype.addEventListener;
EventTarget.prototype.addEventListener = function (type, ...rest) {
  if (this instanceof Element && /^(click|pointerdown|pointerup|touchstart|touchend|mousedown)$/.test(type)) this.__wzc = 1;
  return add.call(this, type, ...rest);
};
window.TelegramWebviewProxy = {postEvent: (type, data) => {
  let d = {}; try { d = JSON.parse(data || '{}') || {}; } catch (e) {}
  if (type === 'web_app_open_tg_link') window.__wz.links.push('https://t.me' + d.path_full);
  if (type === 'web_app_open_link') window.__wz.links.push(d.url);
  if (type === 'web_app_setup_main_button') window.__wz.main = d.is_visible ? d.text : null;
}};
"""

# همه‌ی چیزهای کلیک‌شدنیِ قابل‌دیدن (حتی آیکون بدون متن)
SCAN_JS = r"""() => {
  const out = [], W = innerWidth, H = innerHeight;
  const ptr = e => e && getComputedStyle(e).cursor === 'pointer';
  const handler = e => {
    if (e.__wzc) return true;
    const k = Object.keys(e).find(k => k.startsWith('__reactProps')), p = k ? e[k] : e._vei;
    return !!p && ['onClick', 'onPointerDown', 'onPointerUp', 'onTouchStart', 'onTouchEnd', 'onMouseDown'].some(n => p[n]);
  };
  for (const e of document.querySelectorAll('body *')) {
    if (out.length >= 35) break;
    const tag = e.tagName.toLowerCase(), role = e.getAttribute('role');
    const click = ['button', 'a', 'input', 'textarea', 'select', 'summary'].includes(tag)
      || ['button', 'tab', 'link', 'switch', 'menuitem'].includes(role) || e.onclick
      || (ptr(e) && !ptr(e.parentElement));
    const r = e.getBoundingClientRect();
    if (!click && !(handler(e) && r.width * r.height < W * H * 0.5)) continue;
    const x = r.left + r.width / 2, y = r.top + r.height / 2;
    if (r.width < 14 || r.height < 14 || x < 0 || x > W || y < 0 || y > H) continue;
    const top = document.elementFromPoint(x, y);
    if (!top || !(e.contains(top) || top.contains(e))) continue;  // زیر پاپ‌آپ
    if (out.some(o => Math.abs(o.x - x) < 6 && Math.abs(o.y - y) < 6)) continue;
    const t = (e.innerText || e.value || e.getAttribute('aria-label') || e.title
      || e.querySelector('img[alt]')?.alt || '').trim().replace(/\s+/g, ' ').slice(0, 40);
    out.push({t, x: Math.round(x), y: Math.round(y), l: r.left, top: r.top, w: r.width, h: r.height, href: e.href || ''});
  }
  return out;
}"""

# کادر و شماره روی عکس
DRAW_JS = r"""(boxes) => {
  const ov = document.createElement('div'); ov.id = '__ov';
  ov.style.cssText = 'position:fixed;inset:0;pointer-events:none;z-index:2147483647';
  boxes.forEach((b, i) => {
    const d = document.createElement('div');
    d.style.cssText = `position:absolute;left:${b.l}px;top:${b.top}px;width:${b.w}px;height:${b.h}px;border:2px solid #ff0055;box-sizing:border-box`;
    d.innerHTML = `<span style="background:#ff0055;color:#fff;font:bold 13px sans-serif;padding:0 4px">${i + 1}</span>`;
    ov.appendChild(d);
  });
  document.documentElement.appendChild(ov);
}"""
UNDRAW_JS = "() => document.getElementById('__ov')?.remove()"
GRID_COLS, GRID_ROWS, CW, CH = 6, 9, 65, 93


def cell_box(i: int) -> dict:
    return {"l": (i % GRID_COLS) * CW, "top": (i // GRID_COLS) * CH, "w": CW, "h": CH}


class Wz(StatesGroup):
    bot = State()
    proof = State()
    typing = State()


class Sess:
    def __init__(self, uid, tgbot, bot, mode, client, row):
        self.uid, self.tgbot, self.bot, self.mode = uid, tgbot, bot, mode
        self.client, self.row = client, row
        self.pw = self.browser = self.ctx = self.page = self.cdp = self.task = None
        self.grid = False
        self.main_text = None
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
                + len(self.actions) + (1 if self.webapp else 0))


# ---------- مدیریت نشست ----------
async def close_sess(uid: int):
    s = SESS.pop(uid, None)
    if not s:
        return
    if s.task and s.task is not asyncio.current_task():
        s.task.cancel()
    await close_browser(s)
    try:
        await s.client.disconnect()
    except Exception:
        pass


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

    msgs = [m for m in await s.client.get_messages(s.bot, limit=15) if not m.out][:6]
    for m in msgs:
        for b in worker._flat_buttons(m):
            raw, url = b.button, getattr(b.button, "url", None)
            if type(raw).__name__ in ("KeyboardButtonWebView", "KeyboardButtonSimpleWebView"):
                add({"k": "webapp", "t": b.text})
            elif url and worker.parse_app_link(url):
                add({"k": "webapp", "t": b.text, "link": url})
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
    # منوی خود بات (دکمه‌ی منو + دستورها)
    try:
        from telethon import utils
        from telethon.tl.functions.users import GetFullUserRequest

        user = utils.get_input_user(await s.client.get_input_entity(s.bot))
        info = (await s.client(GetFullUserRequest(user))).full_user.bot_info
        mb = getattr(info, "menu_button", None)
        if getattr(mb, "url", None):
            add({"k": "webapp", "t": "منوی بات", "label": "منو: " + (getattr(mb, "text", "") or ""), "menu": True})
        for cmd in (getattr(info, "commands", None) or [])[:8]:
            add({"k": "send", "t": "/" + cmd.command, "label": f"/{cmd.command} {cmd.description}"})
    except Exception:
        pass
    if s.mode == "app":
        items.sort(key=lambda i: i["k"] != "webapp")
    return items


async def scan_app(s: Sess) -> list[dict]:
    items = []
    found = await s.page.evaluate(SCAN_JS)
    for frame in s.page.frames[1:]:
        try:
            box = await (await frame.frame_element()).bounding_box()
            if box and box["width"] > 40:
                for el in await frame.evaluate(SCAN_JS):
                    for key, off in (("x", "x"), ("l", "x"), ("y", "y"), ("top", "y")):
                        el[key] += box[off]
                    found.append(el)
        except Exception:
            pass
    for el in found[:45]:
        tgt = chan_target(el["href"])
        items.append({**el, "k": "join", "t": tgt, "label": el["t"]} if tgt else {**el, "k": "el"})
    extra = await s.page.evaluate("() => window.__wz || {links: [], main: null}")
    s.main_text = extra["main"]
    for url in s.popups + extra["links"]:
        tgt = chan_target(url)
        if tgt and tgt not in s.app_joins and all(i["t"] != tgt for i in items):
            items.append({"k": "join", "t": tgt, "label": "لینک: " + tgt})
    return items


async def scan(s: Sess) -> list[dict]:
    return (await scan_app(s)) if s.in_app else (await scan_chat(s))[:30]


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


async def close_browser(s: Sess):
    """مرورگر رو می‌بنده و قفل رو آزاد می‌کنه (بعد از خطا هم)."""
    for closer in ((s.browser.close() if s.browser else None), (s.pw.stop() if s.pw else None)):
        if closer:
            try:
                await asyncio.wait_for(closer, 10)
            except Exception:
                pass
    s.pw = s.browser = s.ctx = s.page = s.cdp = None
    s.in_app = False
    if s.holds_sem:
        s.holds_sem = False
        worker.WEB_SEM.release()


async def open_app(s: Sess, it: dict):
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        raise RuntimeError("Playwright نصب نیست! این سرویس باید از نوع Docker باشه (نه Python)")

    async def stage(title: str, job, timeout: int):
        try:
            await s.tgbot.send_message(s.uid, f"⏳ {title}...")
        except Exception:
            pass
        s.last = time.time()
        try:
            return await asyncio.wait_for(job, timeout)
        except asyncio.TimeoutError:
            raise RuntimeError(f"مرحله «{title}» بیشتر از {timeout} ثانیه طول کشید")
        except Exception as e:
            raise RuntimeError(f"مرحله «{title}»: {type(e).__name__}: {str(e)[:300]}")

    await close_browser(s)
    step = ({"menu": True} if it.get("menu") else
            {"link": it["link"]} if it.get("link") else {"button": it["t"]})
    try:
        url = await stage("۱/۳ گرفتن لینک مینی‌اپ از تلگرام", worker.webview_url(s.client, s.bot, step, ""), 45)
        await stage("منتظر آزاد شدن مرورگر (اگه سفارشی در حال اجراست)", worker.WEB_SEM.acquire(), 120)
        s.holds_sem = True

        async def launch():
            s.pw = await async_playwright().start()
            s.browser = await s.pw.chromium.launch(args=[
                "--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu",
                "--no-zygote", "--renderer-process-limit=1",
            ])
            s.ctx = await s.browser.new_context(
                user_agent=worker.MOBILE_UA, viewport={"width": 390, "height": 844},
                is_mobile=True, has_touch=True, proxy=worker.pw_proxy(s.row["proxy"]),
            )
            await s.ctx.add_init_script(BRIDGE_JS)
            s.page = await s.ctx.new_page()
            s.cdp = await s.ctx.new_cdp_session(s.page)
            s.ctx.on("page", lambda p: asyncio.create_task(on_popup(s, p)))

        await stage("۲/۳ روشن کردن مرورگر", launch(), 60)
        await stage("۳/۳ لود صفحه‌ی مینی‌اپ", s.page.goto(url, wait_until="domcontentloaded", timeout=60000), 70)
        await worker.settle(s.page)
        await asyncio.sleep(6)
    except BaseException:
        await close_browser(s)
        raise
    s.in_app = True
    s.webapp = step
    return []


async def app_act(s: Sess, act: dict):
    """کار رو زنده اجرا می‌کنه (با همون کد اجرای سفارش) و ثبتش می‌کنه."""
    await worker.run_actions(s.page, s.cdp, [act], [])
    s.actions.append(act)


def element_action(it: dict) -> dict:
    xy = [it["x"], it["y"]]
    # متنِ عددی (موجودی، تایمر) عوض می‌شه، پس با مختصات ثبت می‌شه
    if it["t"] and not re.search(r"\d{2,}|\d[:.,]\d", it["t"]):
        return {"click": it["t"], "xy": xy}
    return {"tap": xy}


async def do_item(s: Sess, it: dict) -> list[str]:
    k = it["k"]
    if k == "webapp":
        return await open_app(s, it)
    if k == "join":
        notes = await worker.join_targets(s.client, [it["t"]])
        if s.in_app:
            if it["t"] not in s.app_joins:
                s.app_joins.append(it["t"])
        else:
            s.chat_steps.append({"do": "join", "targets": [it["t"]], "label": "جوین " + it["t"][:30]})
        return notes
    if k == "el":
        await s.page.touchscreen.tap(it["x"], it["y"])
        await worker.settle(s.page)
        await asyncio.sleep(2)
        s.actions.append(element_action(it))
        return []
    if k == "send":
        await s.client.send_message(s.bot, it["t"])
        s.chat_steps.append({"do": "send", "text": it["t"]})
        await asyncio.sleep(3)
        return []
    msg, btn = await worker.find_button(s.client, s.bot, it["t"], timeout=6)
    if not msg:
        raise RuntimeError("دکمه پیدا نشد")
    answer = None
    try:
        answer = await btn.click()
    except Exception as e:
        if "Timeout" not in type(e).__name__:
            raise
    s.chat_steps.append({"do": "click_button", "text": it["t"]})
    await asyncio.sleep(3)
    alert = getattr(answer, "message", None)
    return [f"پیام بات: {alert}"] if isinstance(alert, str) else []


def with_waits(actions: list[dict]) -> list[dict]:
    out = []
    for a in actions:
        out.append(a)
        if "wait" not in a:
            out.append({"wait": 0.5 if ("swipe" in a or "repeat" in a) else 2})
    return out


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
        w = {"do": "open_webapp", **s.webapp, "label": "مینی‌اپ", "wait": [8, 12], "actions": with_waits(s.actions)}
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
    bottom = [[("💾 ذخیره", "wz:save", "success"), ("❌ لغو", "wz:x", "danger")]]
    rows, row = [], []
    if s.in_app:
        if s.grid:
            cells = [(str(i + 1), f"wz:c:{i}") for i in range(GRID_COLS * GRID_ROWS)]
            rows = [cells[i:i + GRID_COLS] for i in range(0, len(cells), GRID_COLS)]
            return kb(rows + [[("🔲 بستن شبکه", "wz:a:grid", "primary")]] + bottom)
        for i, it in enumerate(s.items):
            row.append((("📢" if it["k"] == "join" else "") + str(i + 1), f"wz:i:{i}"))
            if len(row) == 6:
                rows.append(row)
                row = []
        rows += [row] if row else []
        if s.main_text:
            rows.append([(f"🔵 {s.main_text[:30]}", "wz:a:main", "primary")])
        rows += [
            [("⬆️", "wz:a:up"), ("⬇️", "wz:a:down"), ("⬅️", "wz:a:left"), ("➡️", "wz:a:right")],
            [("📜 پایین", "wz:a:sdown"), ("📜 بالا", "wz:a:sup"), ("↩️ برگشت", "wz:a:back")],
            [("🔲 شبکه", "wz:a:grid"), ("⌨️ تایپ", "wz:a:type"), ("⏳ ۵ ثانیه", "wz:a:wait")],
            [("🔁 آخری ×۵", "wz:a:rep"), ("⌫ حذف آخری", "wz:a:undo"), ("📸 عکس تازه", "wz:rescan")],
        ]
        return kb(rows + bottom)
    for i, it in enumerate(s.items):
        emoji = {"click": "🖱", "join": "📢", "webapp": "🌐", "send": "💬"}[it["k"]]
        row.append(((emoji + " " + (it.get("label") or it["t"]))[:32], f"wz:i:{i}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    rows += [row] if row else []
    rows.append([("⌨️ ارسال متن", "wz:a:type"), ("🔄 اسکن", "wz:rescan", "primary")])
    return kb(rows + bottom)


async def show(msg: Message, s: Sess, note: str = ""):
    s.items = await scan(s)
    head = f"🧭 کارهای ثبت‌شده: {s.count}" + (f"\n{note}" if note else "")
    if not s.in_app:
        last = await worker.last_msg(s.client, s.bot, timeout=3)
        ctxt = (last.raw_text or "")[:350] if last else ""
        return await msg.answer(f"{head}\n\n📄 {ctxt}\n\nیکی رو انتخاب کن 👇", reply_markup=keyboard(s))
    boxes = [cell_box(i) for i in range(GRID_COLS * GRID_ROWS)] if s.grid else [
        i if "x" in i else {"l": -99, "top": -99, "w": 0, "h": 0} for i in s.items]
    await s.page.evaluate(DRAW_JS, boxes)
    try:
        shot = await s.page.screenshot(type="jpeg", quality=80)
    finally:
        await s.page.evaluate(UNDRAW_JS)
    canvas = await s.page.evaluate(
        "() => [...document.querySelectorAll('canvas')].some(c => c.clientWidth * c.clientHeight > innerWidth * innerHeight * 0.3)")
    if canvas:
        head += "\n🎮 بازی تشخیص داده شد: از فلش‌ها یا 🔲 شبکه استفاده کن"
    names = [f"{i + 1}. {(it.get('label') or it['t'] or 'آیکون')[:18]}" for i, it in enumerate(s.items)]
    caption = head + ("" if s.grid else "\n" + " | ".join(names))
    await msg.answer_photo(BufferedInputFile(shot, "app.jpg"), caption=caption[:1000], reply_markup=keyboard(s))


async def act_and_show(c: CallbackQuery, s: Sess, job):
    """یه کار رو انجام می‌ده و صفحه‌ی جدید رو نشون می‌ده (قفل ضد دوبارکلیک)."""
    if s.busy:
        return await c.answer("⏳ صبر کن، کار قبلی هنوز تموم نشده")
    s.busy, s.last = True, time.time()
    await c.answer("⏳")
    try:
        notes = await job()
        await show(c.message, s, "✅ انجام شد " + "; ".join(notes or []))
    except Exception as e:
        await c.message.answer(f"💥 نشد: {e}"[:1000])
        try:
            await show(c.message, s)
        except Exception:
            pass
    finally:
        s.busy, s.last = False, time.time()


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
    i = int(c.data.split(":")[2])
    if not s or i >= len(s.items):
        return await c.answer("⌛️ این دکمه قدیمیه، از عکس آخر استفاده کن", show_alert=True)
    it = s.items[i]
    await act_and_show(c, s, lambda: do_item(s, it))


@router.callback_query(IS_OWNER, F.data.startswith("wz:c:"))
async def wz_cell(c: CallbackQuery):
    s = SESS.get(c.from_user.id)
    if not s or not s.in_app:
        return await c.answer("⌛️ نشست بسته شده", show_alert=True)
    b = cell_box(int(c.data.split(":")[2]))
    await act_and_show(c, s, lambda: app_act(s, {"tap": [b["l"] + CW // 2, b["top"] + CH // 2]}))


@router.callback_query(IS_OWNER, F.data.startswith("wz:a:"))
async def wz_action(c: CallbackQuery, state: FSMContext):
    s = SESS.get(c.from_user.id)
    name = c.data.split(":")[2]
    if not s or (name != "type" and not s.in_app):
        return await c.answer("⌛️ نشست بسته شده", show_alert=True)
    if name == "type":
        await c.answer()
        await state.set_state(Wz.typing)
        return await c.message.answer("⌨️ متنی که باید نوشته/ارسال بشه رو بفرست 👇", reply_markup=WZ_CANCEL)

    async def job():
        if name == "grid":
            s.grid = not s.grid
        elif name == "undo":
            if s.actions:
                s.actions.pop()
                return ["(آخرین کار از اسکریپت حذف شد؛ روی صفحه برنمی‌گرده)"]
        elif name == "rep":
            if s.actions:
                await app_act(s, {"repeat": 5, "actions": [s.actions[-1], {"wait": 0.5}]})
        else:
            act = {"up": {"swipe": "up"}, "down": {"swipe": "down"}, "left": {"swipe": "left"},
                   "right": {"swipe": "right"}, "sdown": {"scroll": 500}, "sup": {"scroll": -500},
                   "back": {"back": True}, "wait": {"wait": 5}, "main": {"main_button": True}}[name]
            await app_act(s, act)

    await act_and_show(c, s, job)


@router.message(IS_OWNER, Wz.typing, ~F.text.in_(MENU_TEXTS))
async def wz_type(m: Message, state: FSMContext):
    s = SESS.get(m.from_user.id)
    await state.clear()
    if not s or not m.text:
        return await m.answer("⌛️ نشست بسته شده", reply_markup=BACK)
    s.last = time.time()
    try:
        if s.in_app:
            await app_act(s, {"type": m.text})
        else:
            await do_item(s, {"k": "send", "t": m.text})
        await show(m, s, "✅ انجام شد")
    except Exception as e:
        await m.answer(f"💥 نشد: {e}"[:1000])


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
