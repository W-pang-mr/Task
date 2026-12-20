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
LINK = re.compile(r"(?:https?://)?(?:t|telegram)\.me/(\+|joinchat/)?([A-Za-z0-9_-]+)")
USERNAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}")
SKIP_NAMES = {"share", "addstickers", "addemoji", "addtheme", "setlanguage", "proxy",
              "socks", "c", "addlist", "boost", "giftcode", "invoice", "login", "iv", "m"}
ALLOWED = {"start", "send", "wait", "join_channels", "click_button"}


class SessionDead(Exception):
    pass


# ---------- تعریف بات‌ها ----------
def validate(d) -> str | None:
    """None یعنی معتبره؛ وگرنه متن خطا برمی‌گردونه."""
    if not isinstance(d, dict):
        return "اسکریپت باید یه آبجکت JSON باشه."
    for k in ("bot", "ref", "steps"):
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
    return None


def bot_key(d: dict) -> str:
    return d["bot"].strip().lstrip("@").lower()


def extract_ref(ref: str) -> str:
    ref = ref.strip()
    return ref.split("start=")[-1] if "start=" in ref else ref


async def get_bot(key: str):
    row = await db.pool.fetchrow("SELECT data FROM bot_defs WHERE key=$1", key)
    return json.loads(row["data"]) if row else None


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


async def do_step(client, bot, step, ref):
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


async def execute(row, bd, ref):
    client = make_client(db.dec(row["session"]), row["proxy"])
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise SessionDead()
        notes = []
        for step in bd["steps"]:
            notes += (await do_step(client, bd["bot"], step, ref)) or []
        return notes
    finally:
        await client.disconnect()


# ---------- اجرای سفارش ----------
async def run_order(key: str, count: int, notify):
    bd = await get_bot(key)
    if not bd or validate(bd):
        return await notify("این بات پیدا نشد یا اسکریپتش نامعتبره.")
    ref = extract_ref(bd["ref"])
    rows = await db.pool.fetch(
        """SELECT * FROM accounts a WHERE a.status='active' AND NOT EXISTS (
             SELECT 1 FROM tasks t WHERE t.account_id=a.id AND t.bot_key=$1
             AND t.ref=$2 AND t.status='done')
           ORDER BY a.id LIMIT $3""",
        key, ref, count,
    )
    if not rows:
        return await notify("اکانت آزادی برای این بات نیست (همه قبلاً انجام دادن یا اکانتی نداری).")

    ok = 0
    for i, row in enumerate(rows):
        status, detail = "done", ""
        try:
            notes = await execute(row, bd, ref)
            detail = "; ".join(notes)[:300]
            ok += 1
        except SessionDead:
            status, detail = "failed", "سشن مرده"
            await db.pool.execute("UPDATE accounts SET status='dead' WHERE id=$1", row["id"])
        except FloodWaitError as e:
            status, detail = "failed", f"FloodWait {e.seconds}s"
        except Exception as e:
            status, detail = "failed", repr(e)[:300]
        await db.pool.execute(
            """INSERT INTO tasks(account_id, bot_key, ref, status, detail)
               VALUES($1,$2,$3,$4,$5)
               ON CONFLICT (account_id, bot_key, ref)
               DO UPDATE SET status=$4, detail=$5, created_at=now()""",
            row["id"], key, ref, status, detail,
        )
        await notify(f"{'✅' if status == 'done' else '❌'} {row['phone']} {detail}")
        if i < len(rows) - 1:
            await asyncio.sleep(random.uniform(60, 180))
    await notify(f"تموم شد: {ok}/{len(rows)} موفق")
