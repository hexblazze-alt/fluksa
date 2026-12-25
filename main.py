import os
import logging
from collections import defaultdict, deque
import aiohttp
from aiohttp import web

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("fluksa")

BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"].strip()
SYSTEM_PROMPT = os.environ.get(
    "SYSTEM_PROMPT",
    "ты — флюкса. общительный, слегка хаотичный, ироничный парень."
)
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip()

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
GEMINI_URL = (
    f"https://generativelanguage.googleapis.com/v1beta/models/"
    f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
)

HISTORY: dict[tuple[str, int], deque[dict]] = defaultdict(lambda: deque(maxlen=12))


async def tg_call(session: aiohttp.ClientSession, method: str, payload: dict):
    async with session.post(f"{TG_API}/{method}", json=payload) as resp:
        data = await resp.json()
        if not data.get("ok"):
            logger.error("TG %s error: %s", method, data)
        return data


async def ask_gemini(session: aiohttp.ClientSession, key: tuple[str, int], user_text: str) -> str:
    history = HISTORY[key]
    history.append({"role": "user", "parts": [{"text": user_text}]})

    payload = {
        "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": list(history),
        "generationConfig": {
            "temperature": 0.95,
            "maxOutputTokens": 400,
        },
    }

    async with session.post(GEMINI_URL, json=payload) as resp:
        data = await resp.json()

    try:
        reply = data["candidates"][0]["content"]["parts"][0]["text"].strip()
    except Exception:
        logger.error("Gemini error: %s", data)
        return "чёт меня щас заглючило, повтори"

    history.append({"role": "model", "parts": [{"text": reply}]})
    return reply


async def handle_webhook(request: web.Request):
    update = await request.json()
    logger.info("Update keys: %s", list(update.keys()))

    if "business_connection" in update:
        bc = update["business_connection"]
        logger.info(
            "Business connection %s: enabled=%s",
            bc.get("id"),
            bc.get("is_enabled"),
        )
        return web.Response(text="ok")

    msg = update.get("business_message")
    if not msg:
        return web.Response(text="ok")

    conn_id = msg.get("business_connection_id")
    chat = msg.get("chat", {})
    chat_id = chat.get("id")
    text = msg.get("text")

    sender_id = (msg.get("from") or {}).get("id")
    bot_id = int(BOT_TOKEN.split(":")[0])
    if not conn_id or not chat_id or not text or sender_id == bot_id:
        return web.Response(text="ok")

    session: aiohttp.ClientSession = request.app["session"]
    key = (conn_id, chat_id)

    await tg_call(session, "sendChatAction", {
        "business_connection_id": conn_id,
        "chat_id": chat_id,
        "action": "typing",
    })

    reply = await ask_gemini(session, key, text)

    parts = [p.strip() for p in reply.splitlines() if p.strip()][:4]
    for i, part in enumerate(parts):
        if i > 0:
            await asyncio.sleep(0.8)
        await tg_call(session, "sendMessage", {
            "business_connection_id": conn_id,
            "chat_id": chat_id,
            "text": part,
        })


    return web.Response(text="ok")


async def health(request: web.Request):
    return web.Response(text="alive")


async def on_startup(app: web.Application):
    app["session"] = aiohttp.ClientSession()
    public_url = os.environ.get("PUBLIC_URL", "").strip().rstrip("/")
    if public_url:
        webhook_url = f"{public_url}/webhook"
        async with app["session"].post(
            f"{TG_API}/setWebhook",
            json={
                "url": webhook_url,
                "allowed_updates": ["business_connection", "business_message"],
            },
        ) as resp:
            logger.info("setWebhook -> %s", await resp.json())


async def on_cleanup(app: web.Application):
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
