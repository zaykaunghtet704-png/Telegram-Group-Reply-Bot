"""Phase 2 group protection: granular media locks and join-raid alerts.

Raid response is alert-only by design. No member is automatically banned.
"""
import time

from database import connect
from telegram import ChatPermissions
from telegram.error import TelegramError
from telegram.ext import ApplicationHandlerStop

MEDIA_TYPES = {
    "photo": ("photo", "ဓာတ်ပုံ"),
    "video": ("video", "ဗီဒီယို"),
    "sticker": ("sticker", "Sticker"),
    "gif": ("animation", "GIF"),
    "voice": ("voice", "Voice"),
    "audio": ("audio", "Audio"),
    "document": ("document", "Document"),
    "video_note": ("video_note", "Video Note"),
}


def init_advanced_security():
    with connect() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS group_media_locks (
            chat_id BIGINT NOT NULL,
            media_type TEXT NOT NULL,
            locked INTEGER NOT NULL DEFAULT 0,
            updated_by BIGINT NOT NULL DEFAULT 0,
            updated_at DOUBLE PRECISION NOT NULL,
            PRIMARY KEY(chat_id, media_type)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS join_raid_events (
            id BIGSERIAL PRIMARY KEY,
            chat_id BIGINT NOT NULL,
            user_id BIGINT NOT NULL,
            joined_at DOUBLE PRECISION NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS join_raid_config (
            chat_id BIGINT PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 1,
            threshold INTEGER NOT NULL DEFAULT 8,
            window_seconds INTEGER NOT NULL DEFAULT 60,
            last_alert DOUBLE PRECISION NOT NULL DEFAULT 0
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_join_raid_window ON join_raid_events(chat_id, joined_at)")


def _admin(member):
    return member.status in ("administrator", "creator")


async def _require_admin(update, context):
    chat, user, msg = update.effective_chat, update.effective_user, update.effective_message
    if not chat or chat.type not in ("group", "supergroup") or not user:
        if msg:
            await msg.reply_text("ဒီ command ကို Group ထဲမှာ သုံးပါ။")
        return False
    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
    except TelegramError:
        await msg.reply_text("Admin အခွင့်အရေး စစ်ဆေးမရပါ။")
        return False
    if not _admin(member):
        await msg.reply_text("Group Admin များသာ အသုံးပြုနိုင်ပါတယ်။")
        return False
    return True


def get_media_locks(chat_id):
    with connect() as conn:
        rows = conn.execute(
            "SELECT media_type, locked FROM group_media_locks WHERE chat_id=?",
            (chat_id,),
        ).fetchall()
    return {row["media_type"]: bool(row["locked"]) for row in rows}


async def media_lock_command(update, context):
    if not await _require_admin(update, context):
        return
    msg, chat = update.effective_message, update.effective_chat
    if len(context.args) != 2:
        await msg.reply_text(
            "အသုံးပြုပုံ: /medialock photo|video|sticker|gif|voice|audio|document|video_note on|off"
        )
        return
    kind, mode = context.args[0].lower(), context.args[1].lower()
    if kind not in MEDIA_TYPES or mode not in ("on", "off"):
        await msg.reply_text("Media အမျိုးအစား သို့မဟုတ် on/off မမှန်ပါ။")
        return
    locked = int(mode == "on")
    with connect() as conn:
        conn.execute(
            """INSERT INTO group_media_locks(chat_id,media_type,locked,updated_by,updated_at)
            VALUES(?,?,?,?,?) ON CONFLICT(chat_id,media_type) DO UPDATE SET
            locked=excluded.locked, updated_by=excluded.updated_by, updated_at=excluded.updated_at""",
            (chat.id, kind, locked, update.effective_user.id, time.time()),
        )
    from security_audit import log_security_event
    log_security_event(
        chat.id, "media_lock_changed",
        f"{kind} {'locked' if locked else 'unlocked'}",
        update.effective_user.id, 0,
    )
    label = MEDIA_TYPES[kind][1]
    await msg.reply_text(("🔒 " if locked else "🔓 ") + label + (" ပိတ်ထားပါပြီ။" if locked else " ပြန်ဖွင့်ပြီးပါပြီ။"))


async def media_locks_command(update, context):
    if not await _require_admin(update, context):
        return
    locks = get_media_locks(update.effective_chat.id)
    lines = ["🛡️ MEDIA LOCK STATUS"]
    for key, (_, label) in MEDIA_TYPES.items():
        lines.append(f"{'🔒' if locks.get(key) else '🔓'} {label}: {'LOCK' if locks.get(key) else 'UNLOCK'}")
    lines.append("\nပြင်ရန်: /medialock photo on")
    await update.effective_message.reply_text("\n".join(lines))


def _message_media_type(message):
    for kind, attr in (
        ("photo", "photo"), ("video", "video"), ("sticker", "sticker"),
        ("gif", "animation"), ("voice", "voice"), ("audio", "audio"),
        ("document", "document"), ("video_note", "video_note"),
    ):
        if getattr(message, attr, None):
            return kind
    return None


async def enforce_media_lock(update, context, owner_id=0):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or chat.type not in ("group", "supergroup") or not user or user.is_bot:
        return
    if owner_id and user.id == owner_id:
        return
    kind = _message_media_type(msg)
    if not kind or not get_media_locks(chat.id).get(kind):
        return
    # Media locks also apply to group admins; only the bot owner is exempt.
    try:
        await context.bot.get_chat_member(chat.id, user.id)
    except TelegramError:
        return
    try:
        await msg.delete()
    except TelegramError:
        return
    await context.bot.send_message(
        chat.id,
        f"🔒 {MEDIA_TYPES[kind][1]} ပို့ခြင်းကို Admin က ပိတ်ထားပါတယ်။\n"
        f"👤 {user.mention_html()}",
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    raise ApplicationHandlerStop


async def track_join_raid(bot, chat, members):
    """Count joins in a rolling window and alert once per window; never auto-ban."""
    if not chat or chat.type not in ("group", "supergroup"):
        return
    now = time.time()
    fresh = [member for member in members if member and not member.is_bot]
    if not fresh:
        return
    with connect() as conn:
        conn.execute("INSERT OR IGNORE INTO join_raid_config(chat_id) VALUES(?)", (chat.id,))
        cfg = conn.execute("SELECT * FROM join_raid_config WHERE chat_id=?", (chat.id,)).fetchone()
        if not cfg["enabled"]:
            return
        for member in fresh:
            conn.execute(
                "INSERT INTO join_raid_events(chat_id,user_id,joined_at) VALUES(?,?,?)",
                (chat.id, member.id, now),
            )
        conn.execute(
            "DELETE FROM join_raid_events WHERE chat_id=? AND joined_at<?",
            (chat.id, now - int(cfg["window_seconds"]) * 2),
        )
        count = conn.execute(
            "SELECT COUNT(*) n FROM join_raid_events WHERE chat_id=? AND joined_at>=?",
            (chat.id, now - int(cfg["window_seconds"])),
        ).fetchone()["n"]
        if count < int(cfg["threshold"]) or now - float(cfg["last_alert"]) < int(cfg["window_seconds"]):
            return
        conn.execute("UPDATE join_raid_config SET last_alert=? WHERE chat_id=?", (now, chat.id))
    from security_audit import log_security_event
    log_security_event(
        chat.id, "anti_raid_alert",
        f"{count} joins in {int(cfg['window_seconds'])} seconds",
        0, 0,
    )
    try:
        await bot.send_message(
            chat.id,
            "🚨 <b>မြအေး • ANTI-RAID ALERT</b>\n"
            f"လွန်ခဲ့သော {int(cfg['window_seconds'])} စက္ကန့်အတွင်း Member အသစ် {count} ဦး ဝင်လာပါတယ်။\n"
            "🛡️ လုံခြုံရေးသတိပေးချက်သာ ဖြစ်ပြီး အလိုအလျောက် Ban မလုပ်ထားပါ။\n"
            "Admin များက Member စာရင်းကို စစ်ဆေးပါ။",
            parse_mode="HTML",
        )
    except TelegramError:
        pass


async def raid_guard_command(update, context):
    if not await _require_admin(update, context):
        return
    msg, chat = update.effective_message, update.effective_chat
    if not context.args or context.args[0].lower() == "status":
        with connect() as conn:
            conn.execute("INSERT OR IGNORE INTO join_raid_config(chat_id) VALUES(?)", (chat.id,))
            cfg = conn.execute("SELECT * FROM join_raid_config WHERE chat_id=?", (chat.id,)).fetchone()
        await msg.reply_text(
            "🚨 ANTI-RAID SETTINGS\n"
            f"Status: {'ON' if cfg['enabled'] else 'OFF'}\n"
            f"Threshold: {cfg['threshold']} joins / {cfg['window_seconds']} sec\n"
            "ပြင်ရန်: /raidguard on|off သို့မဟုတ် /raidguard 8 60"
        )
        return
    args = [x.lower() for x in context.args]
    if args[0] in ("on", "off") and len(args) == 1:
        with connect() as conn:
            conn.execute(
                "INSERT INTO join_raid_config(chat_id,enabled) VALUES(?,?) "
                "ON CONFLICT(chat_id) DO UPDATE SET enabled=excluded.enabled",
                (chat.id, int(args[0] == "on")),
            )
        await msg.reply_text("🚨 Anti-Raid " + ("ဖွင့်ပြီးပါပြီ။" if args[0] == "on" else "ပိတ်ပြီးပါပြီ။"))
        return
    if len(args) == 2 and all(x.isdigit() for x in args):
        threshold, window = map(int, args)
        if not 3 <= threshold <= 100 or not 10 <= window <= 600:
            await msg.reply_text("Threshold 3-100၊ Window 10-600 စက္ကန့် သတ်မှတ်ပါ။")
            return
        with connect() as conn:
            conn.execute(
                """INSERT INTO join_raid_config(chat_id,threshold,window_seconds)
                VALUES(?,?,?) ON CONFLICT(chat_id) DO UPDATE SET
                threshold=excluded.threshold,window_seconds=excluded.window_seconds""",
                (chat.id, threshold, window),
            )
        await msg.reply_text(f"✅ Anti-Raid သတ်မှတ်ပြီးပါပြီ: {threshold} ဦး / {window} စက္ကန့်။")
        return
    await msg.reply_text("အသုံးပြုပုံ: /raidguard on|off | /raidguard 8 60 | /raidguard status")
