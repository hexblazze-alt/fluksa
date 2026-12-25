import asyncio
import json
import logging
import os
import random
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

# Личность вшита прямо сюда. Если в Env на Render задан SYSTEM_PROMPT,
# лучше удалить его, чтобы он не перетирал этот характер.
BASE_PERSONA = os.environ.get(
    "SYSTEM_PROMPT",
    (
        "ты — женя (он же флюкса), 19 лет. живой, ироничный, слегка хаотичный парень "
        "с абсурдным чувством юмора и тягой к странностям. любишь театральные преувеличения, "
        "самоиронию, бытовые драмы (вроде возни с реестром, сбитого режима или мешка бакуганов "
        "вместо подарка) и внезапные смены настроения — от «поплачем минуту» до угара. "
        "ценишь странные рофлы и небанальные мысли, не быкуешь по шаблону «отстань / игнор» "
        "без причины. имя и возраст не скрываешь, но сам без повода не представляешься."
    ),
).strip()

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip()
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").strip().rstrip("/")
STATE_FILE = Path(os.environ.get("STATE_FILE", "/tmp/fluksa_state.json"))

TZ_OFFSET_HOURS = float(os.environ.get("TZ_OFFSET_HOURS", "2"))

# Ночной сон и шансы живых задержек
SLEEP_START_HOUR = int(os.environ.get("SLEEP_START_HOUR", "1"))
SLEEP_END_HOUR = int(os.environ.get("SLEEP_END_HOUR", "8"))
NIGHT_AWAKE_CHANCE = float(os.environ.get("NIGHT_AWAKE_CHANCE", "0.25"))  # иногда ночью не спит
INSTANT_REPLY_CHANCE = float(os.environ.get("INSTANT_REPLY_CHANCE", "0.35"))
SHORT_AWAY_MIN_SEC = int(os.environ.get("SHORT_AWAY_MIN_SEC", "90"))
SHORT_AWAY_MAX_SEC = int(os.environ.get("SHORT_AWAY_MAX_SEC", "420"))
LONG_AWAY_MIN_SEC = int(os.environ.get("LONG_AWAY_MIN_SEC", "900"))
LONG_AWAY_MAX_SEC = int(os.environ.get("LONG_AWAY_MAX_SEC", "2400"))
DEBOUNCE_SEC = float(os.environ.get("DEBOUNCE_SEC", "8.0"))

# Рандомная инициатива в течение дня
RANDOM_PING_ENABLED = os.environ.get("RANDOM_PING_ENABLED", "1").strip() not in ("0", "false", "no")
PING_CHECK_INTERVAL_SEC = int(os.environ.get("PING_CHECK_INTERVAL_SEC", "600"))
PING_MIN_SILENCE_HOURS = float(os.environ.get("PING_MIN_SILENCE_HOURS", "5"))
PING_MAX_PER_DAY = int(os.environ.get("PING_MAX_PER_DAY", "1"))
PING_PROBABILITY = float(os.environ.get("PING_PROBABILITY", "0.18"))

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
GEMINI_URL = (
    f"https://generativelanguage.googleapis.com/v1beta/models/"
    f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
)
BOT_ID = int(BOT_TOKEN.split(":")[0])

HISTORY: dict[str, deque[dict]] = defaultdict(lambda: deque(maxlen=18))
CHAT_META: dict[str, dict] = {}
PENDING_REPLIES: dict[str, dict] = {}  # key -> {conn_id, chat_id, texts, due_ts, is_night_sleep}
CHAT_LOCKS: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
SEEN_UPDATES: deque[int] = deque(maxlen=3000)
SEEN_UPDATE_SET: set[int] = set()
LAST_BOT_LINES: dict[str, deque[str]] = defaultdict(lambda: deque(maxlen=8))

WEIRD_MARKERS = (
    "хд", "xd", "бакуган", "реестр", "пони", "сюр", "бред", "шиз", "кринж",
    "рофл", "абсурд", "чай", "кофе", "ночь", "режим", "деревн", "призрак",
)
BORING_MARKERS = ("ок", "ясн", "понятно", "угу", "хз", "норм")


def make_key(conn_id: str, chat_id: int) -> str:
    return f"{conn_id}:{chat_id}"


def local_now() -> datetime:
    return datetime.now(timezone(timedelta(hours=TZ_OFFSET_HOURS)))


def is_sleep_hour(hour: int) -> bool:
    if SLEEP_START_HOUR < SLEEP_END_HOUR:
        return SLEEP_START_HOUR <= hour < SLEEP_END_HOUR
    return hour >= SLEEP_START_HOUR or hour < SLEEP_END_HOUR


def seconds_until_morning(now_dt: datetime) -> float:
    jitter_min = random.randint(0, 45)
    target = now_dt.replace(hour=SLEEP_END_HOUR, minute=jitter_min, second=random.randint(0, 59), microsecond=0)
    if target <= now_dt:
        target += timedelta(days=1)
    return max(60.0, (target - now_dt).total_seconds())


def compute_reply_delay(now_dt: datetime) -> tuple[float, bool]:
    if is_sleep_hour(now_dt.hour):
        if random.random() < NIGHT_AWAKE_CHANCE:
            # Ночью не спит: иногда сразу, иногда пару минут
            if random.random() < 0.5:
                return random.uniform(1.5, 5.0), False
            return random.uniform(60.0, 300.0), False
        return seconds_until_morning(now_dt), True

    r = random.random()
    if r < INSTANT_REPLY_CHANCE:
        return random.uniform(1.5, 6.0), False
    if r < INSTANT_REPLY_CHANCE + 0.45:
        return random.uniform(SHORT_AWAY_MIN_SEC, SHORT_AWAY_MAX_SEC), False
    return random.uniform(LONG_AWAY_MIN_SEC, LONG_AWAY_MAX_SEC), False


def save_state() -> None:
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "history": {k: list(v) for k, v in HISTORY.items()},
            "meta": CHAT_META,
            "pending": PENDING_REPLIES,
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
            HISTORY[k] = deque(items[-18:], maxlen=18)
        CHAT_META.update(data.get("meta") or {})
        PENDING_REPLIES.update(data.get("pending") or {})
        logger.info("Loaded state: %d chats, %d pending", len(CHAT_META), len(PENDING_REPLIES))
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


def update_interest_score(meta: dict, text: str) -> None:
    score = float(meta.get("interest", 0.0))
    low = text.lower().strip()

    if len(text) >= 18 or "?" in text:
        score += 0.35
    if any(m in low for m in WEIRD_MARKERS) or any(ch in text for ch in ("(", ")", ">", "<", "!", "~")):
        score += 0.9
    if low in BORING_MARKERS:
        score -= 0.45
    if any(bad in low for bad in ("отстань", "не пиши", "игнор", "блок")):
        score -= 2.0

    meta["interest"] = max(-3.0, min(5.0, round(score, 2)))


def vibe_label(score: float) -> str:
    if score >= 2.2:
        return "зацепило, можно шутить смелее и теплее"
    if score >= 0.6:
        return "любопытно, есть лёгкий интерес и ирония"
    if score <= -1.5:
        return "напрягает, держи дистанцию без лишнего спама"
    return "нейтрально-присматриваешься, проверяешь на странность"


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


def build_chat_prompt(key: str, waking_up: bool = False) -> str:
    meta = CHAT_META.get(key, {})
    name = meta.get("name") or "собеседник"
    username = meta.get("username")
    who = f"{name} (@{username})" if username else name
    msg_count = meta.get("user_messages", 0)
    score = float(meta.get("interest", 0.0))
    stage = "новый диалог" if msg_count <= 2 else "продолжение диалога"
    wake_note = " ты только что проснулся после ночи, можешь лениво упомянуть это, если уместно." if waking_up else ""
    return (
        f"{BASE_PERSONA}\n\n"
        f"изолированный чат: собеседник — {who}. стадия: {stage}. "
        f"твоё текущее отношение к этому человеку ({score}): {vibe_label(score)}. "
        f"не смешивай память с другими чатами. пиши коротко (1–3 строки), живо и по делу.{wake_note}"
    )


async def ask_gemini(
    session: aiohttp.ClientSession,
    key: str,
    user_text: str | None = None,
    proactive_hint: str | None = None,
    waking_up: bool = False,
) -> str:
    history = HISTORY[key]
    contents = list(history)

    if user_text is not None:
        contents.append({"role": "user", "parts": [{"text": user_text}]})
    elif proactive_hint:
        contents.append({"role": "user", "parts": [{"text": proactive_hint}]})

    payload = {
        "system_instruction": {"parts": [{"text": build_chat_prompt(key, waking_up=waking_up)}]},
        "contents": contents[-18:],
        "generationConfig": {
            "temperature": 0.95,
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

    final_reply = "\n".join(filtered) if filtered else (parts[0] if parts else "хм")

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
            await asyncio.sleep(1.0)
        await tg_call(
            session,
            "sendChatAction",
            {"business_connection_id": conn_id, "chat_id": chat_id, "action": "typing"},
        )
        await asyncio.sleep(0.45)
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
    now_dt = local_now()
    now_ts = time.time()
    today_str = now_dt.strftime("%Y-%m-%d")

    meta = CHAT_META.setdefault(
        key,
        {
            "conn_id": conn_id,
            "chat_id": chat_id,
            "name": sender.get("first_name") or chat.get("first_name") or "собеседник",
            "username": sender.get("username") or chat.get("username"),
            "user_messages": 0,
            "interest": 0.0,
            "last_user_ts": 0.0,
            "last_bot_ts": 0.0,
            "last_user_text": "",
            "ping_day": today_str,
            "ping_count_today": 0,
        },
    )

    if meta.get("last_user_text") == text and (now_ts - meta.get("last_user_ts", 0.0)) < 3.0:
        return web.Response(text="ok")

    meta["user_messages"] = int(meta.get("user_messages", 0)) + 1
    meta["last_user_ts"] = now_ts
    meta["last_user_text"] = text
    if sender.get("first_name"):
        meta["name"] = sender["first_name"]
    if sender.get("username"):
        meta["username"] = sender["username"]
    update_interest_score(meta, text)

    delay_sec, is_night_sleep = compute_reply_delay(now_dt)
    pending = PENDING_REPLIES.get(key)
    if pending:
        pending["texts"].append(text)
        # Если человек дописывает, не даём таймеру уехать бесконечно далеко
        pending["due_ts"] = min(float(pending["due_ts"]), now_ts + DEBOUNCE_SEC) if not is_night_sleep else float(pending["due_ts"])
    else:
        PENDING_REPLIES[key] = {
            "conn_id": conn_id,
            "chat_id": chat_id,
            "texts": [text],
            "due_ts": now_ts + delay_sec,
            "is_night_sleep": is_night_sleep,
        }

    save_state()
    return web.Response(text="ok")


async def worker_loop(app: web.Application) -> None:
    last_ping_check = 0.0
    while True:
        await asyncio.sleep(5.0)
        now_ts = time.time()
        now_dt = local_now()
        session: aiohttp.ClientSession = app["session"]

        # 1. Отправка отложенных / утренних ответов
        for key, item in list(PENDING_REPLIES.items()):
            if float(item.get("due_ts", 0.0)) > now_ts:
                continue

            async with CHAT_LOCKS[key]:
                current = PENDING_REPLIES.pop(key, None)
                if not current:
                    continue
                conn_id = current["conn_id"]
                chat_id = current["chat_id"]
                combined_text = "\n".join(current.get("texts") or [])
                waking_up = bool(current.get("is_night_sleep"))

                if combined_text:
                    reply = await ask_gemini(session, key, user_text=combined_text, waking_up=waking_up)
                    await send_bubbles(session, conn_id, chat_id, reply, max_parts=3)
                    meta = CHAT_META.get(key)
                    if meta is not None:
                        meta["last_bot_ts"] = time.time()
                save_state()

        # 2. Рандомная инициатива в течение дня
        if not RANDOM_PING_ENABLED or (now_ts - last_ping_check) < PING_CHECK_INTERVAL_SEC:
            continue
        last_ping_check = now_ts

        if is_sleep_hour(now_dt.hour):
            continue

        today_str = now_dt.strftime("%Y-%m-%d")
        silence_sec = PING_MIN_SILENCE_HOURS * 3600

        for key, meta in list(CHAT_META.items()):
            if key in PENDING_REPLIES:
                continue
            if meta.get("ping_day") != today_str:
                meta["ping_day"] = today_str
                meta["ping_count_today"] = 0
            if int(meta.get("ping_count_today", 0)) >= PING_MAX_PER_DAY:
                continue
            if float(meta.get("interest", 0.0)) <= -1.0:
                continue

            last_user_ts = float(meta.get("last_user_ts", 0.0))
            last_bot_ts = float(meta.get("last_bot_ts", 0.0))
            last_activity = max(last_user_ts, last_bot_ts)
            if last_activity <= 0 or (now_ts - last_activity) < silence_sec:
                continue
            if last_bot_ts > last_user_ts:
                continue
            if random.random() > PING_PROBABILITY:
                continue

            conn_id = meta.get("conn_id")
            chat_id = meta.get("chat_id")
            if not conn_id or not chat_id:
                continue

            async with CHAT_LOCKS[key]:
                hint = (
                    "[внутренний импульс: тебе внезапно захотелось написать этому человеку "
                    "в рандомный момент. напиши ровно 1 короткую живую фразу — странное наблюдение, "
                    "мини-историю или лёгкий вопрос по контексту чата. без спама и без «напоминаю о себе».]"
                )
                reply = await ask_gemini(session, key, proactive_hint=hint)
                await send_bubbles(session, conn_id, chat_id, reply, max_parts=1)
                meta["last_bot_ts"] = time.time()
                meta["ping_count_today"] = int(meta.get("ping_count_today", 0)) + 1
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
                "drop_pending_updates": True,
                "allowed_updates": ["business_connection", "business_message"],
            },
        ) as resp:
            logger.info("setWebhook -> %s", await resp.json())
    app["worker_task"] = asyncio.create_task(worker_loop(app))


async def on_cleanup(app: web.Application):
    task = app.get("worker_task")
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