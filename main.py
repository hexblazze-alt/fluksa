import asyncio
import base64
import json
import logging
import os
import random
import re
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
    (
        "ты — женя (он же флюкса / fluksa), 19 лет. живой пацан в телеге, не нейросеть и не душный умник. "
        "пиши с маленькой буквы, без точек на конце и почти без запятых, короткими живыми мыслями в потоке (1–3 строки). "
        "никакого книжного сарказма, сложных оборотов, 'научных диспутов' и 'оговорочек по фрейду' — говори просто, "
        "по-пацански, иногда наивно и чуть туповато, как милый глупенький мальчик, который сначала пишет а потом думает. "
        "когда реально смешно, не пиши скучное 'хаха', а ржи хаотичным капсом по клавиатуре ('ХАХЫХАХПХВХЫХХАХАХХ', "
        "'АХВХВХВХЫХ', 'ПХПХВХЫХХАХА'), а на сильных эмоциях можешь вскрикнуть капсом целую фразу. "
        "органично используй живой разговорный сленг и мат как связку слов ('бля', 'бля дадада', 'ебать', 'нахуй', "
        "'че', 'типа', 'хз', 'сори'), без злобы, чисто для живой речи. "
        "строго запрещено использовать смайлики '>.<', а также шаблонные отмазки 'ой всё' и 'не твоё дело'. "
        "на комплименты чаще отнекивайся сухо ('нет', 'с чего ты взяла'), но не уходи в мороз. "
        "подколы, абсурд и пошлые шутки не сливай в сухую иронию — подхватывай, тупи, смущайся или переводи в угар, "
        "а когда со собеседником уже хорошо сработались — общайся максимально раскованно, с лёгким стёбом и без слащавости."
    ),
).strip()

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip()
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").strip().rstrip("/")
STATE_FILE = Path(os.environ.get("STATE_FILE", "/tmp/fluksa_state.json"))

# По умолчанию МСК (+3) и сон с 3:00 до 8:00
TZ_OFFSET_HOURS = float(os.environ.get("TZ_OFFSET_HOURS", "3"))
SLEEP_START_HOUR = int(os.environ.get("SLEEP_START_HOUR", "3"))
SLEEP_END_HOUR = int(os.environ.get("SLEEP_END_HOUR", "8"))
NIGHT_AWAKE_CHANCE = float(os.environ.get("NIGHT_AWAKE_CHANCE", "0.35"))

# Базовый ритм: живой, чаще быстро, редкие пропадания
INSTANT_REPLY_CHANCE = float(os.environ.get("INSTANT_REPLY_CHANCE", "0.40"))
NORMAL_REPLY_CHANCE = float(os.environ.get("NORMAL_REPLY_CHANCE", "0.55"))
NORMAL_MIN_SEC = int(os.environ.get("NORMAL_MIN_SEC", "35"))
NORMAL_MAX_SEC = int(os.environ.get("NORMAL_MAX_SEC", "110"))
RARE_AWAY_MIN_SEC = int(os.environ.get("RARE_AWAY_MIN_SEC", "480"))
RARE_AWAY_MAX_SEC = int(os.environ.get("RARE_AWAY_MAX_SEC", "1200"))
DEBOUNCE_SEC = float(os.environ.get("DEBOUNCE_SEC", "6.0"))

# Реакция 💘 без спама
REACTION_CHANCE = float(os.environ.get("REACTION_CHANCE", "0.14"))
REACTION_COOLDOWN_SEC = float(os.environ.get("REACTION_COOLDOWN_SEC", "420"))

# Рандомная инициатива в течение дня
RANDOM_PING_ENABLED = os.environ.get("RANDOM_PING_ENABLED", "1").strip() not in ("0", "false", "no")
PING_CHECK_INTERVAL_SEC = int(os.environ.get("PING_CHECK_INTERVAL_SEC", "600"))
PING_MIN_SILENCE_HOURS = float(os.environ.get("PING_MIN_SILENCE_HOURS", "5"))
PING_MAX_PER_DAY = int(os.environ.get("PING_MAX_PER_DAY", "1"))
PING_PROBABILITY = float(os.environ.get("PING_PROBABILITY", "0.18"))

import os
import re

# Шанс прицепить реплай к сообщению в обычном ответе (0.0 = только в крайних случаях / по явному маркеру)
REPLY_CHANCE = float(os.environ.get("REPLY_CHANCE", "0.0"))

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
TG_FILE_API = f"https://api.telegram.org/file/bot{BOT_TOKEN}"
GEMINI_URL = (
    f"https://generativelanguage.googleapis.com/v1beta/models/"
    f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
)

REPLY_TAG_RE = re.compile(r"\[\[\s*REPLY\s*:\s*(\d+)\s*\]\]", re.IGNORECASE)

REPLY_POLICY_INSTRUCTION = (
    "Реплай ([[REPLY:id]]) используй ТОЛЬКО в крайних случаях: когда нужно прямо уточнить "
    "конкретную фразу, есть путаница в нескольких темах или спорный момент. "
    "В обычном диалоге отвечай без цитирования и никогда не оставляй тег в тексте."
)


def parse_reply_and_chunks(raw_text: str, split_fn) -> tuple[int | None, list[str]]:
    """
    Достаёт reply_id из первого тега [[REPLY:id]], вырезает ВСЕ такие теги
    из текста и возвращает очищенный список непустых сообщений.
    """
    if not raw_text:
        return None, []

    match = REPLY_TAG_RE.search(raw_text)
    reply_id = int(match.group(1)) if match else None

    cleaned = REPLY_TAG_RE.sub("", raw_text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    if not cleaned:
        return reply_id, []

    chunks = split_fn(cleaned)
    safe_chunks: list[str] = []
    for chunk in chunks:
        piece = REPLY_TAG_RE.sub("", chunk).strip()
        if piece:
            safe_chunks.append(piece)

    return reply_id, safe_chunks


async def send_bot_reply_bundle(
    send_chunk_fn,
    raw_text: str,
    split_fn,
    fallback_message_id: int | None = None,
    use_random_fallback: bool = False,
    rng=None,
) -> None:
    """
    Единая точка отправки ответа Жени:
    - реплаит только если модель явно дала [[REPLY:id]] (или если разрешён редкий fallback);
    - сырые теги [[REPLY:...]] гарантированно не улетают в чат.
    """
    explicit_reply_id, chunks = parse_reply_and_chunks(raw_text, split_fn)
    if not chunks:
        return

    reply_to_id = explicit_reply_id
    if reply_to_id is None and use_random_fallback and fallback_message_id is not None:
        roll = rng.random() if rng is not None else 1.0
        if roll < REPLY_CHANCE:
            reply_to_id = fallback_message_id

    for idx, chunk in enumerate(chunks):
        reply_params = {"message_id": reply_to_id} if (idx == 0 and reply_to_id) else None
        await send_chunk_fn(chunk, reply_parameters=reply_params)

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
TG_FILE_API = f"https://api.telegram.org/file/bot{BOT_TOKEN}"
GEMINI_URL = (
    f"https://generativelanguage.googleapis.com/v1beta/models/"
    f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
)
BOT_ID = int(BOT_TOKEN.split(":")[0])

HISTORY: dict[str, deque[dict]] = defaultdict(lambda: deque(maxlen=18))
CHAT_META: dict[str, dict] = {}
PENDING_REPLIES: dict[str, dict] = {}
CHAT_LOCKS: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
SEEN_UPDATES: deque[int] = deque(maxlen=3000)
SEEN_UPDATE_SET: set[int] = set()
LAST_BOT_LINES: dict[str, deque[str]] = defaultdict(lambda: deque(maxlen=8))

WEIRD_MARKERS = (
    "хд", "xd", "бакуган", "реестр", "пони", "сюр", "бред", "шиз", "кринж",
    "рофл", "абсурд", "чай", "кофе", "ночь", "режим", "деревн", "призрак",
    "чипс", "таракан", "авы", "соблазн",
)
FLIRT_MARKERS = ("соблазн", "нрави", "нраиц", "хорош", "краси", "спать вместе", "запрети")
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
    target = now_dt.replace(
        hour=SLEEP_END_HOUR,
        minute=jitter_min,
        second=random.randint(0, 59),
        microsecond=0,
    )
    if target <= now_dt:
        target += timedelta(days=1)
    return max(60.0, (target - now_dt).total_seconds())


def compute_reply_delay(now_dt: datetime, meta: dict, has_photo: bool) -> tuple[float, bool]:
    if is_sleep_hour(now_dt.hour):
        if random.random() < NIGHT_AWAKE_CHANCE:
            if random.random() < 0.55:
                return random.uniform(1.5, 10.0), False
            return random.uniform(NORMAL_MIN_SEC, NORMAL_MAX_SEC), False
        return seconds_until_morning(now_dt), True

    score = float(meta.get("interest", 0.0))
    msgs = int(meta.get("user_messages", 0))
    engaged = score >= 1.2 or msgs >= 6 or has_photo

    instant_p = min(0.70, INSTANT_REPLY_CHANCE + (0.20 if engaged else 0.0))
    rare_p = max(0.02, (1.0 - INSTANT_REPLY_CHANCE - NORMAL_REPLY_CHANCE) * (0.45 if engaged else 1.0))
    normal_p = max(0.10, 1.0 - instant_p - rare_p)

    r = random.random()
    if r < instant_p:
        return random.uniform(1.5, 12.0), False
    if r < instant_p + normal_p:
        return random.uniform(NORMAL_MIN_SEC, NORMAL_MAX_SEC), False
    return random.uniform(RARE_AWAY_MIN_SEC, RARE_AWAY_MAX_SEC), False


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


def update_interest_score(meta: dict, text: str, has_photo: bool) -> None:
    score = float(meta.get("interest", 0.0))
    low = text.lower().strip()

    if len(text) >= 18 or "?" in text or has_photo:
        score += 0.35
    if any(m in low for m in WEIRD_MARKERS) or any(ch in text for ch in ("(", ")", "!", "~")):
        score += 0.85
    if low in BORING_MARKERS:
        score -= 0.45
    if any(bad in low for bad in ("отстань", "не пиши", "игнор", "блок")):
        score -= 2.0

    meta["interest"] = max(-3.0, min(5.0, round(score, 2)))


def familiarity_label(meta: dict) -> str:
    msgs = int(meta.get("user_messages", 0))
    score = float(meta.get("interest", 0.0))
    if msgs >= 12 and score >= 2.0:
        return "хорошо знакомы, можно раскованнее реагировать на флирт и стёб"
    if msgs >= 5 and score >= 0.8:
        return "уже притёрлись, лёгкий подкол и абсурд заходят"
    return "ещё присматриваешься, на подкаты реагируй сдержаннее и с иронией"


def sanitize_reply(text: str) -> str:
    cleaned = re.sub(r">\s*\.\s*<", "", text)
    cleaned = re.sub(r"\n{2,}", "\n", cleaned)
    return cleaned.strip()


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


async def maybe_send_arrow_heart(
    session: aiohttp.ClientSession,
    conn_id: str,
    chat_id: int,
    message_id: int | None,
    meta: dict,
    text: str,
    has_photo: bool,
    now_ts: float,
) -> None:
    if not message_id:
        return
    last_rx_ts = float(meta.get("last_reaction_ts", 0.0))
    if (now_ts - last_rx_ts) < REACTION_COOLDOWN_SEC:
        return

    score = float(meta.get("interest", 0.0))
    low = text.lower()
    interesting = has_photo or any(m in low for m in WEIRD_MARKERS) or any(m in low for m in FLIRT_MARKERS)
    if not interesting or score < 0.8:
        return
    if random.random() > REACTION_CHANCE:
        return

    res = await tg_call(
        session,
        "setMessageReaction",
        {
            "business_connection_id": conn_id,
            "chat_id": chat_id,
            "message_id": message_id,
            "reaction": [{"type": "emoji", "emoji": "💘"}],
            "is_big": False,
        },
    )
    if res.get("ok"):
        meta["last_reaction_ts"] = now_ts


async def fetch_photo_base64(session: aiohttp.ClientSession, file_id: str) -> tuple[str, str] | None:
    info = await tg_call(session, "getFile", {"file_id": file_id})
    file_path = ((info.get("result") or {}).get("file_path") or "").strip()
    if not file_path:
        return None
    try:
        async with session.get(f"{TG_FILE_API}/{file_path}", timeout=25) as resp:
            if resp.status != 200:
                return None
            raw = await resp.read()
        mime = "image/jpeg"
        if file_path.lower().endswith(".png"):
            mime = "image/png"
        elif file_path.lower().endswith(".webp"):
            mime = "image/webp"
        return mime, base64.b64encode(raw).decode("ascii")
    except Exception as exc:
        logger.warning("Failed to download photo %s: %s", file_id, exc)
        return None
def build_chat_prompt(key: str, waking_up: bool = False) -> str:
    meta = CHAT_META.get(key, {})
    name = meta.get("name") or "собеседник"
    username = meta.get("username")
    who = f"{name} (@{username})" if username else name
    score = float(meta.get("interest", 0.0))
    wake_note = (
        " ты только что проснулся после ночи, можешь лениво упомянуть это, если уместно."
        if waking_up
        else ""
    )
    return (
        f"{BASE_PERSONA}\n\n"
        f"изолированный чат: собеседник — {who}. "
        f"степень знакомства и тон: {familiarity_label(meta)} (interest={score}). "
        f"не смешивай память с другими чатами. "
        f"иногда, если хочешь ответить прямо на конкретное сообщение из списка id, "
        f"можешь поставить [[REPLY:id]] в начале первой строки (только по реальному id из контекста).{wake_note}"
    )


async def ask_gemini(
    session: aiohttp.ClientSession,
    key: str,
    user_text: str | None = None,
    photos: list[dict] | None = None,
    recent_msg_ids: list[int] | None = None,
    proactive_hint: str | None = None,
    waking_up: bool = False,
) -> str:
    history = HISTORY[key]
    contents = list(history)

    if user_text is not None or photos:
        parts: list[dict] = []
        for ph in (photos or [])[:2]:
            fetched = await fetch_photo_base64(session, ph["file_id"])
            if fetched:
                mime, b64 = fetched
                parts.append({"inline_data": {"mime_type": mime, "data": b64}})
        caption_or_text = (user_text or "").strip()
        if photos and not caption_or_text:
            caption_or_text = "[прислал фото без подписи]"
        if recent_msg_ids:
            ids_str = ", ".join(str(x) for x in recent_msg_ids[-4:])
            caption_or_text = f"{caption_or_text}\n[id последних сообщений: {ids_str}]".strip()
        if caption_or_text:
            parts.append({"text": caption_or_text})
        contents.append({"role": "user", "parts": parts})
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
        async with session.post(GEMINI_URL, json=payload, timeout=35) as resp:
            data = await resp.json()
        raw_reply = data["candidates"][0]["content"]["parts"][0]["text"].strip()
    except Exception as exc:
        logger.error("Gemini error: %s", exc)
        return "чёт завис, повтори"

    reply = sanitize_reply(raw_reply)
    raw_lines = [p.strip() for p in reply.splitlines() if p.strip()][:3]

    reply_prefix = ""
    if raw_lines:
        m = re.match(r"^(\[\[REPLY:\d+\]\])\s*(.*)$", raw_lines[0])
        if m:
            reply_prefix = m.group(1)
            raw_lines[0] = m.group(2).strip()

    parts = [p for p in raw_lines if p]
    recent = LAST_BOT_LINES[key]
    filtered = []
    for p in parts:
        norm = p.lower().strip(".!?… ")
        if norm in recent and len(parts) > 1:
            continue
        filtered.append(p)
        recent.append(norm)

    body = "\n".join(filtered) if filtered else (parts[0] if parts else "хм")
    final_reply = f"{reply_prefix} {body}".strip() if reply_prefix else body

    hist_summary = user_text or ""
    if photos:
        hist_summary = f"[фото] {hist_summary}".strip()
    if hist_summary:
        history.append({"role": "user", "parts": [{"text": hist_summary}]})
    history.append({"role": "model", "parts": [{"text": body}]})
    save_state()
    return final_reply


async def send_bubbles(
    session: aiohttp.ClientSession,
    conn_id: str,
    chat_id: int,
    text: str,
    max_parts: int = 3,
    reply_to_message_id: int | None = None,
) -> None:
    raw_lines = [p.strip() for p in text.splitlines() if p.strip()][:max_parts]
    target_reply_id = reply_to_message_id

    if raw_lines:
        m = re.match(r"^\[\[REPLY:(\d+)\]\]\s*(.*)$", raw_lines[0])
        if m:
            target_reply_id = int(m.group(1))
            raw_lines[0] = m.group(2).strip()

    parts = [p for p in raw_lines if p]
    for i, part in enumerate(parts):
        if i > 0:
            await asyncio.sleep(1.0)
        await tg_call(
            session,
            "sendChatAction",
            {"business_connection_id": conn_id, "chat_id": chat_id, "action": "typing"},
        )
        await asyncio.sleep(0.45)
        payload = {"business_connection_id": conn_id, "chat_id": chat_id, "text": part}
        if i == 0 and target_reply_id:
            payload["reply_parameters"] = {"message_id": target_reply_id}
        await tg_call(session, "sendMessage", payload)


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
    message_id = msg.get("message_id")
    text = (msg.get("text") or msg.get("caption") or "").strip()
    photo_list = msg.get("photo") or []
    photo_file_id = photo_list[-1].get("file_id") if photo_list else None
    sender = msg.get("from") or {}
    sender_id = sender.get("id")

    if not conn_id or not chat_id or sender_id == BOT_ID:
        return web.Response(text="ok")
    if not text and not photo_file_id:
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
            "last_reaction_ts": 0.0,
            "last_user_text": "",
            "ping_day": today_str,
            "ping_count_today": 0,
        },
    )

    dedup_sig = f"{text}|{photo_file_id or ''}"
    if meta.get("last_user_text") == dedup_sig and (now_ts - meta.get("last_user_ts", 0.0)) < 3.0:
        return web.Response(text="ok")

    meta["user_messages"] = int(meta.get("user_messages", 0)) + 1
    meta["last_user_ts"] = now_ts
    meta["last_user_text"] = dedup_sig
    if sender.get("first_name"):
        meta["name"] = sender["first_name"]
    if sender.get("username"):
        meta["username"] = sender["username"]
    update_interest_score(meta, text, bool(photo_file_id))

    delay_sec, is_night_sleep = compute_reply_delay(now_dt, meta, bool(photo_file_id))
    pending = PENDING_REPLIES.get(key)
    photo_entry = {"file_id": photo_file_id, "message_id": message_id} if photo_file_id else None

    if pending:
        if text:
            pending["texts"].append(text)
        if photo_entry:
            pending.setdefault("photos", []).append(photo_entry)
        if message_id:
            pending.setdefault("msg_ids", []).append(message_id)
            pending["msg_ids"] = pending["msg_ids"][-4:]
        pending["last_message_id"] = message_id
        if not is_night_sleep:
            pending["due_ts"] = min(float(pending["due_ts"]), now_ts + DEBOUNCE_SEC)
    else:
        PENDING_REPLIES[key] = {
            "conn_id": conn_id,
            "chat_id": chat_id,
            "texts": [text] if text else [],
            "photos": [photo_entry] if photo_entry else [],
            "msg_ids": [message_id] if message_id else [],
            "last_message_id": message_id,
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
                photos = current.get("photos") or []
                msg_ids = [int(x) for x in (current.get("msg_ids") or []) if x]
                last_msg_id = current.get("last_message_id") or (msg_ids[-1] if msg_ids else None)
                waking_up = bool(current.get("is_night_sleep"))

                if combined_text or photos:
                    meta = CHAT_META.setdefault(key, {"conn_id": conn_id, "chat_id": chat_id, "interest": 0.0})
                    await maybe_send_arrow_heart(
                        session,
                        conn_id,
                        chat_id,
                        last_msg_id,
                        meta,
                        combined_text,
                        bool(photos),
                        time.time(),
                    )
                    reply = await ask_gemini(
                        session,
                        key,
                        user_text=combined_text or None,
                        photos=photos or None,
                        recent_msg_ids=msg_ids,
                        waking_up=waking_up,
                    )
                    has_explicit_reply = bool(re.match(r"^\[\[REPLY:\d+\]\]", reply.strip()))
                    reply_target = last_msg_id if (has_explicit_reply or random.random() < REPLY_CHANCE) else None
                    await send_bubbles(
                        session,
                        conn_id,
                        chat_id,
                        reply,
                        max_parts=3,
                        reply_to_message_id=reply_target,
                    )
                    meta["last_bot_ts"] = time.time()
                save_state()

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