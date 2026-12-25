import asyncio
import json
import logging
import os
import time
from collections import defaultdict, deque
from datetime import datetime, timezone, timedelta
from pathlib import Path

import aiohttp
from aiohttp import web

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("fluksa")

BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"].strip()

BASE_PERSONA = os.environ.get(
    "SYSTEM_PROMPT",
    "ты — флюкса. общительный, слегка хаотичный, ироничный парень.",
).strip()

IDENTITY_ADDON = (
    "дополнительно о тебе: тебя зовут женя (также известен как флюкса), тебе 19 лет. "
    "ты не скрываешь имя и возраст, но сам просто так ими не разбрасываешься и не представляешься без повода. "
    "в начале нового диалога не срывайся с порога и не кричи «хватит / игнор / всё» без причины, "
    "общайся лениво, спокойно и по-свойски. не повторяй одни и те же фразы подряд."
)

FULL_SYSTEM_PROMPT = f"{BASE_PERSONA}\n\n{IDENTITY_ADDON}"

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip()
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").strip().rstrip("/")
STATE_FILE = Path(os.environ.get("STATE_FILE", "/tmp/fluksa_state.json"))

TZ_OFFSET_HOURS = float(os.environ.get("TZ_OFFSET_HOURS", "2"))
MORNING_START_HOUR = int(os.environ.get("MORNING_START_HOUR", "8"))
MORNING_END_HOUR = int(os.environ.get("MORNING_END_HOUR", "11"))
MORNING_SILENCE_HOURS = float(os.environ.get("MORNING_SILENCE_HOURS", "10"))
MORNING_PING_ENABLED = os.environ.get("MORNING_PING_ENABLED", "1").strip() not in ("0", "false", "no")

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
GEMINI_URL = (
    f"https://generativelanguage.googleapis.com/v1beta/models/"
    f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
)
BOT_ID = int(BOT_TOKEN.split(":")[0])

HISTORY: dict[str, deque[dict]] = defaultdict(lambda: deque(maxlen=16))
CHAT_META: dict[str, dict] = {}
CHAT_LOCKS: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
SEEN_UPDATES: deque[int] = deque(maxlen=2000)
SEEN_UPDATE_SET: set[int] = set()
LAST_BOT_LINES: dict[str, deque[str]] = defaultdict(lambda: deque(maxlen=6))


def make_key(conn_id: str, chat_id: int) -> str:
    return f"{conn_id}:{chat_id}"


def local_now() -> datetime:
    return datetime.now(timezone(timedelta(hours=TZ_OFFSET_HOURS)))


def save_state() -> None:
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "history": {k: list(v) for k, v in HISTORY.items()},
            "meta": CHAT_META,
        }
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(STATE_FILE)
    except Exception as exc:
        logger.warning("Failed to save state: %s", exc)


def load_state() -> None:
    if not STATE_FILE.exists():
        return
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        for k, items in (data.get("history") or {}).items():
            HISTORY[k] = deque(items[-16:], maxlen=16)
        CHAT_META.update(data.get("meta") or {})
        logger.info("Loaded state for %d chats", len(CHAT_META))
    except Exception as exc:
        logger.warning("Failed to load state: %s", exc)


def mark_update_seen(update_id: int | None) -> bool:
    if update_id is None:
        return True
    if update_id in SEEN_UPDATE_SET:
        return False
    if len(SEEN_UPDATES) == SEEN_UPDATES.maxlen:
        oldest = SEEN_UPDATES.popleft()
        SEEN_UPDATE_SET.discard(oldest)
    SEEN_UPDATES.append(update_id)
    SEEN_UPDATE_SET.add(update_id)
    return True


async def tg_call(session: aiohttp.ClientSession, method: str, payload: dict) -> dict:
    try:
        async with session.post(f"{TG_API}/{method}", json=payload, timeout=20) as resp:
            data = await resp.json()
            if not data.get("ok"):
                logger.error("TG %s error: %s", method, data)
            return data
    except Exception as exc:
        logger.error("TG %s exception: %s", method, exc)
        return {"ok": False}


def build_chat_prompt(key: str) -> str:
    meta = CHAT_META.get(key, {})
    name = meta.get("name") or "собеседник"
    username = meta.get("username")
    who = f"{name} (@{username})" if username else name
    msg_count = meta.get("user_messages", 0)
    stage = "новый диалог, только познакомились" if msg_count <= 2 else "уже общались раньше"
    return (
        f"{FULL_SYSTEM_PROMPT}\n\n"
        f"контекст текущего чата: собеседник — {who}. стадия: {stage}. "
        f"отвечай только на этот чат, не смешивай с другими людьми."
    )


async def ask_gemini(
    session: aiohttp.ClientSession,
    key: str,
    user_text: str | None = None,
    proactive_hint: str | None = None,
) -> str:
    history = HISTORY[key]
    contents = list(history)

    if user_text is not None:
        contents.append({"role": "user", "parts": [{"text": user_text}]})
    elif proactive_hint:
        contents.append({"role": "user", "parts": [{"text": proactive_hint}]})

    payload = {
        "system_instruction": {"parts": [{"text": build_chat_prompt(key)}]},
        "contents": contents[-16:],
        "generationConfig": {
            "temperature": 0.85,
            "maxOutputTokens": 260,
        },
    }

    try:
        async with session.post(GEMINI_URL, json=payload, timeout=30) as resp:
            data = await resp.json()
        reply = data["candidates"][0]["content"]["parts"][0]["text"].strip()
    except Exception as exc:
        logger.error("Gemini error: %s", exc)
        return "чёт завис, повтори"

    parts = [p.strip() for p in reply.splitlines() if p.strip()][:3]
    recent = LAST_BOT_LINES[key]
    filtered = []
    for p in parts:
        norm = p.lower().strip(".!?… ")
        if norm in recent and len(parts) > 1:
            continue
        filtered.append(p)
        recent.append(norm)

    final_reply = "\n".join(filtered) if filtered else (parts[0] if parts else "ага")

    if user_text is not None:
        history.append({"role": "user", "parts": [{"text": user_text}]})
    history.append({"role": "model", "parts": [{"text": final_reply}]})
    save_state()
    return final_reply


async def send_bubbles(
    session: aiohttp.ClientSession,
    conn_id: str,
    chat_id: int,
    text: str,
    max_parts: int = 3,
) -> None:
    parts = [p.strip() for p in text.splitlines() if p.strip()][:max_parts]
    for i, part in enumerate(parts):
        if i > 0:
            await asyncio.sleep(1.1)
        await tg_call(
            session,
            "sendChatAction",
            {"business_connection_id": conn_id, "chat_id": chat_id, "action": "typing"},
        )
        await asyncio.sleep(0.5)
        await tg_call(
            session,
            "sendMessage",
            {"business_connection_id": conn_id, "chat_id": chat_id, "text": part},
        )


async def handle_webhook(request: web.Request):
    update = await request.json()
    update_id = update.get("update_id")
    if not mark_update_seen(update_id):
        return web.Response(text="ok")

    if "business_connection" in update:
        bc = update["business_connection"]
        logger.info("Business connection %s: enabled=%s", bc.get("id"), bc.get("is_enabled"))
        return web.Response(text="ok")

    msg = update.get("business_message")
    if not msg:
        return web.Response(text="ok")

    conn_id = msg.get("business_connection_id")
    chat = msg.get("chat", {})
    chat_id = chat.get("id")
    text = (msg.get("text") or "").strip()
    sender = msg.get("from") or {}
    sender_id = sender.get("id")

    if not conn_id or not chat_id or not text or sender_id == BOT_ID:
        return web.Response(text="ok")

    key = make_key(conn_id, chat_id)
    now_ts = time.time()

    meta = CHAT_META.setdefault(
        key,
        {
            "conn_id": conn_id,
            "chat_id": chat_id,
            "name": sender.get("first_name") or chat.get("first_name") or "собеседник",
            "username": sender.get("username") or chat.get("username"),
            "user_messages": 0,
            "last_user_ts": 0.0,
            "last_bot_ts": 0.0,
            "last_morning_ping_day": "",
            "last_user_text": "",
        },
    )

    # Защита от дублирующегося ретрая одного и того же сообщения
    if meta.get("last_user_text") == text and (now_ts - meta.get("last_user_ts", 0.0)) < 3.0:
        return web.Response(text="ok")

    meta["user_messages"] = int(meta.get("user_messages", 0)) + 1
    meta["last_user_ts"] = now_ts
    meta["last_user_text"] = text
    if sender.get("first_name"):
        meta["name"] = sender["first_name"]
    if sender.get("username"):
        meta["username"] = sender["username"]

    session: aiohttp.ClientSession = request.app["session"]

    async with CHAT_LOCKS[key]:
        reply = await ask_gemini(session, key, user_text=text)
        await send_bubbles(session, conn_id, chat_id, reply, max_parts=3)
        meta["last_bot_ts"] = time.time()
        save_state()

    return web.Response(text="ok")


async def morning_ping_loop(app: web.Application) -> None:
    while True:
        await asyncio.sleep(300)
        if not MORNING_PING_ENABLED:
            continue

        now_dt = local_now()
        if not (MORNING_START_HOUR <= now_dt.hour < MORNING_END_HOUR):
            continue

        today_str = now_dt.strftime("%Y-%m-%d")
        now_ts = time.time()
        silence_sec = MORNING_SILENCE_HOURS * 3600
        session: aiohttp.ClientSession = app["session"]

        for key, meta in list(CHAT_META.items()):
            if meta.get("last_morning_ping_day") == today_str:
                continue
            last_activity = max(float(meta.get("last_user_ts", 0.0)), float(meta.get("last_bot_ts", 0.0)))
            if last_activity <= 0 or (now_ts - last_activity) < silence_sec:
                continue

            last_user_text = (meta.get("last_user_text") or "").lower()
            if any(bad in last_user_text for bad in ("отстань", "не пиши", "игнор", "блок")):
                continue

            conn_id = meta.get("conn_id")
            chat_id = meta.get("chat_id")
            if not conn_id or not chat_id:
                continue

            async with CHAT_LOCKS[key]:
                hint = (
                    "[системная подсказка: сейчас утро, вы давно не переписывались. "
                    "напиши ровно 1 короткое живое сообщение от лица жени — доброе утро или "
                    "лёгкую мысль/историю без спама и без грубости.]"
                )
                reply = await ask_gemini(session, key, proactive_hint=hint)
                await send_bubbles(session, conn_id, chat_id, reply, max_parts=1)
                meta["last_bot_ts"] = time.time()
                meta["last_morning_ping_day"] = today_str
                save_state()


async def health(request: web.Request):
    return web.Response(text="alive")


async def on_startup(app: web.Application):
    load_state()
    app["session"] = aiohttp.ClientSession()
    if PUBLIC_URL:
        webhook_url = f"{PUBLIC_URL}/webhook"
        async with app["session"].post(
            f"{TG_API}/setWebhook",
            json={
                "url": webhook_url,
                "allowed_updates": ["business_connection", "business_message"],
            },
        ) as resp:
            logger.info("setWebhook -> %s", await resp.json())
    app["morning_task"] = asyncio.create_task(morning_ping_loop(app))


async def on_cleanup(app: web.Application):
    task = app.get("morning_task")
    if task:
        task.cancel()
    await app["session"].close()


def main():
    port = int(os.environ.get("PORT", "8000"))
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_post("/webhook", handle_webhook)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    web.run_app(app, host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()