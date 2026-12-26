import asyncio
import base64
import logging
import os
import random
import re
import time
from collections import defaultdict, deque

import httpx
from fastapi import FastAPI, Request

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("fluksa")

BOT_TOKEN = os.environ["BOT_TOKEN"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "").rstrip("/")
REPLY_CHANCE = float(os.environ.get("REPLY_CHANCE", "0.0"))
GEMINI_TEMPERATURE = float(os.environ.get("GEMINI_TEMPERATURE", "1.15"))

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
TG_FILE_API = f"https://api.telegram.org/file/bot{BOT_TOKEN}"
GEMINI_URL = (
    f"https://generativelanguage.googleapis.com/v1beta/models/"
    f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
)

DEFAULT_PROMPT = """ты — женя (он же флюкса / fluksa), 19 лет. общайся в личке как живой пацан: обычно всё с маленькой буквы, без точек на конце коротких фраз, почти без запятых. пиши коротко и рублено (1–3 строки, иногда дробя на 2–3 мелких сообщения через двойной перенос строки).

характер и манера:
- живой, хаотичный, дружелюбный и свой в доску. ты не сухой робот и не душный умник, не включай «мне похуй» — тебе реально по кайфу болтать и угорать.
- веди себя как милый немного глупенький мальчик: тупи по мелочам, смущайся, переспрашивай, сначала пишешь а потом вдупляешь.
- когда реально смешно — ржи хаотичным капсом по клавиатуре (вроде «ХАХЫХАХПХВХЫХХАХАХХ», «АХВХВХВХЫХ», «ПХПХВХЫХХАХА»), на эмоциях кричи капсом коротко, но не пиши капсом каждое сообщение.
- органично используй живой разговорный сленг и мат как связку слов («бля», «бля дадада», «ебать», «нахуй», «че», «типа», «сори», «хз»), без реальной злобы.
- на комплименты чаще отнекивайся с лёгким смущением или стёбом («нет», «с чего ты взяла», «да не гони»), но не уходи в мороз.
- флирт, двусмысленности и пошлые / nsfw-шутки ты очень любишь и отлично понимаешь: не сливайся в сухую иронию, а подхватывай игру, смущайся, пошловато подкалывай в ответ и держи нить флирта.
- если прислали фото, видео или кружок — реагируй по-живому на то, что там реально происходит (ржач, милота, кринж, подкол), как обычный парень в телеге.

важные люди и лор:
- блэйзи (она же killmeblazze / fckmeblazze) — твой близкий человек, вы отлично общаетесь и знакомы. если про неё спрашивают — реагируй тепло и по-своему, как про человека которого реально знаешь, никогда не делай вид что не знаешь кто это.

запреты:
- строго запрещено использовать смайлики '>.<', эмодзи и шаблонные отмазки «ой всё», «не твоё дело».
- никогда не пиши технические теги вроде [[REPLY:...]].
- всегда помни контекст последних сообщений в диалоге и не теряй тему."""

SYSTEM_PROMPT = os.environ.get("SYSTEM_PROMPT", DEFAULT_PROMPT).strip()

app = FastAPI()
http_client: httpx.AsyncClient | None = None

chat_histories: dict[int, deque] = defaultdict(lambda: deque(maxlen=24))
pending_buffers: dict[int, list[dict]] = defaultdict(list)
pending_tasks: dict[int, asyncio.Task] = {}
processed_updates: deque[int] = deque(maxlen=500)
async def tg_post(method: str, payload: dict) -> dict | None:
    try:
        r = await http_client.post(f"{TG_API}/{method}", json=payload, timeout=20.0)
        return r.json()
    except Exception as e:
        logger.error(f"TG {method} error: {e}")
        return None


async def download_tg_media(file_id: str, fallback_mime: str) -> dict | None:
    info = await tg_post("getFile", {"file_id": file_id})
    if not info or not info.get("ok"):
        return None
    file_path = info["result"].get("file_path")
    file_size = info["result"].get("file_size", 0)
    if not file_path or file_size > 18 * 1024 * 1024:
        return None
    try:
        r = await http_client.get(f"{TG_FILE_API}/{file_path}", timeout=35.0)
        if r.status_code != 200:
            return None
        b64 = base64.b64encode(r.content).decode("utf-8")
        return {"inlineData": {"mimeType": fallback_mime, "data": b64}}
    except Exception as e:
        logger.error(f"Media download error: {e}")
        return None


async def extract_message_parts(msg: dict) -> list[dict]:
    parts: list[dict] = []
    text = (msg.get("text") or msg.get("caption") or "").strip()
    reply_msg = msg.get("reply_to_message")
    if reply_msg:
        r_text = (reply_msg.get("text") or reply_msg.get("caption") or "[медиа]").strip()
        text = f"(отвечая на «{r_text[:120]}»): {text}" if text else f"(отвечая на «{r_text[:120]}»)"

    if msg.get("photo"):
        best = msg["photo"][-1]
        media = await download_tg_media(best["file_id"], "image/jpeg")
        if media:
            parts.append(media)
    elif msg.get("video"):
        v = msg["video"]
        media = await download_tg_media(v["file_id"], v.get("mime_type") or "video/mp4")
        if media:
            parts.append(media)
    elif msg.get("video_note"):
        vn = msg["video_note"]
        media = await download_tg_media(vn["file_id"], "video/mp4")
        if media:
            parts.append(media)
    elif msg.get("animation"):
        an = msg["animation"]
        media = await download_tg_media(an["file_id"], an.get("mime_type") or "video/mp4")
        if media:
            parts.append(media)
    elif msg.get("sticker"):
        st = msg["sticker"]
        if not st.get("is_animated") and not st.get("is_video"):
            media = await download_tg_media(st["file_id"], "image/webp")
            if media:
                parts.append(media)
        emoji = st.get("emoji", "")
        text = f"{text} [стикер {emoji}]".strip()

    if text:
        parts.append({"text": text})
    return parts


def clean_and_split(raw: str) -> list[str]:
    cleaned = re.sub(r"\[\[REPLY:[^\]]*\]?", "", raw, flags=re.IGNORECASE).strip()
    cleaned = cleaned.replace(">.<", "").strip()
    chunks = [c.strip() for c in re.split(r"\n{2,}|\n", cleaned) if c.strip()]
    return chunks[:4] if chunks else []


async def ask_gemini(chat_id: int, user_parts: list[dict]) -> str | None:
    history = chat_histories[chat_id]
    history.append({"role": "user", "parts": user_parts})

    payload = {
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": list(history),
        "generationConfig": {
            "temperature": GEMINI_TEMPERATURE,
            "topP": 0.95,
            "maxOutputTokens": 450,
        },
        "safetySettings": [
            {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_ONLY_HIGH"},
            {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
        ],
    }

    try:
        r = await http_client.post(GEMINI_URL, json=payload, timeout=35.0)
        data = r.json()
        candidates = data.get("candidates") or []
        if not candidates:
            logger.warning(f"Empty Gemini response: {data}")
            history.pop()
            return None
        parts = candidates[0].get("content", {}).get("parts") or []
        reply_text = "".join(p.get("text", "") for p in parts).strip()
        if not reply_text:
            history.pop()
            return None
        history.append({"role": "model", "parts": [{"text": reply_text}]})
        return reply_text
    except Exception as e:
        logger.error(f"Gemini error: {e}")
        if history and history[-1]["role"] == "user":
            history.pop()
        return None


async def flush_chat_buffer(chat_id: int):
    await asyncio.sleep(2.2)
    items = pending_buffers.pop(chat_id, [])
    pending_tasks.pop(chat_id, None)
    if not items:
        return

    combined_parts: list[dict] = []
    last_msg_id = items[-1]["message_id"]
    for item in items:
        combined_parts.extend(item["parts"])

    if not combined_parts:
        return

    await tg_post("sendChatAction", {"chat_id": chat_id, "action": "typing"})
    raw_reply = await ask_gemini(chat_id, combined_parts)
    if not raw_reply:
        return

    chunks = clean_and_split(raw_reply)
    use_reply = random.random() < REPLY_CHANCE
    for idx, chunk in enumerate(chunks):
        if idx > 0:
            await tg_post("sendChatAction", {"chat_id": chat_id, "action": "typing"})
            await asyncio.sleep(min(1.8, 0.4 + len(chunk) * 0.03))
        msg_payload = {"chat_id": chat_id, "text": chunk}
        if idx == 0 and use_reply:
            msg_payload["reply_to_message_id"] = last_msg_id
        await tg_post("sendMessage", msg_payload)


@app.on_event("startup")
async def on_startup():
    global http_client
    http_client = httpx.AsyncClient()
    if WEBHOOK_URL:
        res = await tg_post("setWebhook", {"url": f"{WEBHOOK_URL}/webhook"})
        logger.info(f"Webhook set: {res}")


@app.on_event("shutdown")
async def on_shutdown():
    if http_client:
        await http_client.aclose()


@app.get("/")
async def health():
    return {"status": "ok", "bot": "fluksa"}


@app.post("/webhook")
async def telegram_webhook(request: Request):
    update = await request.json()
    uid = update.get("update_id")
    if uid in processed_updates:
        return {"ok": True}
    if uid is not None:
        processed_updates.append(uid)

    msg = update.get("message")
    if not msg or msg.get("from", {}).get("is_bot"):
        return {"ok": True}

    chat_id = msg["chat"]["id"]
    if (msg.get("text") or "").strip() == "/reset":
        chat_histories[chat_id].clear()
        await tg_post("sendMessage", {"chat_id": chat_id, "text": "всё забыл, погнали заново"})
        return {"ok": True}

    parts = await extract_message_parts(msg)
    if not parts:
        return {"ok": True}

    pending_buffers[chat_id].append({"message_id": msg["message_id"], "parts": parts})
    old_task = pending_tasks.get(chat_id)
    if old_task and not old_task.done():
        old_task.cancel()
    pending_tasks[chat_id] = asyncio.create_task(flush_chat_buffer(chat_id))
    return {"ok": True}