import asyncio
import json
import os
import random
import re
from urllib.parse import urlparse

from telethon import TelegramClient
from telethon.errors import FloodWaitError, UserAlreadyParticipantError
from telethon.sessions import StringSession
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import ImportChatInviteRequest

import db

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
# سرعت: چندتا اکانت هم‌زمان و فاصله‌ی تصادفی بین شروعشون (ثانیه)
CONCURRENCY = int(os.getenv("CONCURRENCY", "3"))
MIN_DELAY = float(os.getenv("MIN_DELAY", "5"))
MAX_DELAY = float(os.getenv("MAX_DELAY", "20"))
LINK = re.compile(r"(?:https?://)?(?:t|telegram)\.me/(\+|joinchat/)?([A-Za-z0-9_-]+)")
USERNAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}")
SKIP_NAMES = {"share", "addstickers", "addemoji", "addtheme", "setlanguage", "proxy",
              "socks", "c", "addlist", "boost", "giftcode", "invoice", "login", "iv", "m"}
ALLOWED = {"start", "send", "wait", "join_channels", "click_button", "open_webapp", "webapp_http"}


class SessionDead(Exception):
    pass


# ---------- تعریف بات‌ها ----------
def validate(d) -> str | None:
    """None یعنی معتبره؛ وگرنه متن خطا برمی‌گردونه."""
    if not isinstance(d, dict):
        return "اسکریپت باید یه آبجکت JSON باشه."
    for k in ("bot", "steps"):
        if not d.get(k):
            return f"فیلد «{k}» نیست."
    proof = str(d.get("multi_account_proof", "")).strip()
    if not proof or proof.upper().startswith("PUT_"):
        return "فیلد multi_account_proof خالیه. لینک قانونی که چندحسابی رو مجاز کرده باید باشه."
    if not isinstance(d["steps"], list):
        return "steps باید لیست باشه."
    for s in d["steps"]:
        if not isinstance(s, dict) or s.get("do") not in ALLOWED:
            return f"مرحله نامعتبر: {s}"
        if s["do"] == "wait" and not (isinstance(s.get("sec"), list) and len(s["sec"]) == 2):
            return "مرحله wait باید sec:[کمترین, بیشترین] داشته باشه."
        if s["do"] in ("click_button", "send") and not s.get("text"):
            return f"مرحله {s['do']} باید text داشته باشه."
        if s["do"] in ("open_webapp", "webapp_http") and not (s.get("app") or s.get("button") or s.get("menu")):
            return f"مرحله {s['do']} باید یکی از app یا button یا menu رو داشته باشه."
        if s["do"] == "webapp_http" and not (isinstance(s.get("requests"), list) and s["requests"]):
            return "مرحله webapp_http باید لیست requests داشته باشه."
    return None


def bot_key(d: dict) -> str:
    return d["bot"].strip().lstrip("@").lower()


def extract_ref(ref: str) -> str:
    ref = ref.strip()
    return ref.split("start=")[-1] if "start=" in ref else ref


async def get_bot(key: str):
    row = await db.pool.fetchrow("SELECT data FROM bot_defs WHERE key=$1", key)
    return json.loads(row["data"]) if row else None


def parse_ref(text: str, bot: str) -> str | None:
    """لینک کامل یا فقط پارامتر start رو می‌گیره؛ نامعتبر = None."""
    text = text.strip()
    if "start=" in text:
        if bot.lstrip("@").lower() not in text.lower():
            return None
        text = text.split("start=")[-1].split("&")[0]
    return text if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", text) else None


def free_sql(daily: bool = False) -> str:
    """اکانت‌های آزاد. حالت daily: هر اکانت هر ۲۴ ساعت دوباره آزاد می‌شه."""
    win = "AND t.created_at > now() - interval '24 hours'" if daily else ""
    return (
        "FROM accounts a WHERE a.status='active' AND NOT EXISTS ("
        "SELECT 1 FROM tasks t WHERE t.account_id=a.id AND t.bot_key=$1 "
        f"AND t.status IN ('done','running') {win})"
    )


async def free_count(key: str) -> int:
    bd = await get_bot(key)
    return await db.pool.fetchval("SELECT count(*) " + free_sql(bool(bd and bd.get("daily"))), key)


# ---------- کلاینت و مرحله‌ها ----------
def parse_proxy(url):
    if not url:
        return None
    u = urlparse(url)
    return (u.scheme, u.hostname, u.port, True, u.username, u.password)


def make_client(session: str, proxy: str | None) -> TelegramClient:
    return TelegramClient(StringSession(session), API_ID, API_HASH, proxy=parse_proxy(proxy))


async def last_msg(client, bot):
    msgs = await client.get_messages(bot, limit=1)
    return msgs[0] if msgs else None


async def join_from_message(client, msg) -> list[str]:
    """جوین کانال‌ها؛ لینک نامعتبر رد می‌شه و توی notes میاد."""
    notes = []
    urls = set()
    for row in msg.buttons or []:
        for b in row:
            if b.url:
                urls.add(b.url)
    for ent, txt in msg.get_entities_text():
        urls.add(getattr(ent, "url", None) or txt)

    for url in urls:
        if "start=" in url:
            continue
        m = LINK.search(url)
        if not m:
            continue
        invite, name = m.group(1), m.group(2)
        if not invite:
            low = name.lower()
            if low in SKIP_NAMES or low.endswith("bot"):
                continue
            if not USERNAME.fullmatch(name):
                notes.append(f"رد شد: {name}")
                continue
        try:
            if invite:
                await client(ImportChatInviteRequest(name))
            else:
                await client(JoinChannelRequest(name))
        except UserAlreadyParticipantError:
            pass
        except FloodWaitError:
            raise
        except Exception as e:
            notes.append(f"{name}: {type(e).__name__}")
        await asyncio.sleep(random.uniform(3, 8))
    return notes


# ---------- مینی‌اپ ----------
WEB_SEM = asyncio.Semaphore(1)  # هر بار فقط یه مرورگر (رم)
MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"
)


async def webview_url(client, bot, step, ref) -> str:
    """از طرف اکانت، لینک مینی‌اپ (با اطلاعات لاگین) رو از تلگرام می‌گیره."""
    from telethon import utils
    from telethon.tl.functions.messages import (
        RequestAppWebViewRequest,
        RequestSimpleWebViewRequest,
        RequestWebViewRequest,
    )
    from telethon.tl.functions.users import GetFullUserRequest
    from telethon.tl.types import InputBotAppShortName

    peer = await client.get_input_entity(bot)
    user = utils.get_input_user(peer)
    param = step.get("start_param", "{ref}").format(ref=ref)

    if step.get("app"):  # لینک مستقیم t.me/bot/app?startapp=...
        res = await client(RequestAppWebViewRequest(
            peer=peer, app=InputBotAppShortName(bot_id=user, short_name=step["app"]),
            platform="android", write_allowed=True, start_param=param,
        ))
    elif step.get("button"):  # دکمه‌ی وب‌اپ توی آخرین پیام بات
        msg = await last_msg(client, bot)
        btn = None
        for row in (msg.buttons if msg else None) or []:
            for b in row:
                if step["button"] in b.text and getattr(b.button, "url", None):
                    btn = b.button
        if not btn:
            raise RuntimeError(f"دکمه‌ی وب‌اپ پیدا نشد: {step['button']}")
        if type(btn).__name__ == "KeyboardButtonSimpleWebView":
            res = await client(RequestSimpleWebViewRequest(bot=user, platform="android", url=btn.url))
        else:
            res = await client(RequestWebViewRequest(peer=peer, bot=user, platform="android", url=btn.url))
    else:  # دکمه‌ی منوی خود بات
        full = await client(GetFullUserRequest(user))
        mb = getattr(full.full_user.bot_info, "menu_button", None)
        url = getattr(mb, "url", None)
        if not url:
            raise RuntimeError("این بات دکمه‌ی منوی مینی‌اپ نداره")
        res = await client(RequestWebViewRequest(
            peer=peer, bot=user, platform="android", from_bot_menu=True, url=url, start_param=param,
        ))
    return res.url


def pw_proxy(proxy):
    if not proxy:
        return None
    u = urlparse(proxy)
    p = {"server": f"{u.scheme}://{u.hostname}:{u.port}"}
    if u.username:
        p["username"], p["password"] = u.username, u.password
    return p


async def page_text(page) -> str:
    try:
        txt = await page.inner_text("body")
    except Exception:
        return ""
    return " | ".join(l.strip() for l in txt.splitlines() if l.strip())[:700]


async def browse(url: str, proxy, step) -> list[str]:
    """مینی‌اپ رو توی Chromium بدون صفحه باز می‌کنه و کارهای تعریف‌شده رو انجام می‌ده."""
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        raise RuntimeError("Playwright نصب نیست (باید با Dockerfile دیپلوی بشه)")
    notes = []
    async with WEB_SEM:
        async with async_playwright() as p:
            browser = await p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
            try:
                ctx = await browser.new_context(
                    user_agent=MOBILE_UA, viewport={"width": 390, "height": 844},
                    is_mobile=True, has_touch=True, proxy=pw_proxy(proxy),
                )
                page = await ctx.new_page()
                await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                lo, hi = step.get("wait", [8, 15])
                await asyncio.sleep(random.uniform(lo, hi))
                for act in step.get("actions", []):
                    if "click" in act:
                        await page.get_by_text(act["click"]).first.click(timeout=15000)
                    elif "wait" in act:
                        await asyncio.sleep(random.uniform(*act["wait"]))
                    elif act.get("dump"):
                        notes.append("📄 " + await page_text(page))
                    await asyncio.sleep(random.uniform(1, 3))
                if step.get("dump"):
                    notes.append("📄 " + await page_text(page))
            finally:
                await browser.close()
    return notes


def _sub(x, repl: dict):
    """جایگزینی {init_data} و {ref} توی رشته‌ها، دیکشنری‌ها و لیست‌ها."""
    if isinstance(x, str):
        for k, v in repl.items():
            x = x.replace("{" + k + "}", v)
        return x
    if isinstance(x, dict):
        return {k: _sub(v, repl) for k, v in x.items()}
    if isinstance(x, list):
        return [_sub(v, repl) for v in x]
    return x


async def webapp_http(url: str, proxy, step, ref) -> list[str]:
    """بدون مرورگر: initData رو از لینک مینی‌اپ درمیاره و درخواست‌های API رو می‌فرسته."""
    import aiohttp
    from urllib.parse import parse_qs

    init = (parse_qs(urlparse(url).fragment).get("tgWebAppData") or [""])[0]
    if not init:
        raise RuntimeError("initData توی لینک مینی‌اپ پیدا نشد")
    repl = {"init_data": init, "ref": ref}
    notes = []
    px = proxy if proxy and proxy.startswith("http") else None
    if proxy and not px:
        notes.append("پروکسی socks برای HTTP استفاده نشد")
    async with aiohttp.ClientSession(headers={"User-Agent": MOBILE_UA}) as s:
        for r in step["requests"]:
            r = _sub(r, repl)
            method = r.get("method", "GET").upper()
            async with s.request(
                method, r["url"], headers=r.get("headers"), json=r.get("json"),
                params=r.get("params"), proxy=px, timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                path = urlparse(r["url"]).path
                if resp.status >= 400:
                    body = (await resp.text())[:120]
                    raise RuntimeError(f"{method} {path} → {resp.status} {body}")
                notes.append(f"{method} {path} → {resp.status}")
            await asyncio.sleep(random.uniform(1, 3))
    return notes


async def do_step(client, bot, step, ref, proxy=None):
    act = step["do"]
    if act == "start":
        await client.send_message(bot, f"/start {step.get('param', '{ref}').format(ref=ref)}".strip())
    elif act == "send":
        await client.send_message(bot, step["text"].format(ref=ref))
    elif act == "wait":
        lo, hi = step["sec"]
        await asyncio.sleep(random.uniform(lo, hi))
    elif act == "join_channels":
        msg = await last_msg(client, bot)
        if msg:
            return await join_from_message(client, msg)
    elif act == "open_webapp":
        url = await webview_url(client, bot, step, ref)
        return await browse(url, proxy, step)
    elif act == "webapp_http":
        url = await webview_url(client, bot, step, ref)
        return await webapp_http(url, proxy, step, ref)
    elif act == "click_button":
        msg = await last_msg(client, bot)
        want = step["text"]
        for row in (msg.buttons if msg else None) or []:
            for b in row:
                if want in b.text:
                    try:
                        await b.click()
                    except Exception as e:
                        if "Timeout" not in type(e).__name__:
                            raise
                    return
        raise RuntimeError(f"دکمه پیدا نشد: {want}")


STEP_FA = {
    "start": "▶️ استارت", "send": "💬 ارسال پیام", "join_channels": "📢 جوین کانال‌ها",
    "click_button": "🖱 کلیک دکمه", "open_webapp": "🌐 مینی‌اپ", "webapp_http": "🔌 درخواست API",
}


def describe(step) -> str:
    return step.get("label") or STEP_FA.get(step["do"], step["do"])


async def execute(row, bd, ref, progress=None):
    client = make_client(db.dec(row["session"]), row["proxy"])
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise SessionDead()
        notes = []
        for step in bd["steps"]:
            notes += (await do_step(client, bd["bot"], step, ref, row["proxy"])) or []
            if progress and step["do"] != "wait":
                await progress(f"✔️ {describe(step)}")
        return notes
    finally:
        await client.disconnect()


# ---------- اجرای سفارش ----------
async def reserve(key: str, ref: str, count: int, daily: bool = False):
    """اکانت‌های آزاد رو اتمیک رزرو می‌کنه تا سفارش‌های هم‌زمان یه اکانت رو نگیرن."""
    async with db.pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(7001)")
            rows = await conn.fetch("SELECT a.* " + free_sql(daily) + " ORDER BY a.id LIMIT $2", key, count)
            for r in rows:
                await conn.execute(
                    """INSERT INTO tasks(account_id, bot_key, ref, status)
                       VALUES($1,$2,$3,'running')
                       ON CONFLICT (account_id, bot_key, ref)
                       DO UPDATE SET status='running', detail='', created_at=now()""",
                    r["id"], key, ref,
                )
    return rows


async def run_order(key: str, ref: str, count: int, notify):
    """notify(متن_عمومی, متن_ادمین=None)"""
    bd = await get_bot(key)
    if not bd or validate(bd):
        return await notify("😕 این بات گم شده یا رفته مرخصی!")
    rows = await reserve(key, ref, count, bool(bd.get("daily")))
    if not rows:
        return await notify("😅 جا نیست! هیچ اکانت آزادی برای این بات نمونده 🚌")
    total = len(rows)
    if total < count:
        await notify(f"⚡️ فقط {total} تا جا بود، همونا رو می‌فرستیم 🚀")

    sem = asyncio.Semaphore(CONCURRENCY)

    async def job(i, row):
        async with sem:
            if i:
                await asyncio.sleep(random.uniform(MIN_DELAY, MAX_DELAY))
            status, detail = "done", ""
            try:
                prog = None
                if bd.get("notify_steps"):
                    async def prog(t, _p=row["phone"]):
                        await notify(None, f"📞 {_p}\n{t}")
                notes = await execute(row, bd, ref, prog)
                detail = "; ".join(notes)[:1200]
            except SessionDead:
                status, detail = "failed", "سشن مرده"
                await db.pool.execute("UPDATE accounts SET status='dead' WHERE id=$1", row["id"])
            except FloodWaitError as e:
                status, detail = "failed", f"FloodWait {e.seconds}s"
            except Exception as e:
                status, detail = "failed", repr(e)[:300]
            await db.pool.execute(
                "UPDATE tasks SET status=$4, detail=$5, created_at=now() WHERE account_id=$1 AND bot_key=$2 AND ref=$3",
                row["id"], key, ref, status, detail,
            )
            icon = "✅" if status == "done" else "❌"
            await notify(
                f"{icon} اکانت {i + 1} از {total} " + ("گل زد! 🎯⚽️" if status == "done" else "نشد، بیخیال 😅"),
                f"{icon} {row['phone']} {detail}",
            )
            return status == "done"

    results = await asyncio.gather(*(job(i, r) for i, r in enumerate(rows)), return_exceptions=True)
    ok = sum(1 for r in results if r is True)
    await notify(f"🏁 تمام شد! {ok} از {total} تا موفق " + ("🎉🔥 عالی بود!" if ok == total else "💪"))
