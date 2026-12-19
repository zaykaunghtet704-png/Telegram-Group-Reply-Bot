"""API-key-free anime character finder for Telegram group images.

Uses the public PixAI Tagger Gradio Space to identify character and series tags.
No Gemini key, local GPU, database, or existing game/security changes required.
"""
import asyncio
import json
import logging
import os
import tempfile
import threading
from io import BytesIO

from PIL import Image
from gradio_client import Client, handle_file
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, CopyTextButton
from telegram.ext import ContextTypes

logger = logging.getLogger(__name__)

SPACE_ID = os.getenv("CHARACTER_FINDER_SPACE", "pixai-labs/pixai-tagger-demo").strip()
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MIN_CHARACTER_SCORE = 0.80
CHARACTER_THRESHOLD = 0.75
AI_SEMAPHORE = asyncio.Semaphore(2)
_CLIENT = None
_CLIENT_LOCK = threading.Lock()
_RESULT_CACHE = {}
_CACHE_LOCK = threading.Lock()
MAX_CACHE_ITEMS = 300


def _get_client():
    global _CLIENT
    if _CLIENT is None:
        with _CLIENT_LOCK:
            if _CLIENT is None:
                _CLIENT = Client(SPACE_ID, verbose=False)
    return _CLIENT


def _clean_tag(value: str) -> str:
    value = str(value or "").strip()
    # Danbooru character tags often append the franchise in parentheses.
    if "_(" in value and value.endswith(")"):
        value = value.split("_(", 1)[0]
    value = value.replace("_", " ").replace("-", " ").strip()
    return " ".join(word[:1].upper() + word[1:] for word in value.split())


def _run_tagger(image_bytes: bytes) -> dict:
    # Normalize Telegram photo/document formats to a compact JPEG for Gradio.
    with Image.open(BytesIO(image_bytes)) as source:
        source = source.convert("RGB")
        source.thumbnail((1280, 1280))
        with tempfile.NamedTemporaryFile(suffix=".jpg") as tmp:
            source.save(tmp, format="JPEG", quality=88, optimize=True)
            tmp.flush()
            result = _get_client().predict(
                None,
                handle_file(tmp.name),
                "",
                0.30,
                CHARACTER_THRESHOLD,
                "threshold",
                25,
                10,
                True,
                True,
                api_name="/predict_image",
            )

    if not isinstance(result, (list, tuple)) or len(result) < 6:
        raise ValueError("Unexpected tagger response")
    raw = result[5]
    if isinstance(raw, str):
        raw = json.loads(raw)
    if not isinstance(raw, dict):
        raise ValueError("Tagger did not return structured results")

    scores = raw.get("character_scores") or {}
    if not isinstance(scores, dict):
        scores = {}
    candidates = []
    for tag, score in scores.items():
        try:
            score = float(score)
        except (TypeError, ValueError):
            continue
        if score >= MIN_CHARACTER_SCORE:
            candidates.append((str(tag), max(0.0, min(1.0, score))))
    candidates.sort(key=lambda item: item[1], reverse=True)

    # If the Space omits score metadata, do not guess a character name.
    if not candidates:
        return {"character": "", "anime": "", "score": 0.0, "alternatives": []}

    ips = raw.get("ip") or raw.get("copyright") or raw.get("series") or []
    if isinstance(ips, str):
        ips = [ips]
    anime = _clean_tag(ips[0]) if ips else ""

    return {
        "character": _clean_tag(candidates[0][0]),
        "anime": anime,
        "score": candidates[0][1],
        "alternatives": [
            (_clean_tag(tag), score) for tag, score in candidates[1:4]
        ],
    }


async def automatic_character_finder(update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    chat = update.effective_chat
    if not message or not chat or chat.type not in ("group", "supergroup"):
        return

    media = None
    if message.photo:
        media = message.photo[-1]
    elif message.document and (message.document.mime_type or "").startswith("image/"):
        media = message.document
    if not media:
        return

    if media.file_size and media.file_size > MAX_IMAGE_BYTES:
        return

    cache_key = getattr(media, "file_unique_id", None)
    if cache_key:
        with _CACHE_LOCK:
            cached = _RESULT_CACHE.get(cache_key)
        if cached:
            await _send_result(message, cached)
            return

    try:
        telegram_file = await context.bot.get_file(media.file_id)
        image_bytes = bytes(await telegram_file.download_as_bytearray())
        if not image_bytes or len(image_bytes) > MAX_IMAGE_BYTES:
            return

        async with AI_SEMAPHORE:
            result = await asyncio.wait_for(
                asyncio.to_thread(_run_tagger, image_bytes),
                timeout=55,
            )

        if not result.get("character"):
            return

        if cache_key:
            with _CACHE_LOCK:
                if len(_RESULT_CACHE) >= MAX_CACHE_ITEMS:
                    _RESULT_CACHE.pop(next(iter(_RESULT_CACHE)))
                _RESULT_CACHE[cache_key] = result

        await _send_result(message, result)

    except asyncio.TimeoutError:
        logger.warning("Character tagger timed out in chat %s", chat.id)
    except Exception as exc:
        logger.warning("Character tagger failed in chat %s: %s", chat.id, exc)


async def _send_result(message, result: dict):
    name = result["character"]
    anime = result.get("anime") or ""
    score = float(result.get("score", 0.0))
    alternatives = result.get("alternatives") or []

    lines = [
        "🔎 Anime Character Finder",
        f"🎭 Character: {name}",
    ]
    if anime:
        lines.append(f"📺 Anime: {anime}")
    lines.append(f"🎯 Match score: {score * 100:.0f}%")
    if alternatives:
        lines.append(
            "🔁 Other matches: "
            + " / ".join(f"{tag} ({value * 100:.0f}%)" for tag, value in alternatives)
        )
    lines.append("\n_Result from an anime image tagger. Please verify uncertain matches._")

    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("📋 Copy Name", copy_text=CopyTextButton(text=name))
    ]])
    await message.reply_text(
        "\n".join(lines),
        reply_markup=keyboard,
        disable_web_page_preview=True,
    )
