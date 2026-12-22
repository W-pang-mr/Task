import asyncio
import base64
import json
import os
import random
import re
from urllib.parse import urljoin, urlparse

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
ALLOWED = {"start", "send", "wait", "join_channels", "click_button", "open_webapp", "webapp_http", "join"}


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
        if s["do"] in ("open_webapp", "webapp_http") and not (s.get("app") or s.get("button") or s.get("menu") or s.get("link")):
            return f"مرحله {s['do']} باید یکی از app یا button یا menu رو داشته باشه."
        if s["do"] == "join" and not (isinstance(s.get("targets"), list) and s["targets"]):
            return "مرحله join باید لیست targets داشته باشه (یوزرنیم یا لینک کانال‌ها)."
        if s["do"] == "webapp_http" and not s.get("discover") and not (isinstance(s.get("requests"), list) and s["requests"]):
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
    """لینک کامل یا فقط پارامتر start/startapp رو می‌گیره؛ نامعتبر = None."""
    text = text.strip()
    m = re.search(r"(?:^|[?&])(?:start|startapp)=([^&#\s]+)", text)
    if m:
        if bot.lstrip("@").lower() not in text.lower():
            return None
        text = m.group(1)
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


def _flat_buttons(msg):
    return [b for row in (msg.buttons or []) for b in row]


async def last_msg(client, bot, timeout: int = 16):
    """آخرین پیامی که خود بات فرستاده (پیام‌های خودمون حساب نمی‌شن)."""
    end = asyncio.get_event_loop().time() + timeout
    while True:
        for m in await client.get_messages(bot, limit=5):
            if not m.out:
                return m
        if asyncio.get_event_loop().time() >= end:
            return None
        await asyncio.sleep(2)


async def find_button(client, bot, want: str, timeout: int = 20):
    """دکمه‌ای که متنش want رو داره بین پیام‌های اخیر بات پیدا می‌کنه.
    موفق: (پیام, دکمه) | ناموفق: (None, لیست متن دکمه‌هایی که دیده)"""
    end = asyncio.get_event_loop().time() + timeout
    while True:
        seen = []
        for m in await client.get_messages(bot, limit=8):
            if m.out:
                continue
            for b in _flat_buttons(m):
                seen.append(b.text)
                if want in b.text:
                    return m, b
        if asyncio.get_event_loop().time() >= end:
            return None, seen
        await asyncio.sleep(2)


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


def parse_app_link(url: str):
    """دکمه‌های لینکی که در اصل مینی‌اپ باز می‌کنن."""
    m = re.match(r"(?:https?://)?(?:t|telegram)\.me/([A-Za-z0-9_]+)(?:/([A-Za-z0-9_]+))?/?(?:\?(.*))?$", url or "")
    if not m:
        return None
    name, app, query = m.groups()
    q = dict(p.split("=", 1) for p in (query or "").split("&") if "=" in p)
    has_startapp = "startapp" in (query or "")
    if app and not app.isdigit() and (name.lower().endswith("bot") or has_startapp):
        return {"bot": name, "app": app, "param": q.get("startapp", "")}
    if not app and has_startapp:
        return {"bot": name, "app": None, "param": q.get("startapp", "")}
    return None


async def direct_app_url(client, link: dict, param: str) -> str:
    from telethon import utils
    from telethon.tl.functions.messages import RequestAppWebViewRequest, RequestMainWebViewRequest
    from telethon.tl.types import InputBotAppShortName

    peer = await client.get_input_entity(link["bot"])
    user = utils.get_input_user(peer)
    if link["app"]:
        res = await client(RequestAppWebViewRequest(
            peer=peer, app=InputBotAppShortName(bot_id=user, short_name=link["app"]),
            platform="android", write_allowed=True, start_param=param or None,
        ))
    else:
        res = await client(RequestMainWebViewRequest(peer=peer, bot=user, platform="android", start_param=param or None))
    return res.url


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
            platform="android", write_allowed=True, start_param=param or None,
        ))
        return res.url

    if step.get("link"):
        link = parse_app_link(step["link"])
        if not link:
            raise RuntimeError(f"لینک مینی‌اپ نامعتبره: {step['link']}")
        return await direct_app_url(client, link, param if "start_param" in step else link["param"])

    seen = []
    if step.get("button"):  # دکمه‌ی وب‌اپ توی پیام‌های بات
        msg, btn = await find_button(client, bot, step["button"])
        if msg and getattr(btn.button, "url", None):
            raw = btn.button
            link = parse_app_link(raw.url)
            if link:
                return await direct_app_url(client, link, param if "start_param" in step else link["param"])
            if type(raw).__name__ == "KeyboardButtonSimpleWebView":
                res = await client(RequestSimpleWebViewRequest(bot=user, platform="android", url=raw.url))
            else:
                extra = {"start_param": param} if "start_param" in step and param else {}
                res = await client(RequestWebViewRequest(
                    peer=peer, bot=user, platform="android", url=raw.url, **extra,
                ))
            return res.url
        seen = btn if not msg else []
        # پیدا نشد: دکمه‌ی منوی خود بات رو امتحان می‌کنیم

    full = await client(GetFullUserRequest(user))
    mb = getattr(full.full_user.bot_info, "menu_button", None)
    url = getattr(mb, "url", None)
    if not url:
        raise RuntimeError(f"دکمه‌ی وب‌اپ و منوی بات پیدا نشد. دکمه‌های دیده‌شده: {seen}")
    res = await client(RequestWebViewRequest(
        peer=peer, bot=user, platform="android", from_bot_menu=True, url=url, start_param=param or None,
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


DIRS = {"up": (0, -1), "down": (0, 1), "left": (-1, 0), "right": (1, 0)}


async def body_text(page) -> str:
    try:
        return await page.inner_text("body")
    except Exception:
        return ""


async def touch_swipe(cdp, x, y, dx, dy, steps=6):
    """کشیدن انگشت روی صفحه (برای بازی‌هایی که با سوایپ کنترل می‌شن)."""
    send = lambda t, pts: cdp.send("Input.dispatchTouchEvent", {"type": t, "touchPoints": pts})
    await send("touchStart", [{"x": x, "y": y}])
    for i in range(1, steps + 1):
        await send("touchMove", [{"x": x + dx * i / steps, "y": y + dy * i / steps}])
        await asyncio.sleep(0.01)
    await send("touchEnd", [])


def _rng(v, default):
    if v is None:
        return default
    return (v, v) if isinstance(v, (int, float)) else tuple(v)


SCROLL_JS = """(dy) => {
  const main = document.scrollingElement;
  const els = [...document.querySelectorAll('*')].filter(e => e.scrollHeight > e.clientHeight + 40
    && /(auto|scroll)/.test(getComputedStyle(e).overflowY));
  els.sort((a, b) => b.clientHeight * b.clientWidth - a.clientHeight * a.clientWidth);
  for (const e of [...els, main]) { const y = e.scrollTop; e.scrollBy(0, dy); if (e.scrollTop !== y) return; }
}"""


async def settle(page):
    try:
        await page.wait_for_load_state("networkidle", timeout=4000)
    except Exception:
        pass


async def smart_click(page, text, xy=None):
    """اول با متن (توی همه‌ی فریم‌ها)، اگه نشد با مختصات."""
    try:
        await page.get_by_text(text).first.wait_for(timeout=7000)
    except Exception:
        pass
    for exact in (True, False):
        for frame in page.frames:
            try:
                loc = frame.get_by_text(text, exact=exact)
                for i in range(min(await loc.count(), 8)):
                    if await loc.nth(i).is_visible():
                        await loc.nth(i).click(timeout=4000)
                        return
            except Exception:
                pass
    if xy:
        await page.touchscreen.tap(*xy)
        return
    raise RuntimeError(f"توی مینی‌اپ پیدا نشد: {text}")


async def run_actions(page, cdp, actions, notes):
    for act in actions:
        pause = (1, 3)
        try:
            if "click" in act:
                await smart_click(page, act["click"], act.get("xy"))
                await settle(page)
            elif "tap" in act:
                await page.touchscreen.tap(*act["tap"])
                pause = (0.2, 0.4)
            elif "key" in act:
                await page.keyboard.press(act["key"])
                pause = (0.05, 0.15)
            elif "type" in act:
                await page.keyboard.type(act["type"], delay=80)
            elif "swipe" in act:
                dx, dy = DIRS[act["swipe"]]
                d = act.get("dist", 150)
                await touch_swipe(cdp, 195, 420, dx * d, dy * d)
                pause = (0.05, 0.15)
            elif "scroll" in act:
                await page.evaluate(SCROLL_JS, act["scroll"])
                pause = (0.5, 1)
            elif "back" in act or "main_button" in act:  # دکمه‌های خود تلگرام
                ev = "back_button_pressed" if "back" in act else "main_button_pressed"
                await page.evaluate("e => window.Telegram?.WebView?.receiveEvent(e)", ev)
                await settle(page)
            elif "wait" in act:
                await asyncio.sleep(random.uniform(*_rng(act["wait"], (1, 1))))
                continue
            elif "repeat" in act:
                for _ in range(int(act["repeat"])):
                    await run_actions(page, cdp, act["actions"], notes)
                pause = (0.05, 0.15)
            elif "repeat_until" in act:
                for _ in range(int(act.get("max", 30))):
                    if act["repeat_until"] in await body_text(page):
                        break
                    await run_actions(page, cdp, act["actions"], notes)
            elif act.get("dump"):
                notes.append("📄 " + await page_text(page))
        except Exception:
            if not act.get("optional"):
                raise
        await asyncio.sleep(random.uniform(*_rng(act.get("pause"), pause)))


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
                    is_mobile=True, has_touch=True, proxy=pw_proxy(proxy), reduced_motion="reduce",
                )
                page = await ctx.new_page()
                cdp = await ctx.new_cdp_session(page)
                await page.goto(url, wait_until="commit", timeout=90000)
                try:
                    await page.wait_for_load_state("domcontentloaded", timeout=60000)
                except Exception:
                    pass  # کند بودن لود نباید کل کار رو خراب کنه
                lo, hi = step.get("wait", [8, 15])
                await asyncio.sleep(random.uniform(lo, hi))
                await run_actions(page, cdp, step.get("actions", []), notes)
                if step.get("dump"):
                    notes.append("📄 " + await page_text(page))
            finally:
                await browser.close()
    return notes


def _sub(x, repl: dict):
    """جایگزینی {init_data}، {init_data_b64} و {ref} توی رشته‌ها، دیکشنری‌ها و لیست‌ها."""
    if isinstance(x, str):
        for k, v in repl.items():
            x = x.replace("{" + k + "}", v)
        return x
    if isinstance(x, dict):
        return {k: _sub(v, repl) for k, v in x.items()}
    if isinstance(x, list):
        return [_sub(v, repl) for v in x]
    return x


JUNK = ("w3.org", "reactjs.org", "github.com", "telegram.org", "google", "gstatic", "mozilla", "npmjs",
        "facebook.com", "twitter.com", "youtube.com", "schema.org", "apple.com", "microsoft.com",
        "creativecommons", "sentry", "cloudflare", "fb.me")
KEYS = ("api", "case", "open", "free", "auth", "login", "user", "spin", "bonus", "daily", "claim",
        "gift", "init", "session", "token")


MEDIA = re.compile(r"\.(webp|png|jpe?g|gif|svg|tgs|woff2?|ttf|mp4|webm|css|ico|lottie)(\?|$)", re.I)


async def discover_api(url: str, px, find=None, quiet: bool = False) -> list[str]:
    """صفحه و فایل‌های JS مینی‌اپ رو می‌خونه؛ آدرس‌های API و (با find) تکه‌کدهای اطراف کلمه‌ها رو برمی‌گردونه."""
    import aiohttp

    base = url.split("#")[0]
    found: dict[str, None] = {}
    bundles: dict[str, str] = {}
    async with aiohttp.ClientSession(headers={"User-Agent": MOBILE_UA}) as s:
        async def get(u):
            async with s.get(u, proxy=px, timeout=aiohttp.ClientTimeout(total=30)) as r:
                return r.status, await r.text(errors="ignore")

        st, html = await get(base)
        notes = [f"بررسی صفحه {urlparse(base).netloc} (کد {st})"]
        queue = list(dict.fromkeys(re.findall(r'(?:src|href)=["\']([^"\']+\.js[^"\']*)["\']', html)))
        done = set()
        while queue and len(done) < 40:
            u = urljoin(base, queue.pop(0))
            if u in done:
                continue
            done.add(u)
            try:
                _, js = await get(u)
            except Exception:
                continue
            bundles[u.rsplit("/", 1)[-1][:28]] = js
            for m in re.findall(r'https?://[\w.\-]+(?::\d+)?(?:/[\w\-./{}$%]*)?', js):
                if not MEDIA.search(m) and not any(j in m for j in JUNK):
                    found[m] = None
            for m in re.findall(r'["\'`](/[A-Za-z0-9_\-]+(?:/[A-Za-z0-9_\-{}$.]+){0,5})["\'`]', js):
                if not MEDIA.search(m) and len(m) > 4:
                    found[m] = None
            for ref in re.findall(r'static/chunks/[\w\-./%]+\.js', js):
                queue.append("/_next/" + ref)
    if not quiet:
        notes.append(f"{len(bundles)} فایل JS بررسی شد")
        hits = [i for i in found if any(k in i.lower() for k in KEYS)]
        notes.append("مسیرها: " + " | ".join(hits)[:2200])
    for kw in find or []:
        n = 0
        for js in bundles.values():
            i = js.find(kw)
            while i != -1 and n < 4:
                notes.append(f"کلمه {kw}: " + " ".join(js[max(0, i - 90): i + 150].split()))
                n += 1
                i = js.find(kw, i + 250)
            if n >= 4:
                break
        if n == 0:
            notes.append(f"کلمه {kw}: پیدا نشد")
    return notes


def _extract_balance_fa(data: dict) -> str | None:
    """تلاش برای پیدا کردن موجودی از جواب JSON به زبان ساده."""
    if not isinstance(data, dict):
        return None
    for src in (data, data.get("user"), data.get("state"), data.get("profile")):
        if not isinstance(src, dict):
            continue
        for key in ("balance", "gram", "grams", "coins", "amount", "total"):
            if key in src and src[key] is not None:
                return f"{src[key]}"
    return None


def _format_http_fa(method: str, path: str, status: int, text: str, limit: int) -> str:
    action_fa = "کلایم" if ("collect" in path or "claim" in path) else "بررسی وضعیت/موجودی"
    parsed = None
    try:
        parsed = json.loads(text)
    except Exception:
        parsed = None

    if status == 404:
        return f"آدرس {action_fa} پیدا نشد (404)"
    if status in (401, 403):
        return f"احراز هویت {action_fa} رد شد ({status})"
    if status >= 500:
        return f"سرور {action_fa} خطا داد ({status})"

    if isinstance(parsed, dict):
        if parsed.get("ok") is False:
            err = parsed.get("error") or parsed.get("message") or "ناموفق"
            return f"{action_fa} انجام نشد: {err}"
        got = parsed.get("got")
        bal = _extract_balance_fa(parsed)
        parts = []
        if isinstance(got, dict) and "amount" in got:
            parts.append(f"برداشت: {got['amount']}")
        elif parsed.get("ok") is True:
            parts.append(f"{action_fa} موفق")
        if bal is not None:
            parts.append(f"موجودی: {bal}")
        if parts:
            return " | ".join(parts)

    line = f"{action_fa} ({status})"
    if limit and text:
        clean = " ".join(text[:limit].split())
        if "<html" not in clean.lower():
            line += f": {clean}"
    return line


async def webapp_http(url: str, proxy, step, ref) -> list[str]:
    """بدون مرورگر: initData رو از لینک مینی‌اپ درمیاره و درخواست‌های API رو می‌فرسته."""
    import aiohttp
    from urllib.parse import parse_qs

    px = proxy if proxy and proxy.startswith("http") else None
    notes = []
    if proxy and not px:
        notes.append("پروکسی socks برای HTTP استفاده نشد")
    if step.get("discover"):
        notes += await discover_api(url, px, step.get("find"), bool(step.get("quiet")))
    if not step.get("requests"):
        return notes

    init = (parse_qs(urlparse(url).fragment).get("tgWebAppData") or [""])[0]
    if not init:
        raise RuntimeError("اطلاعات ورود مینی‌اپ پیدا نشد")
    init_b64 = base64.b64encode(init.encode("utf-8")).decode("ascii")
    repl = {"init_data": init, "init_data_b64": init_b64, "ref": ref}

    async with aiohttp.ClientSession(headers={"User-Agent": MOBILE_UA}) as s:
        for r in step["requests"]:
            r = _sub(r, repl)
            method = r.get("method", "GET").upper()
            headers = {**_sub(step.get("headers") or {}, repl), **(r.get("headers") or {})}
            async with s.request(
                method, r["url"], headers=headers, json=r.get("json"),
                params=r.get("params"), proxy=px, timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                path = urlparse(r["url"]).path
                text = await resp.text()
                show = r.get("show")
                limit = 300 if show is True else int(show or 0)
                line = _format_http_fa(method, path, resp.status, text, limit)
                if resp.status >= 400 and not r.get("allow_error"):
                    raise RuntimeError(line)
                notes.append(line)
                if resp.status < 400:
                    for name, dotted in (r.get("save") or {}).items():
                        try:
                            v = json.loads(text)
                            for part in dotted.split("."):
                                v = v[int(part)] if isinstance(v, list) else v[part]
                            repl[name] = str(v)
                        except Exception:
                            pass
            await asyncio.sleep(random.uniform(1, 3))
    return notes


async def join_targets(client, targets) -> list[str]:
    """جوین کانال/گروه‌هایی که اسمشون رو خودمون می‌دیم (@name یا لینک t.me)."""
    notes = []
    for t in targets:
        t = str(t).strip()
        m = LINK.search(t)
        invite, name = (m.group(1), m.group(2)) if m else (None, t.lstrip("@"))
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


async def do_step(client, bot, step, ref, proxy=None):
    act = step["do"]
    if act == "start":
        await client.send_message(bot, f"/start {step.get('param', '{ref}').format(ref=ref)}".strip())
    elif act == "send":
        await client.send_message(bot, step["text"].format(ref=ref))
    elif act == "wait":
        lo, hi = step["sec"]
        await asyncio.sleep(random.uniform(lo, hi))
    elif act == "join":
        return await join_targets(client, step["targets"])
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
        msg, btn = await find_button(client, bot, step["text"], timeout=12)
        if msg:
            try:
                await btn.click()
            except Exception as e:
                if "Timeout" not in type(e).__name__:
                    raise
            return []
        seen = ", ".join(list(dict.fromkeys(btn))[:10])
        try:
            return await click_in_app(client, bot, step["text"], ref, proxy)
        except Exception as e:
            if step.get("optional"):
                return [f"دکمه «{step['text']}» نبود، رد شد"]
            raise RuntimeError(f"دکمه «{step['text']}» نه توی چت بود نه توی مینی‌اپ ({str(e)[:100]}). دکمه‌های چت: {seen}")


async def click_in_app(client, bot, text, ref, proxy) -> list[str]:
    opener = {"menu": True}
    for m in await client.get_messages(bot, limit=8):
        for b in ([] if m.out else _flat_buttons(m)):
            if type(b.button).__name__ in ("KeyboardButtonWebView", "KeyboardButtonSimpleWebView"):
                opener = {"button": b.text}
                break
        if "button" in opener:
            break
    url = await webview_url(client, bot, opener, ref)
    notes = await browse(url, proxy, {"actions": [{"click": text}, {"wait": 3}]})
    return [f"«{text}» داخل مینی‌اپ زده شد"] + notes


STEP_FA = {
    "start": "▶️ استارت", "send": "💬 ارسال پیام", "join_channels": "📢 جوین کانال‌ها",
    "click_button": "🖱 کلیک دکمه", "join": "📢 جوین کانال/چت", "open_webapp": "🌐 مینی‌اپ", "webapp_http": "🔌 درخواست API",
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
                detail = "; ".join(notes)[:3000]
            except SessionDead:
                status, detail = "failed", "سشن مرده"
                await db.pool.execute("UPDATE accounts SET status='dead' WHERE id=$1", row["id"])
            except FloodWaitError as e:
                status, detail = "failed", f"FloodWait {e.seconds}s"
            except Exception as e:
                status, detail = "failed", (str(e) if isinstance(e, RuntimeError) else f"{type(e).__name__}: {e}")[:600]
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
