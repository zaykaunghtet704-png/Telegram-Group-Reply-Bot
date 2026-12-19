"""Automatic anime-character recognition for group photos.

Uses the Gemini vision API when GEMINI_API_KEY is configured.
No database tables or existing game/security data are modified.
"""
import asyncio
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, CopyTextButton
from telegram.ext import ContextTypes

logger = logging.getLogger(__name__)

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("CHARACTER_AI_MODEL", "gemini-2.5-flash").strip()
MAX_IMAGE_BYTES = 10 * 1024 * 1024
CHAT_COOLDOWN_SECONDS = 5
_last_check = {}


def _gemini_request(image_bytes: bytes, mime_type: str) -> dict:
    endpoint = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        + urllib.parse.quote(GEMINI_MODEL, safe="-._")
        + ":generateContent?key="
        + urllib.parse.quote(GEMINI_API_KEY, safe="")
    )
    prompt = (
        "Identify the anime, manga, or animation character in this image. "
        "Do not guess if the image is not a recognizable fictional character. "
        "Return ONLY valid JSON with keys: is_character (boolean), "
        "character_name (string), anime_title (string), confidence (number 0 to 1), "
        "alternatives (array of at most 3 strings), note (short string). "
        "Use the best-known English/Romanized character name. "
        "If uncertain, lower confidence and include plausible alternatives. "
        "If no character is identifiable, set is_character false."
    )
    import base64
    payload = {
        "contents": [{
            "parts": [
                {"text": prompt},
                {"inline_data": {
                    "mime_type": mime_type,
                    "data": base64.b64encode(image_bytes).decode("ascii"),
                }},
            ]
        }],
        "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
    }
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=35) as response:
        data = json.loads(response.read().decode("utf-8"))
    text = data["candidates"][0]["content"]["parts"][0]["text"]
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        raise ValueError("AI response did not contain JSON")
    return json.loads(match.group(0))


async def automatic_character_finder(update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    chat = update.effective_chat
    if not message or not chat or chat.type not in ("group", "supergroup"):
        return
    if not message.photo:
        return
    if not GEMINI_API_KEY:
        logger.warning("Character finder skipped: GEMINI_API_KEY is not configured")
        return

    now = time.monotonic()
    last = _last_check.get(chat.id, 0)
    if now - last < CHAT_COOLDOWN_SECONDS:
        return
    _last_check[chat.id] = now

    status = None
    try:
        photo = message.photo[-1]
        if photo.file_size and photo.file_size > MAX_IMAGE_BYTES:
            return
        telegram_file = await context.bot.get_file(photo.file_id)
        image_bytes = bytes(await telegram_file.download_as_bytearray())
        if len(image_bytes) > MAX_IMAGE_BYTES:
            return
        result = await asyncio.to_thread(_gemini_request, image_bytes, "image/jpeg")
        if not result.get("is_character"):
            return

        name = str(result.get("character_name", "")).strip()
        if not name:
            return
        anime = str(result.get("anime_title", "")).strip()
        confidence = max(0.0, min(1.0, float(result.get("confidence", 0))))
        alternatives = result.get("alternatives") or []
        alternatives = [str(x).strip() for x in alternatives if str(x).strip()][:3]

        lines = ["🔎 **Character Finder**", f"🎭 **Name:** {name}"]
        if anime:
            lines.append(f"📺 **Anime:** {anime}")
        lines.append(f"🎯 **Confidence:** {confidence * 100:.0f}%")
        if alternatives and confidence < 0.85:
            lines.append("🔁 **Possible alternatives:** " + " / ".join(alternatives))
        note = str(result.get("note", "")).strip()
        if note:
            lines.append(f"ℹ️ {note[:180]}")
        lines.append("\n_AI result — verify if accuracy is important._")

        markup = InlineKeyboardMarkup([[
            InlineKeyboardButton("📋 Copy Name", copy_text=CopyTextButton(text=name))
        ]])
        await message.reply_text(
            "\n".join(lines),
            parse_mode="Markdown",
            reply_markup=markup,
            disable_web_page_preview=True,
        )
    except Exception as exc:
        logger.warning("Automatic character recognition failed in chat %s: %s", chat.id, exc)
        # Keep group chat quiet; failures are recorded in the service log.
    finally:
        # Prevent unbounded growth in long-running bot processes.
        if len(_last_check) > 5000:
            _last_check.clear()
