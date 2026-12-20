"""Optional Gemini AI report-risk moderation for group text and images.

The guard is disabled by default. It fails open when Gemini is unavailable,
and only deletes a message when the model returns a clear violation with
confidence >= 0.93. Video/audio are not analyzed by this module.
"""
import asyncio
import base64
import hashlib
import json
import os
import time
import urllib.error
import urllib.request

from database import connect
from telegram.error import TelegramError
from telegram.ext import ApplicationHandlerStop

from moderation_actions import send_violation_panel

OWNER_ID = int(os.getenv("OWNER_ID", "7974865879") or 7974865879)
MODEL = os.getenv("GEMINI_MODERATION_MODEL", "gemini-2.5-flash").strip()
CONFIDENCE_THRESHOLD = 0.93
MAX_IMAGE_BYTES = 8 * 1024 * 1024
_CACHE = {}
_CACHE_TTL = 600


def init_report_guard_db():
    with connect() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS report_guard_settings (
            chat_id BIGINT PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 0,
            updated_at DOUBLE PRECISION NOT NULL DEFAULT 0
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_report_guard_enabled ON report_guard_settings(enabled)")


def _is_group(chat):
    return bool(chat and chat.type in ("group", "supergroup"))


def _settings(chat_id):
    with connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO report_guard_settings(chat_id,enabled,updated_at) VALUES(?,0,0)",
            (chat_id,),
        )
        row = conn.execute(
            "SELECT enabled FROM report_guard_settings WHERE chat_id=?",
            (chat_id,),
        ).fetchone()
    return bool(row and row["enabled"])


async def report_guard_command(update, context):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not _is_group(chat) or not user:
        if msg:
            await msg.reply_text("ဒီ command ကို Group ထဲမှာ အသုံးပြုပါ။")
        return

    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
        is_admin = member.status in ("administrator", "creator")
    except TelegramError:
        is_admin = False
    if user.id != OWNER_ID and not is_admin:
        await msg.reply_text("Group Admin များသာ Report Guard ပြင်ဆင်နိုင်ပါတယ်။")
        return

    mode = (context.args[0].lower() if context.args else "status")
    if mode not in ("on", "off", "status"):
        await msg.reply_text("အသုံးပြုပုံ: /reportguard on | off | status")
        return

    if mode == "on":
        if not os.getenv("GEMINI_API_KEY", "").strip():
            await msg.reply_text(
                "❌ GEMINI_API_KEY မရှိသေးပါ။ Hosting Environment Variables ထဲမှာ "
                "GEMINI_API_KEY ထည့်ပြီးမှ /reportguard on လုပ်ပါ။"
            )
            return
        with connect() as conn:
            conn.execute(
                """INSERT INTO report_guard_settings(chat_id,enabled,updated_at) VALUES(?,1,?)
                ON CONFLICT(chat_id) DO UPDATE SET enabled=1,updated_at=excluded.updated_at""",
                (chat.id, time.time()),
            )
        await msg.reply_text(
            "🛡️ Gemini AI Report Guard ဖွင့်ပြီးပါပြီ။\n"
            "စာသားနှင့် ပုံများကို စစ်ဆေးမည်။ Confidence 93% နှင့်အထက် "
            "ပြင်းထန်သော ချိုးဖောက်မှုကိုသာ အလိုအလျောက်ဖျက်မည်။"
        )
        return

    if mode == "off":
        with connect() as conn:
            conn.execute(
                """INSERT INTO report_guard_settings(chat_id,enabled,updated_at) VALUES(?,0,?)
                ON CONFLICT(chat_id) DO UPDATE SET enabled=0,updated_at=excluded.updated_at""",
                (chat.id, time.time()),
            )
        await msg.reply_text("⏸️ Gemini AI Report Guard ပိတ်ပြီးပါပြီ။")
        return

    enabled = _settings(chat.id)
    api_ready = bool(os.getenv("GEMINI_API_KEY", "").strip())
    await msg.reply_text(
        "🛡️ <b>GEMINI REPORT GUARD</b>\n"
        f"အခြေအနေ: {'ဖွင့်ထားသည်' if enabled else 'ပိတ်ထားသည်'}\n"
        f"Gemini API Key: {'ရှိသည်' if api_ready else 'မရှိသေးပါ'}\n"
        "စစ်ဆေးနိုင်မှု: စာသား + ပုံ\n"
        "မစစ်ဆေးနိုင်သေးမှု: Video / Audio\n"
        "Auto-delete Threshold: 93%\n"
        "API Error ဖြစ်လျှင်: မဖျက်ဘဲ ကျော်သွားမည်",
        parse_mode="HTML",
    )


def _image_part(message, bot):
    """Download one supported image; return (mime_type, base64) or None."""
    return None


async def _get_image_data(message, bot):
    media = None
    mime = None
    if message.photo:
        media = message.photo[-1]
        mime = "image/jpeg"
    elif message.document and (message.document.mime_type or "").startswith("image/"):
        media = message.document
        mime = message.document.mime_type
    if not media:
        return None
    try:
        tg_file = await bot.get_file(media.file_id)
        raw = await tg_file.download_as_bytearray()
        if not raw or len(raw) > MAX_IMAGE_BYTES:
            return None
        return {"mime_type": mime, "data": base64.b64encode(bytes(raw)).decode("ascii")}
    except (TelegramError, OSError, ValueError):
        return None


def _gemini_request(prompt, image_data, api_key):
    parts = [{"text": prompt}]
    if image_data:
        parts.append({
            "inline_data": {
                "mime_type": image_data["mime_type"],
                "data": image_data["data"],
            }
        })
    payload = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
            "responseSchema": {
                "type": "OBJECT",
                "properties": {
                    "violation": {"type": "BOOLEAN"},
                    "category": {"type": "STRING"},
                    "confidence": {"type": "NUMBER"},
                    "reason": {"type": "STRING"},
                },
                "required": ["violation", "category", "confidence", "reason"],
            },
        },
    }
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        + MODEL
        + ":generateContent?key="
        + api_key
    )
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=12) as response:
        data = json.loads(response.read().decode("utf-8"))
    candidates = data.get("candidates") or []
    parts_out = (candidates[0].get("content", {}).get("parts") or []) if candidates else []
    text_out = next((part.get("text") for part in parts_out if part.get("text")), "")
    if not text_out:
        raise ValueError("Gemini returned no moderation result")
    result = json.loads(text_out)
    confidence = float(result.get("confidence", 0))
    return {
        "violation": result.get("violation") is True,
        "category": str(result.get("category", "unknown"))[:60],
        "confidence": max(0.0, min(1.0, confidence)),
        "reason": str(result.get("reason", "AI moderation"))[:220],
    }


async def _classify(text_value, image_data):
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None

    prompt = (
        "You are a conservative Telegram group safety moderator. Assess only the supplied "
        "message text and/or image for clear, serious policy-risk content that could "
        "reasonably expose a public group to reports. Flag only direct, unambiguous "
        "scams/phishing, malicious spam, credible threats or targeted harassment, "
        "hate/dehumanization, explicit sexual exploitation or non-consensual sexual "
        "content, or graphic real-world violence. Do NOT flag ordinary profanity, "
        "political or religious discussion, news reporting, education, counterspeech, "
        "quotations condemning harmful content, harmless anime/fiction, or ambiguous "
        "content. If context is unclear, set violation=false and lower confidence. "
        "Do not infer intent from identity or group-admin status. Return JSON only with "
        "violation (boolean), category (short string), confidence (0 to 1), and reason "
        "(brief explanation). Be especially conservative because a positive result "
        "causes automatic deletion.\n\nMESSAGE:\n"
        + (text_value[:7000] if text_value else "[No caption or text]")
    )
    return await asyncio.to_thread(_gemini_request, prompt, image_data, api_key)


async def report_guard_message(update, context):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if (
        not msg or not _is_group(chat) or not user or user.is_bot
        or user.id == OWNER_ID or not _settings(chat.id)
    ):
        return

    text_value = msg.text or msg.caption or ""
    image_data = await _get_image_data(msg, context.bot)
    # Do not pretend that unsupported media has been analyzed.
    if not text_value and not image_data:
        return

    digest = hashlib.sha256(
        (text_value + "|" + (image_data["data"][:256] if image_data else "")).encode("utf-8")
    ).hexdigest()
    now = time.time()
    cached = _CACHE.get(digest)
    if cached and now - cached[0] <= _CACHE_TTL:
        result = cached[1]
    else:
        try:
            result = await asyncio.wait_for(_classify(text_value, image_data), timeout=15)
        except (asyncio.TimeoutError, urllib.error.URLError, urllib.error.HTTPError,
                TimeoutError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            return
        except Exception:
            # Fail open on unexpected API/network/model errors; never delete on uncertainty.
            return
        if result is None:
            return
        _CACHE[digest] = (now, result)
        if len(_CACHE) > 1000:
            cutoff = now - _CACHE_TTL
            for key in list(_CACHE):
                if _CACHE[key][0] < cutoff:
                    _CACHE.pop(key, None)

    if not result["violation"] or result["confidence"] < CONFIDENCE_THRESHOLD:
        return

    reason = f"Gemini AI: {result['category']} ({result['confidence']:.0%}) — {result['reason']}"
    try:
        await msg.delete()
    except TelegramError:
        return

    try:
        from security_audit import log_security_event
        log_security_event(
            chat.id, "ai_report_risk_deleted", reason, user.id, user.id
        )
    except Exception:
        pass
    try:
        await send_violation_panel(context.bot, chat.id, user, reason)
    except Exception:
        pass
    raise ApplicationHandlerStop
