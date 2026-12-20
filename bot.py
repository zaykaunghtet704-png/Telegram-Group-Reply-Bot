import hashlib
import asyncio
from io import BytesIO
import logging
import os
import socket
import subprocess
import random
import re
import time
import httpx
from collections import defaultdict, deque
from pathlib import Path
from database import connect as db, DB_PATH, migrate_sqlite_once, export_database_json

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo, ChatPermissions
from telegram.error import TelegramError, RetryAfter, Forbidden
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ContextTypes, ChatMemberHandler, filters, ApplicationHandlerStop, TypeHandler,
)
from security import init_security_db, get_security, set_security, moderate_message, monitor_member_change, owner_raid_decision, add_blocked_word, list_blocked_words, delete_blocked_word, add_allowed_domain, list_allowed_domains, delete_allowed_domain, init_forward_lock_db, forward_lock_command, enforce_forward_lock, init_service_message_db, service_message_command, enforce_service_message_cleanup
from moderation import init_moderation_db, get_settings as get_moderation_settings, set_setting as set_moderation_setting, moderate_content, manual_warn, show_warnings, reset_warnings
from moderation_actions import init_action_db, moderation_action_callback
from advanced_security import (init_advanced_security, media_lock_command, media_locks_command, enforce_media_lock, track_join_raid, raid_guard_command)
from member_verification import (init_member_verification, verification_command, verification_timeout_command, verify_new_member, verification_callback, expire_verification_challenges)
from security_audit import (init_security_audit, security_logs_command, security_health_command, verification_pending_command, verification_admin_callback)
from report_abuse import init_report_abuse, report_risk_command
from report_guard import init_report_guard_db, report_guard_command, report_guard_message
from protection_suite import (init_protection_suite, protection_command, member_access_command, content_lock_command, enforce_content_locks, enforce_protection, enforce_edit_guard, emergency_command)
from group_features import init_group_features, set_rules_command, rules_command, lock_command, unlock_command
from owner_control import (init_owner_control, owner_command, owner_callback,
                           get_user_restrictions, owner_ban_command, owner_unban_command)
from relationship import init_relationship, relationship_handlers
from member_features import (
    init_member_features, track_member_activity, id_command, profile_command,
    afk_command, check_afk_mention, note_command, notes_command,
    delnote_command, report_command, reports_command, close_report_command,
)
from learning import (
    init_learning_db, get_learning_settings, set_learning_setting,
    record_conversation, find_learned_reply, list_learned,
    delete_learned, clear_pending,
)
from coin_codes import (init_coin_codes, create_coin_code, redeem_coin_code, revoke_coin_code, coin_code_stats)
from rpg import (init_rpg, rpg_profile, missions_command, mission_claim_command, achievements_command, shop_command, buy_command, inventory_command, equip_command, rpg_daily_command, adventure_command, rpg_top_command)
from rpg_expansion import (init_rpg_expansion, guild_create_command, guild_join_command, guild_leave_command, guild_command, guild_top_command, gear_command, gear_buy_command, gear_equip_command, world_boss_command, world_boss_attack_command)
from rpg_ui import rpg_menu_callback
from rpg_ultimate import (init_rpg_ultimate, rpg_ultimate_callback, ultimate_menu_command, dungeon_command, summon_command, heroes_command, treasure_command)
from games import (
    init_games, set_games_enabled, games_enabled, game_help, balance, rank, toprank, daily, topcoins,
    quiz, answer, fish, hunt, mines, mine_callback, pick_mine, cashout_mines, spin, duel, duel_accept, duel_decline,
    addcoins, takecoins,
)
from music import start_music, stop_music, music_handlers
from waifu_drop import init_waifu, waifu_handlers, waifu_tracker_handler
from character_finder import automatic_character_finder
from roast_mode import roast_command, stop_roast_command

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "7974865879") or 7974865879)
GAME_WEBAPP_URL = os.getenv("GAME_WEBAPP_URL", "").strip().rstrip("/")
if GAME_WEBAPP_URL and not GAME_WEBAPP_URL.startswith(("https://", "http://")):
    GAME_WEBAPP_URL = "https://" + GAME_WEBAPP_URL
BACKUP_INTERVAL_HOURS = max(1, int(os.getenv("BACKUP_INTERVAL_HOURS", "24")))

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("pro-reply-bot")
_POT_PROVIDER_PROCESS = None
FLOOD_TRACKER = defaultdict(deque)
GROUP_LAST_REPLY = defaultdict(float)
SMART_CHAT_LAST_REPLY = defaultdict(float)
SMART_USER_LAST_REPLY = defaultdict(float)


async def global_access_guard(update, context):
    """Apply Bot Owner bans and maintenance mode before normal handlers."""
    user = update.effective_user
    if not user or user.is_bot or (OWNER_ID and user.id == OWNER_ID):
        return

    maintenance, banned = get_user_restrictions(user.id)

    # A Bot-level ban always blocks the user, including game commands.
    if banned:
        notice = "🚫 သင့်အကောင့်ကို Bot အသုံးပြုခွင့် ပိတ်ထားပါတယ်။"
    elif maintenance:
        # Keep every group game command and interactive Minefield button usable
        # while unrelated bot features are in maintenance mode.
        query = update.callback_query
        if query and (query.data or "").startswith(("mine:", "rpg:", "rpgx:")):
            return
        msg = update.effective_message
        raw = (msg.text or "").strip() if msg else ""
        command = raw.split(maxsplit=1)[0].split("@", 1)[0].lower() if raw.startswith("/") else ""
        game_commands = {
            "/games", "/balance", "/rank", "/daily", "/topcoins", "/toprank",
            "/quiz", "/answer", "/fish", "/hunt", "/spin", "/mines",
            "/pick", "/cashout", "/duel", "/duelaccept", "/dueldecline", "/redeem",
            "/rpg", "/missions", "/missionclaim", "/achievements", "/shop", "/buy", "/inventory", "/equip", "/rpgdaily", "/adventure", "/rpgtop", "/guildcreate", "/guildjoin", "/guildleave", "/guild", "/guildtop", "/gear", "/gearbuy", "/gearequip", "/boss", "/bossattack", "/ultimate", "/dungeon", "/summon", "/heroes", "/treasure",
            "/game",
        }
        if command in game_commands:
            return
        parts = raw.split(maxsplit=1)
        if command == "/start" and len(parts) > 1 and parts[1].startswith("game_"):
            return
        notice = "🛠 Bot ကို Maintenance လုပ်နေပါတယ်။ ခဏနေမှ ပြန်စမ်းပါ။"
    else:
        return

    query = update.callback_query
    if query:
        await query.answer(notice, show_alert=True)
    else:
        msg = update.effective_message
        chat = update.effective_chat
        if msg and chat and (chat.type == "private" or (msg.text or "").startswith("/")):
            await msg.reply_text(notice)
    raise ApplicationHandlerStop


def init_db():
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS settings (
            chat_id INTEGER PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 1,
            chance INTEGER NOT NULL DEFAULT 100,
            cooldown INTEGER NOT NULL DEFAULT 3,
            match_mode TEXT NOT NULL DEFAULT 'contains',
            language TEXT NOT NULL DEFAULT 'both',
            group_cooldown INTEGER NOT NULL DEFAULT 0,
            flood_limit INTEGER NOT NULL DEFAULT 0,
            welcome_enabled INTEGER NOT NULL DEFAULT 1,
            goodbye_enabled INTEGER NOT NULL DEFAULT 0,
            welcome_text TEXT NOT NULL DEFAULT 'မင်္ဂလာပါ {name}။ Group မှ ကြိုဆိုပါတယ်။',
            goodbye_text TEXT NOT NULL DEFAULT '{name} Group မှ ထွက်ခွာသွားပါပြီ။'
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS replies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            keyword TEXT NOT NULL,
            response TEXT NOT NULL DEFAULT '',
            media_type TEXT NOT NULL DEFAULT 'text',
            file_id TEXT NOT NULL DEFAULT '',
            caption TEXT NOT NULL DEFAULT '',
            priority INTEGER NOT NULL DEFAULT 0,
            hits INTEGER NOT NULL DEFAULT 0,
            match_type TEXT NOT NULL DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 1,
            random_pool TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS usage (
            chat_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            last_reply REAL NOT NULL DEFAULT 0,
            PRIMARY KEY(chat_id, user_id)
        )""")
        for table, column, definition in [
            ("settings", "group_cooldown", "INTEGER NOT NULL DEFAULT 0"),
            ("settings", "flood_limit", "INTEGER NOT NULL DEFAULT 0"),
            ("settings", "welcome_enabled", "INTEGER NOT NULL DEFAULT 1"),
            ("settings", "goodbye_enabled", "INTEGER NOT NULL DEFAULT 0"),
            ("settings", "welcome_text", "TEXT NOT NULL DEFAULT 'မင်္ဂလာပါ {name}။ Group မှ ကြိုဆိုပါတယ်။'"),
            ("settings", "goodbye_text", "TEXT NOT NULL DEFAULT '{name} Group မှ ထွက်ခွာသွားပါပြီ။'"),
            ("replies", "priority", "INTEGER NOT NULL DEFAULT 0"),
            ("replies", "hits", "INTEGER NOT NULL DEFAULT 0"),
            ("replies", "match_type", "TEXT NOT NULL DEFAULT ''"),
            ("replies", "enabled", "INTEGER NOT NULL DEFAULT 1"),
            ("replies", "random_pool", "TEXT NOT NULL DEFAULT ''"),
        ]:
            columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            if column not in columns:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_replies_chat ON replies(chat_id)")
        conn.execute("""CREATE TABLE IF NOT EXISTS known_users (
            user_id INTEGER PRIMARY KEY, first_seen REAL NOT NULL,
            ads_enabled INTEGER NOT NULL DEFAULT 1
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS known_groups (
            chat_id INTEGER PRIMARY KEY, title TEXT NOT NULL DEFAULT '',
            first_seen REAL NOT NULL, active INTEGER NOT NULL DEFAULT 1
        )""")


def get_settings(chat_id):
    with db() as conn:
        conn.execute("INSERT OR IGNORE INTO settings(chat_id) VALUES(?)", (chat_id,))
        row = conn.execute("SELECT * FROM settings WHERE chat_id=?", (chat_id,)).fetchone()
        return dict(row)


def set_setting(chat_id, key, value):
    allowed = {"enabled", "chance", "cooldown", "match_mode", "language", "group_cooldown", "flood_limit", "welcome_enabled", "goodbye_enabled", "welcome_text", "goodbye_text"}
    if key not in allowed:
        raise ValueError("Invalid setting")
    with db() as conn:
        conn.execute("INSERT OR IGNORE INTO settings(chat_id) VALUES(?)", (chat_id,))
        conn.execute("UPDATE settings SET " + key + "=? WHERE chat_id=?", (value, chat_id))


def is_group(chat):
    return bool(chat and chat.type in ("group", "supergroup"))


async def is_admin(update, context):
    chat, user = update.effective_chat, update.effective_user
    if not chat or not user:
        return False
    if OWNER_ID and user.id == OWNER_ID:
        return True
    if not is_group(chat):
        return False
    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
        return member.status in ("administrator", "creator")
    except Exception:
        logger.exception("Admin check failed")
        return False


async def require_admin(update, context):
    if not is_group(update.effective_chat):
        await update.effective_message.reply_text("ဒီ command ကို Group ထဲမှာ သုံးပါ။")
        return False
    if not await is_admin(update, context):
        await update.effective_message.reply_text("Group Admin များသာ အသုံးပြုနိုင်ပါတယ်။")
        return False
    return True


async def game_toggle(update, context):
    if not await require_admin(update, context):
        return
    if not context.args or context.args[0].lower() not in ("on", "off"):
        await update.effective_message.reply_text("အသုံးပြုပုံ: /game on သို့မဟုတ် /game off")
        return
    enabled = context.args[0].lower() == "on"
    set_games_enabled(update.effective_chat.id, enabled)
    await update.effective_message.reply_text(
        "🎮 Group Game ဖွင့်ပြီးပါပြီ။ /games ဖြင့် Command ကြည့်ပါ။"
        if enabled else "⛔ Group Game ပိတ်ပြီးပါပြီ။"
    )


def media_from_message(message):
    if message.photo:
        return "photo", message.photo[-1].file_id, message.caption or ""
    if message.animation:
        return "animation", message.animation.file_id, message.caption or ""
    if message.video:
        return "video", message.video.file_id, message.caption or ""
    if message.document:
        return "document", message.document.file_id, message.caption or ""
    if message.sticker:
        return "sticker", message.sticker.file_id, ""
    if message.voice:
        return "voice", message.voice.file_id, message.caption or ""
    if message.audio:
        return "audio", message.audio.file_id, message.caption or ""
    return None


async def send_reply(message, row):
    kind = row["media_type"]
    file_id = row["file_id"]
    caption = row["caption"] or None
    text = row["response"] or None
    if kind == "text" or not file_id:
        if text:
            await message.reply_text(text, reply_to_message_id=message.message_id)
        return
    kwargs = {"reply_to_message_id": message.message_id}
    if caption:
        kwargs["caption"] = caption
    if kind == "photo":
        await message.reply_photo(file_id, **kwargs)
    elif kind == "animation":
        await message.reply_animation(file_id, **kwargs)
    elif kind == "video":
        await message.reply_video(file_id, **kwargs)
    elif kind == "sticker":
        await message.reply_sticker(file_id, reply_to_message_id=message.message_id)
    elif kind == "voice":
        await message.reply_voice(file_id, **kwargs)
    elif kind == "audio":
        await message.reply_audio(file_id, **kwargs)
    elif kind == "document":
        await message.reply_document(file_id, **kwargs)


def start_keyboard(bot_username=""):
    add_url = f"https://t.me/{bot_username}?startgroup=true" if bot_username else "https://t.me/myaayech"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📋 Main Menu", callback_data="start:menu"),
            InlineKeyboardButton("📖 Help", callback_data="start:help"),
        ],
        [
            InlineKeyboardButton("➕ Add to Group", url=add_url),
            InlineKeyboardButton("📢 Channel", url="https://t.me/myaayech"),
        ],
        [InlineKeyboardButton("👑 Contact Owner", url="https://t.me/Alcohol_1752")],
    ])


def start_welcome_text(user):
    name = (user.first_name or "မိတ်ဆွေ") if user else "မိတ်ဆွေ"
    return (
        f"💗 မင်္ဂလာပါ {name} ရေ — မြအေးမှ ကြိုဆိုပါတယ်။\n"
        "╭━━━━━━━━━━━━━━━━━━━━╮\n"
        "       ✨ 𝗠𝗬𝗔𝗬𝗘 • 𝗣𝗥𝗢 𝗕𝗢𝗧 ✨\n"
        "╰━━━━━━━━━━━━━━━━━━━━╯\n\n"
        "🤖 Smart Auto Reply • Chat Learning\n"
        "🛡️ Group Security • Anti-Spam • Admin Tools\n"
        "👥 Welcome • Member Tools • Reports\n"
        "🎮 Group Games • 🪙 Coins • 🎵 Music\n"
        "💗 Relationship & Waifu Features\n\n"
        "မြအေးကို Group ထဲခေါ်ပြီး စတင်အသုံးပြုနိုင်ပါပြီ။\n"
        "အောက်က Main Menu မှာ လုပ်ဆောင်ချက်တွေကို ရွေးချယ်ပါ။"
    )


async def get_start_image_file_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    message = update.effective_message
    if not user or user.id != OWNER_ID:
        await message.reply_text("ဒီ command ကို Bot Owner သာ အသုံးပြုနိုင်ပါတယ်။")
        return
    target = message.reply_to_message if message else None
    if not target:
        await message.reply_text("Banner ပုံကို အရင်ပို့ပါ။ ပြီးရင် အဲဒီပုံကို Reply လုပ်ပြီး /getfileid ပို့ပါ။")
        return
    if target.photo:
        file_id = target.photo[-1].file_id
    elif target.document and (target.document.mime_type or "").startswith("image/"):
        file_id = target.document.file_id
    else:
        await message.reply_text("ဓာတ်ပုံ (Photo) ကို Reply လုပ်ပြီး /getfileid ပို့ပါ။")
        return
    await message.reply_text(
        "✅ Banner Photo File ID ရပါပြီ။\n\n"
        "Render → Environment ထဲမှာ ဒီ Variable ကို ထည့်ပါ။\n"
        "Key: START_IMAGE_FILE_ID\n"
        f"Value: {file_id}\n\n"
        "Save ပြီး Deploy လုပ်ပါ။"
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if user and update.effective_chat and update.effective_chat.type == "private":
        with db() as conn:
            conn.execute("INSERT OR IGNORE INTO known_users(user_id,first_seen) VALUES(?,?)", (user.id, time.time()))
    if context.args and context.args[0].startswith("game_"):
        try:
            group_id = int(context.args[0][5:])
        except ValueError:
            group_id = 0
        if group_id and GAME_WEBAPP_URL:
            await update.effective_message.reply_text(
                "💗 မြအေး 3D GAME HUB\nGroup ထဲက သင့် Coin နဲ့ Level ကို အသုံးပြုပြီး ကစားနိုင်ပါပြီ။",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🚀 PLAY 3D GAME", web_app=WebAppInfo(url=f"{GAME_WEBAPP_URL}/?chat_id={group_id}"))
                ]])
            )
            return
        if group_id and not GAME_WEBAPP_URL:
            await update.effective_message.reply_text("3D Game Service URL မသတ်မှတ်ရသေးပါ။ Render Blueprint ကို Sync လုပ်ပါ။")
            return

    text = start_welcome_text(user)
    keyboard = start_keyboard(getattr(context.bot, "username", ""))
    # Set START_IMAGE_FILE_ID in Render to show a custom welcome banner.
    # If it is unset, the bot sends the same polished welcome as a text message.
    welcome_image = os.getenv("START_IMAGE_FILE_ID", "").strip()
    if welcome_image:
        await update.effective_message.reply_photo(
            photo=welcome_image,
            caption=text,
            reply_markup=keyboard,
        )
    else:
        await update.effective_message.reply_text(text, reply_markup=keyboard)


async def start_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    home_text = start_welcome_text(query.from_user)
    menu_text = (
        "📋 𝗠𝗬𝗔𝗬𝗘 — MAIN MENU\n\n"
        "အောက်ပါကဏ္ဍတစ်ခုကို ရွေးချယ်ပါ။\n\n"
        "🤖 Auto Reply — စကားဝိုင်းမှ သင်ယူပြီး Reply ပြန်ပေးခြင်း\n"
        "🛡️ Group Protection — Spam, Link, Raid နှင့် Admin Tools\n"
        "👥 Member Tools — Welcome, AFK, Profile နှင့် Reports\n"
        "🎮 Games & Coins — Group Game နှင့် Coin စနစ်\n"
        "🎵 Extras — Music, Relationship နှင့် Waifu"
    )
    menu_keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🤖 Auto Reply", callback_data="start:autoreply"),
         InlineKeyboardButton("🛡️ Security", callback_data="start:security")],
        [InlineKeyboardButton("👥 Member Tools", callback_data="start:members"),
         InlineKeyboardButton("🎮 Games & Coins", callback_data="start:games")],
        [InlineKeyboardButton("🎵 Music & Extras", callback_data="start:extras")],
        [InlineKeyboardButton("📖 Full Help", callback_data="start:help")],
        [InlineKeyboardButton("⬅️ Back to Welcome", callback_data="start:home")],
    ])

    async def edit_screen(text, markup):
        message = query.message
        if message and message.photo:
            if len(text) <= 1024:
                await query.edit_message_caption(caption=text, reply_markup=markup)
            else:
                await query.edit_message_caption(
                    caption="📖 အသေးစိတ်လမ်းညွှန်ကို အောက်ကစာထဲမှာ ဖတ်နိုင်ပါတယ်။",
                    reply_markup=markup,
                )
                await message.reply_text(text, reply_markup=markup)
            return
        await query.edit_message_text(text=text, reply_markup=markup)

    if query.data == "start:home":
        await edit_screen(home_text, start_keyboard(getattr(context.bot, "username", "")))
        return
    if query.data == "start:menu":
        await edit_screen(menu_text, menu_keyboard)
        return

    sections = {
        "start:autoreply": (
            "🤖 SMART AUTO REPLY\n\n"
            "• Keyword နဲ့ စာသား၊ ဓာတ်ပုံ၊ GIF၊ Video Reply ထည့်နိုင်ပါတယ်။\n"
            "• Exact / Contains / Startswith စနစ်များ ပါဝင်ပါတယ်။\n"
            "• Group စကားဝိုင်းမှ သင်ယူပြီး Reply ပြန်နိုင်ပါတယ်။\n"
            "• /addreply, /listreplies, /autoreply ဖြင့် စီမံပါ။"
        ),
        "start:security": (
            "🛡️ GROUP SECURITY\n\n"
            "• Anti-Spam, Anti-Link, Flood နှင့် Scam စစ်ဆေးမှု\n"
            "• Warn, Mute, Tempban နှင့် Ban Tools\n"
            "• CAPTCHA Verification, Anti-Raid နှင့် Forward Lock\n"
            "• /protection, /verify, /securityhealth ဖြင့် စီမံပါ။"
        ),
        "start:members": (
            "👥 MEMBER TOOLS\n\n"
            "• Welcome / Goodbye စာများ\n"
            "• Profile, AFK, Notes နှင့် Member ID\n"
            "• Admin ထံ Report တင်ခြင်းနှင့် Report စီမံခြင်း\n"
            "• /help မှ အသုံးပြုပုံအပြည့်အစုံ ကြည့်ပါ။"
        ),
        "start:games": (
            "🎮 GAMES & COINS\n\n"
            "• Quiz, Fish, Hunt, Mines, Spin နှင့် Duel\n"
            "• Daily Coins, Balance နှင့် Leaderboards\n"
            "• /games ဖြင့် Game Commands ကြည့်ပါ။"
        ),
        "start:extras": (
            "🎵 MUSIC & EXTRAS\n\n"
            "• /play သီချင်းအမည် — Voice Chat ထဲ ဖွင့်ရန်\n"
            "• /audio သီချင်းအမည် — Group Chat ထဲ Audio ပို့ရန်\n"
            "• /pause /resume /skip /stop /queue /song /volume — Music Controls\n"
            "• Relationship Features\n"
            "• Waifu Cards & Drops\n"
            "• အသုံးပြုနိုင်မှုသည် Group Setting နှင့် Bot Permission ပေါ်မူတည်နိုင်ပါတယ်။"
        ),
    }
    if query.data in sections:
        await edit_screen(
            sections[query.data],
            InlineKeyboardMarkup([
                [InlineKeyboardButton("📋 Main Menu", callback_data="start:menu")],
                [InlineKeyboardButton("⬅️ Back to Welcome", callback_data="start:home")],
            ]),
        )
        return

    help_text = (
        "📖 PRO Reply Bot Ultimate X — အပြည့်အစုံ လမ်းညွှန်\n\n"
        "🤖 1. Smart Auto Reply\n"
        "• Keyword သတ်မှတ်ပြီး စာသား၊ ဓာတ်ပုံ၊ GIF၊ Video စသည်တို့ကို အလိုအလျောက် Reply ပြန်နိုင်သည်။\n"
        "• Exact / Contains / Startswith စနစ်၊ Reply ဦးစားပေးမှု၊ Reply ဖြစ်နိုင်ခြေနှင့် Cooldown သတ်မှတ်နိုင်သည်။\n"
        "• Group စကားဝိုင်းမှ သင်ယူပြီး Reply ပြန်နိုင်သည့် Learning စနစ် ပါဝင်သည်။\n\n"
        "🛡️ 2. Group Security & Moderation\n"
        "• Anti-Spam၊ Anti-Link၊ Flood ကာကွယ်မှု၊ Raid / Anti-Nuke စောင့်ကြည့်မှု။\n"
        "• တားမြစ်စကားလုံး၊ 18+ စာသား Filter၊ Warn၊ Mute၊ Kick၊ Ban စနစ်များ။\n"
        "• Group Admin များက စည်းကမ်း၊ Lock / Unlock နှင့် Welcome / Goodbye ကို စီမံနိုင်သည်။\n\n"
        "👥 3. Member Tools\n"
        "• Member ID၊ Profile၊ AFK၊ ကိုယ်ပိုင် Notes နှင့် Admin ထံ Report ပို့ခြင်း။\n\n"
        "🛡️ 3A. Pro Max Group Protection (Admin Commands)\n"
        "• /protection status — Protection အခြေအနေကြည့်ရန်\n"
        "• /protection on|off — Pro Protection Master ဖွင့်/ပိတ်\n"
        "• /protection flood|caps|emoji|scam|edit on|off — ကာကွယ်မှုတစ်ခုချင်းစီ\n"
        "• /memberaccess allow|deny|remove USER_ID [reason] — Member ခွင့်ပြု/တားမြစ်\n"
        "• /contentlock contact|location|poll|game on|off — Content Lock\n"
        "• /emergency on|off|status — အရေးပေါ် Group Lockdown\n"
        "မှတ်ချက်: Pro Protection ကို ပုံမှန်အားဖြင့် OFF ထားပြီး Admin က ကိုယ်တိုင်ဖွင့်ရပါမယ်။\n"
        "Scam/Fake Admin စစ်ဆေးမှုများသည် ခန့်မှန်းစနစ်ဖြစ်ပြီး Telegram native Report ကို Bot မမြင်နိုင်ပါ။\n\n"
        "💘 4. Relationship System\n"
        "• Private Chat မှ Profile ဖန်တီး/ပြင်ဆင်ပြီး သဘောတူညီချက်ဖြင့် Publish လုပ်နိုင်သည်။\n"
        "• Channel Join စစ်ဆေးမှု၊ Profile ရှာဖွေမှု၊ Like၊ Report၊ Block / Unblock ပါဝင်သည်။\n"
        "• Group နှင့် DM များတွင် လက်ခံရန် ကိုယ်တိုင် Opt-in လုပ်ထားမှသာ Post ပို့မည်။\n\n"
        "👑 5. Bot Owner Tools\n"
        "• /owner — Owner Control Center\n"
        "• /ad groups|users|all — ကြော်ငြာပို့ရန်\n"
        "• /adstats — ကြော်ငြာပို့နိုင်သည့် Group/User စာရင်း\n"
        "• /backup — Database Backup ယူရန်\n\n"
        "⚙️ 6. အရေးကြီး Commands\n"
        "• /help — Command စာရင်းအပြည့်အစုံ\n"
        "• /panel — Group Admin Dashboard\n"
        "• /addreply keyword | reply — Auto Reply ထည့်ရန်\n"
        "• /listreplies — Reply စာရင်းကြည့်ရန်\n"
        "• /autoreply on|off — Auto Reply ဖွင့်/ပိတ်ရန်\n"
        "• /security on|off — Security ဖွင့်/ပိတ်ရန်\n"
        "• /rules — Group စည်းကမ်းကြည့်ရန်\n"
        "• /love — Relationship Menu\n\n"
        "🎁 Coin Code ရရှိထားလျှင် /redeem CODE ဖြင့် Coin ရယူနိုင်ပါတယ်။\n"
        "အသုံးပြုနိုင်သော Command အားလုံးကို /help မှာ ကြည့်နိုင်ပါတယ်။"
    )
    await edit_screen(
        help_text,
        InlineKeyboardMarkup([
            [InlineKeyboardButton("📋 Main Menu", callback_data="start:menu")],
            [InlineKeyboardButton("⬅️ Back to Welcome", callback_data="start:home")],
        ]),
    )

def register_seen_update(update):
    chat = update.effective_chat
    user = update.effective_user
    if chat and chat.type in ("group", "supergroup"):
        with db() as conn:
            conn.execute("INSERT INTO known_groups(chat_id,title,first_seen,active) VALUES(?,?,?,1) "
                         "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title,active=1",
                         (chat.id, chat.title or "", time.time()))
    elif chat and chat.type == "private" and user:
        with db() as conn:
            conn.execute("INSERT OR IGNORE INTO known_users(user_id,first_seen) VALUES(?,?)",
                         (user.id, time.time()))

async def track_chats(update, context):
    register_seen_update(update)
    track_member_activity(update)

async def owner_ad_command(update, context):
    user, msg = update.effective_user, update.effective_message
    if not OWNER_ID or not user or user.id != OWNER_ID:
        if msg: await msg.reply_text("⛔ Bot Owner သာ ကြော်ငြာပို့နိုင်ပါတယ်။")
        return
    if not msg.reply_to_message:
        await msg.reply_text("ကြော်ငြာစာ/ပုံ/Video ကို Reply လုပ်ပြီး /ad groups|users|all ဟု ပို့ပါ။")
        return
    target = context.args[0].lower() if context.args else ""
    if target not in ("groups", "users", "all"):
        await msg.reply_text("အသုံးပြုပုံ: ကြော်ငြာကို Reply လုပ်ပြီး /ad groups|users|all")
        return
    source = msg.reply_to_message
    with db() as conn:
        groups = [r["chat_id"] for r in conn.execute("SELECT chat_id FROM known_groups WHERE active=1").fetchall()]
        users = [r["user_id"] for r in conn.execute("SELECT user_id FROM known_users WHERE ads_enabled=1").fetchall()]
    targets = [("group", x) for x in groups] if target == "groups" else [("user", x) for x in users] if target == "users" else [("group", x) for x in groups] + [("user", x) for x in users]
    if not targets:
        await msg.reply_text("ပို့ရန် Group/User မရှိသေးပါ။")
        return
    status = await msg.reply_text(f"📢 ကြော်ငြာပို့နေပါပြီ။\nTarget: {target}\nစုစုပေါင်း: {len(targets)}")
    sent = failed = 0
    for kind, chat_id in targets:
        delivered = False
        for attempt in range(3):
            try:
                await context.bot.copy_message(
                    chat_id=chat_id,
                    from_chat_id=source.chat_id,
                    message_id=source.message_id,
                )
                sent += 1
                delivered = True
                break
            except RetryAfter as exc:
                if attempt == 2:
                    failed += 1
                else:
                    await asyncio.sleep(float(exc.retry_after) + 0.5)
            except Forbidden:
                failed += 1
                if kind == "group":
                    with db() as conn:
                        conn.execute("UPDATE known_groups SET active=0 WHERE chat_id=?", (chat_id,))
                else:
                    with db() as conn:
                        conn.execute("UPDATE known_users SET ads_enabled=0 WHERE user_id=?", (chat_id,))
                break
            except TelegramError:
                failed += 1
                logger.exception("Owner broadcast failed for target %s", chat_id)
                break
        await asyncio.sleep(0.1)
    await status.edit_text(f"📢 ကြော်ငြာပို့ပြီးပါပြီ။\nTarget: {target}\nအောင်မြင်: {sent}\nမအောင်မြင်: {failed}")

async def owner_ad_stats(update, context):
    msg, user = update.effective_message, update.effective_user
    if not user or user.id != OWNER_ID:
        if msg: await msg.reply_text("Bot Owner သာ ကြည့်နိုင်ပါတယ်。")
        return
    with db() as conn:
        groups = conn.execute("SELECT COUNT(*) n FROM known_groups WHERE active=1").fetchone()["n"]
        users = conn.execute("SELECT COUNT(*) n FROM known_users WHERE ads_enabled=1").fetchone()["n"]
    await msg.reply_text(f"📊 ကြော်ငြာ Target စာရင်း\nGroups: {groups}\nBot DM Users: {users}\nAll: {groups+users}")

async def ads_opt_out(update, context):
    msg, user = update.effective_message, update.effective_user
    if not user or not msg or update.effective_chat.type != "private": return
    with db() as conn:
        conn.execute("INSERT INTO known_users(user_id,first_seen,ads_enabled) VALUES(?,?,0) "
                     "ON CONFLICT(user_id) DO UPDATE SET ads_enabled=0", (user.id, time.time()))
    await msg.reply_text("ကြော်ငြာ DM ကို ပိတ်ပြီးပါပြီ။ ပြန်ဖွင့်ရန် /ads on")

async def ads_opt_in(update, context):
    msg, user = update.effective_message, update.effective_user
    if not user or not msg or update.effective_chat.type != "private": return
    with db() as conn:
        conn.execute("INSERT INTO known_users(user_id,first_seen,ads_enabled) VALUES(?,?,1) "
                     "ON CONFLICT(user_id) DO UPDATE SET ads_enabled=1", (user.id, time.time()))
    await msg.reply_text("ကြော်ငြာ DM ကို ပြန်ဖွင့်ပြီးပါပြီ။")

async def ads_command(update, context):
    if context.args and context.args[0].lower() == "on":
        await ads_opt_in(update, context)
    else:
        await ads_opt_out(update, context)

def build_help_menu():
    text = (
        "╭━━━ 💗 𝗠𝗬𝗔𝗬𝗘 𝗛𝗘𝗟𝗣 𝗖𝗘𝗡𝗧𝗘𝗥 ━━━╮\n"
        "┃  မြအေးရဲ့ Command များကို ကဏ္ဍအလိုက်\n"
        "┃  သီးသန့်ခွဲပြီး လွယ်လွယ်ကူကူ ရှာနိုင်ပါတယ်။\n"
        "╰━━━━━━━━━━━━━━━━━━━━━━╯\n\n"
        "📌 လိုချင်တဲ့ကဏ္ဍကို အောက်က Button မှာနှိပ်ပါ။\n"
        "👮 Admin Command အချို့ကို Group Admin များသာ သုံးနိုင်ပါတယ်။"
    )
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🤖 Auto Reply စနစ်", callback_data="help:auto"),
         InlineKeyboardButton("🛡️ Group Security", callback_data="help:security")],
        [InlineKeyboardButton("👥 Group & Member Tools", callback_data="help:members"),
         InlineKeyboardButton("🎵 Music Player", callback_data="help:music")],
        [InlineKeyboardButton("🎮 Games & Coins", callback_data="help:games"),
         InlineKeyboardButton("💗 Relationship & Waifu", callback_data="help:extras")],
        [InlineKeyboardButton("👑 Owner Commands", callback_data="help:owner")],
    ])
    return text, keyboard


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, keyboard = build_help_menu()
    await update.effective_message.reply_text(text, reply_markup=keyboard)


async def help_category_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.message:
        return
    await query.answer()
    category = query.data.split(":", 1)[1]
    if category == "home":
        text, markup = build_help_menu()
        await query.edit_message_text(text, reply_markup=markup)
        return
    sections = {
        "auto": (
            "╭━━ 🤖 𝗔𝗨𝗧𝗢 𝗥𝗘𝗣𝗟𝗬 ━━╮\n"
            "┃ Keyword Reply • Media Reply • Learning\n"
            "╰━━━━━━━━━━━━━━━━━━╯\n\n"
            "➕ 𝗥𝗘𝗣𝗟𝗬 𝗠𝗔𝗡𝗔𝗚𝗘𝗠𝗘𝗡𝗧\n"
            "/addreply keyword | reply — Reply အသစ်ထည့်ရန်\n"
            "/addrandom keyword | A || B — Random Reply ထည့်ရန်\n"
            "/editreply ID | text — Reply ပြင်ရန်\n"
            "/delreply ID — Reply ဖျက်ရန်\n"
            "/listreplies — Reply စာရင်းကြည့်ရန်\n"
            "/replytoggle ID on|off — Reply တစ်ခုဖွင့်/ပိတ်\n"
            "/setreplymode ID exact|contains|startswith|regex — Match Mode\n\n"
            "⚙️ 𝗔𝗨𝗧𝗢 𝗥𝗘𝗣𝗟𝗬 𝗦𝗘𝗧𝗧𝗜𝗡𝗚𝗦\n"
            "/autoreply on|off — Auto Reply ဖွင့်/ပိတ်\n"
            "/setmode exact|contains|startswith — Keyword စစ်နည်း\n"
            "/setchance 0-100 — Reply ဖြစ်နိုင်ခြေ\n"
            "/setcooldown 0-3600 — User တစ်ဦးချင်းစောင့်ချိန်\n"
            "/setgroupcooldown 0-3600 — Group စောင့်ချိန်\n"
            "/setpriority ID | -100..100 — Reply ဦးစားပေးမှု\n"
            "/setlang my|en|both — Help ဘာသာစကား\n"
            "/replysettings — Auto Reply Settings ကြည့်ရန်\n"
            "/stats — Reply စာရင်းအင်း\n\n"
            "🧠 𝗖𝗛𝗔𝗧 𝗟𝗘𝗔𝗥𝗡𝗜𝗡𝗚\n"
            "/learned — သင်ယူထားသော စကားတွဲများ\n"
            "/forgetlearned ID — သင်ယူထားသော စကားတွဲဖျက်ရန်\n"
            "/setlearnthreshold 50-95 — တူညီမှုအဆင့်သတ်မှတ်ရန်\n\n"
            "🖼️ Media Reply ထည့်ရန် — Photo / GIF / Video ကို Reply လုပ်ပြီး /addreply keyword ပို့ပါ။"
        ),
        "security": (
            "╭━━ 🛡️ 𝗚𝗥𝗢𝗨𝗣 𝗦𝗘𝗖𝗨𝗥𝗜𝗧𝗬 ━━╮\n"
            "┃ Spam • Scam • Raid • Moderation\n"
            "╰━━━━━━━━━━━━━━━━━━━━╯\n\n"
            "🔐 𝗣𝗥𝗢𝗧𝗘𝗖𝗧𝗜𝗢𝗡\n"
            "/security on|off — Security Master ဖွင့်/ပိတ်\n"
            "/protection status — Pro Max အခြေအနေ\n"
            "/protection on|off — Pro Protection ဖွင့်/ပိတ်\n"
            "/protection flood|caps|emoji|scam|edit on|off — တစ်ခုချင်းစီထိန်းချုပ်ရန်\n"
            "/antilink on|off — ခွင့်မပြုသော Link ဖျက်ရန်\n"
            "/antispam on|off — Spam စာများကာကွယ်ရန်\n"
            "/setflood 0-30 — Flood Limit သတ်မှတ်ရန်\n"
            "/forwardlock on|off — Forward Lock\n"
            "/servicemsg — Join/Leave/Pin Service Message စီမံရန်\n"
            "/allowlink DOMAIN — ခွင့်ပြု Link Domain ထည့်ရန်\n"
            "/allowedlinks — ခွင့်ပြုထားသော Domain များ\n"
            "/disallowlink DOMAIN — Domain ခွင့်ပြုချက်ဖယ်ရန်\n"
            "/medialock photo|video|sticker|document on|off — Media Lock\n"
            "/medialocks — Media Lock အခြေအနေ\n\n"
            "🚨 𝗥𝗔𝗜𝗗 & 𝗩𝗘𝗥𝗜𝗙𝗜𝗖𝗔𝗧𝗜𝗢𝗡\n"
            "/raidguard status|on|off — Join Raid ကာကွယ်ရန်\n"
            "/raidguard 8 60 — 60 sec အတွင်း Join 8 ယောက်ကို Alert\n"
            "/setraidlimit 3 — Anti-Nuke Alert Threshold\n"
            "/verify on|off|status — Member Verification\n"
            "/verifytime 120 — Verify အချိန်သတ်မှတ်ရန်\n"
            "/verifypending — Pending Member စာရင်း\n"
            "/securityhealth — Bot Permission စစ်ရန်\n"
            "/securitylogs 10 — Security မှတ်တမ်းကြည့်ရန်\n"
            "/reportrisk — Report Abuse Risk စစ်ရန်\n\n"
            "⚖️ 𝗠𝗢𝗗𝗘𝗥𝗔𝗧𝗜𝗢𝗡\n"
            "/warn — Reply လုပ်ထားသူကို Warn\n"
            "/warns — Warn History\n"
            "/resetwarn — Warn History ရှင်းရန်\n"
            "/setwarnlimit 3 — Warn Limit\n"
            "/setwarnaction mute|kick|ban — Warn ပြည့်လျှင် အရေးယူရန်\n"
            "/mute /unmute — Member Mute / Unmute\n"
            "/tempban /unban — ယာယီ Ban / Unban\n"
            "/adultfilter on|off — 18+ စာသား Filter\n"
            "/addfilterword /listfilterwords /delfilterword — Blocked Phrase စီမံရန်\n"
            "/memberaccess allow|deny|remove USER_ID — Member Access\n"
            "/contentlock contact|location|poll|game on|off — Content Lock\n"
            "/emergency on|off|status — Emergency Lockdown"
        ),
        "members": (
            "╭━━ 👥 𝗚𝗥𝗢𝗨𝗣 & 𝗠𝗘𝗠𝗕𝗘𝗥 ━━╮\n"
            "┃ Welcome • Rules • Reports • Admin Tools\n"
            "╰━━━━━━━━━━━━━━━━━━━━━━╯\n\n"
            "👋 𝗪𝗘𝗟𝗖𝗢𝗠𝗘 & 𝗚𝗢𝗢𝗗𝗕𝗬𝗘\n"
            "/setwelcome on|off — Welcome ဖွင့်/ပိတ်\n"
            "/setgoodbye on|off — Goodbye ဖွင့်/ပိတ်\n"
            "/setwelcometext စာသား — Welcome စာပြင်ရန်\n"
            "/setgoodbyetext စာသား — Goodbye စာပြင်ရန်\n"
            "/welcomepreview — Welcome Preview\n"
            "/goodbyepreview — Goodbye Preview\n"
            "/resetwelcome /resetgoodbye — မူလစာပြန်ထားရန်\n\n"
            "📜 𝗚𝗥𝗢𝗨𝗣 𝗠𝗔𝗡𝗔𝗚𝗘𝗠𝗘𝗡𝗧\n"
            "/panel — Group Control Panel\n"
            "/setrules စည်းကမ်းစာသား — Group Rules သတ်မှတ်ရန်\n"
            "/rules — Group Rules ကြည့်ရန်\n"
            "/lock /unlock — Group စာပို့ခွင့် Lock / Unlock\n"
            "/reports — Admin Report စာရင်း\n"
            "/closereport ID — Report ပိတ်ရန်\n\n"
            "🙋 𝗠𝗘𝗠𝗕𝗘𝗥 𝗧𝗢𝗢𝗟𝗦\n"
            "/id — User ID / Chat ID\n"
            "/profile — Member Profile\n"
            "/afk အကြောင်းပြချက် — AFK သတ်မှတ်ရန်\n"
            "/report အကြောင်းပြချက် — Admin ထံ Report ပို့ရန်\n"
            "/note စာသား — ကိုယ်ပိုင် Note သိမ်းရန်\n"
            "/notes — Note စာရင်း\n"
            "/delnote ID — Note ဖျက်ရန်"
        ),
        "music": (
            "╭━━ 🎵 𝗠𝗨𝗦𝗜𝗖 𝗣𝗟𝗔𝗬𝗘𝗥 ━━╮\n"
            "┃ Voice Chat • Chat Audio • Player Controls\n"
            "╰━━━━━━━━━━━━━━━━━━━━╯\n\n"
            "/play သီချင်းအမည် — Group Voice Chat ထဲဖွင့်ရန်\n"
            "/audio သီချင်းအမည် — Group ထဲ Audio File ပို့ရန်\n"
            "/pause — သီချင်းခဏရပ်ရန်\n"
            "/resume — ပြန်ဖွင့်ရန်\n"
            "/skip — နောက်သီချင်းသို့သွားရန်\n"
            "/stop — Music ရပ်ပြီး Queue ရှင်းရန်\n"
            "/queue — Queue စာရင်းကြည့်ရန်\n"
            "/song — လက်ရှိသီချင်းကြည့်ရန်\n"
            "/volume 1-200 — အသံအတိုးအကျယ်ပြောင်းရန်\n\n"
            "💡 Voice Chat Music အတွက် Music Assistant Session ချိတ်ထားရန်နှင့် Group Voice Chat ဖွင့်ထားရန် လိုအပ်ပါတယ်။"
        ),
        "games": (
            "╭━━ 🎮 𝗚𝗔𝗠𝗘𝗦 & 𝗖𝗢𝗜𝗡𝗦 ━━╮\n"
            "┃ Play • Earn • Compete\n"
            "╰━━━━━━━━━━━━━━━━━━━━╯\n\n"
            "🪙 𝗖𝗢𝗜𝗡𝗦 & 𝗥𝗔𝗡𝗞𝗜𝗡𝗚\n"
            "/games — Game Command စာရင်း\n"
            "/balance — Coin / Level ကြည့်ရန်\n"
            "/daily — နေ့စဉ် Coin ယူရန်\n"
            "/topcoins — Coin Leaderboard\n"
            "/rank — Player Rank\n"
            "/toprank — XP / Rank Leaderboard\n"
            "/redeem CODE — Promo Code ဖြည့်ရန်\n\n"
            "🎲 𝗚𝗥𝗢𝗨𝗣 𝗚𝗔𝗠𝗘𝗦\n"
            "/quiz — Quiz စတင်ရန်\n"
            "/answer 1-4 — Quiz ဖြေဆိုရန်\n"
            "/fish — ငါးဖမ်းရန်\n"
            "/hunt — Monster Hunt\n"
            "/spin — Lucky Spin\n"
            "/mines — Minefield စတင်ရန်\n"
            "/pick 1-25 — Minefield နေရာရွေးရန်\n"
            "/cashout — ဆုကြေးထုတ်ရန်\n"
            "/duel — Member ကို Duel စိန်ခေါ်ရန်\n"
            "/duelaccept /dueldecline — Duel လက်ခံ/ငြင်းရန်\n"
            "/game on|off — Admin က Group Games ဖွင့်/ပိတ်ရန်\n\n"
            "🧙 𝗥𝗣𝗚 𝗖𝗢𝗠𝗠𝗔𝗡𝗗𝗦\n"
            "/rpg /missions /missionclaim /achievements\n"
            "/shop /buy /inventory /equip /rpgdaily\n"
            "/adventure /rpgtop /guild /guildtop\n"
            "/gear /gearbuy /gearequip /boss /bossattack\n"
            "/ultimate /dungeon /summon /heroes /treasure"
        ),
        "extras": (
            "╭━━ 💗 𝗥𝗘𝗟𝗔𝗧𝗜𝗢𝗡𝗦𝗛𝗜𝗣 & 𝗪𝗔𝗜𝗙𝗨 ━━╮\n"
            "┃ Optional Social & Collectible Features\n"
            "╰━━━━━━━━━━━━━━━━━━━━━━━━╯\n\n"
            "💞 𝗥𝗘𝗟𝗔𝗧𝗜𝗢𝗡𝗦𝗛𝗜𝗣 (18+)\n"
            "/love — Relationship Menu\n"
            "/loveprofile — Private Chat မှ Profile ပြင်ရန်\n"
            "/lovepublish — Consent / Channel Check ပြီး Publish\n"
            "/lovesearch — Profile ရှာရန်\n"
            "/loveposts on|off — Group Post ခွင့်ပြုရန် (Admin)\n"
            "/lovedm on|off — DM Post ခွင့်ပြုရန်\n"
            "/loveblock USER_ID /loveunblock USER_ID — Block / Unblock\n"
            "/lovedeleteposts — ကိုယ့် Post ဖျက်ရန်\n"
            "/lovechannel add|remove|list — Owner Channel Settings\n"
            "/lovechannels — Owner Channel စာရင်း\n"
            "/lovereports — Owner Relationship Reports\n\n"
            "🌸 𝗪𝗔𝗜𝗙𝗨 𝗖𝗔𝗥𝗗𝗦\n"
            "/harem — ကိုယ့် Waifu Collection ကြည့်ရန်\n"
            "/waifuadd — Owner က Photo Reply ဖြင့် Card ထည့်ရန်\n"
            "/waifudrop — Admin က Card Drop လုပ်ရန်\n"
            "/waifuauto — Auto Drop ဖွင့်/ပိတ်ရန်\n"
            "/waifuinterval — Drop ကြား Message အရေအတွက်သတ်မှတ်ရန်"
        ),
        "owner": (
            "╭━━ 👑 𝗢𝗪𝗡𝗘𝗥 𝗖𝗢𝗡𝗧𝗥𝗢𝗟 ━━╮\n"
            "┃ Bot Owner သာ အသုံးပြုနိုင်သော Commands\n"
            "╰━━━━━━━━━━━━━━━━━━━━╯\n\n"
            "/owner — Owner Control Panel\n"
            "/ownerban USER_ID အကြောင်းပြချက် — Bot Access ပိတ်ရန်\n"
            "/ownerunban USER_ID — Bot Access ပြန်ဖွင့်ရန်\n"
            "/backup — Database Backup ရယူရန်\n"
            "/importsqlite — Old SQLite Backup Import\n"
            "/ad groups|users|all — Announcement ပို့ရန်\n"
            "/adstats — Broadcast စာရင်းကြည့်ရန်\n"
            "/codecreate — Coin Promo Code ဖန်တီးရန်\n"
            "/coderevoke CODE — Promo Code ပိတ်ရန်\n"
            "/codestats — Promo Code စာရင်းကြည့်ရန်\n"
            "/getfileid — Start Banner File ID ရယူရန်"
        ),
    }
    body = sections.get(category)
    if not body:
        await query.answer("ကဏ္ဍကို မတွေ့ပါ။", show_alert=True)
        return
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("📚 Help Center သို့ပြန်ရန်", callback_data="help:home")],
        [InlineKeyboardButton("🏠 Main Menu", callback_data="start:menu")],
    ])
    await query.edit_message_text(body, reply_markup=keyboard)




async def add_reply(update, context):
    if not await require_admin(update, context):
        return
    msg = update.effective_message
    raw = msg.text.partition(" ")[2].strip()
    if not raw:
        await msg.reply_text("အသုံးပြုပုံ: /addreply keyword | reply\nMedia အတွက် Media ကို Reply လုပ်ပြီး /addreply keyword ဟု ပို့ပါ။")
        return
    if msg.reply_to_message:
        media = media_from_message(msg.reply_to_message)
        if media:
            keyword = raw.split("|", 1)[0].strip()
            if not keyword:
                await msg.reply_text("Keyword ထည့်ပါ။")
                return
            kind, file_id, caption = media
            with db() as conn:
                cur = conn.execute(
                    "INSERT INTO replies(chat_id,keyword,media_type,file_id,caption) VALUES(?,?,?,?,?)",
                    (msg.chat_id, keyword, kind, file_id, caption),
                )
            await msg.reply_text("✅ Media Reply သိမ်းပြီးပါပြီ။ ID: " + str(cur.lastrowid))
            return
    if "|" not in raw:
        await msg.reply_text("အသုံးပြုပုံ: /addreply မင်္ဂလာပါ | မင်္ဂလာပါခင်ဗျာ")
        return
    keyword, response = (x.strip() for x in raw.split("|", 1))
    if not keyword or not response:
        await msg.reply_text("Keyword နဲ့ Reply စာသား နှစ်ခုလုံးလိုပါတယ်။")
        return
    if len(keyword) > 150 or len(response) > 3500:
        await msg.reply_text("Keyword 150 လုံး၊ Reply 3500 လုံးထက် မကျော်ရပါ။")
        return
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO replies(chat_id,keyword,response) VALUES(?,?,?)",
            (msg.chat_id, keyword, response),
        )
    await msg.reply_text("✅ Reply ထည့်ပြီးပါပြီ။ ID: " + str(cur.lastrowid))


async def add_random_reply(update, context):
    if not await require_admin(update, context):
        return
    raw = update.effective_message.text.partition(" ")[2].strip()
    if "|" not in raw:
        await update.effective_message.reply_text("Usage: /addrandom keyword | reply one || reply two")
        return
    keyword, pool = (part.strip() for part in raw.split("|", 1))
    variants = [part.strip() for part in pool.split("||") if part.strip()]
    if not keyword or len(variants) < 2 or len(variants) > 20 or any(len(x) > 3500 for x in variants):
        await update.effective_message.reply_text("Keyword ထည့်ပြီး Reply ၂ ခုမှ ၂၀ ခုအထိ ထည့်ပါ။")
        return
    with db() as conn:
        cur = conn.execute("INSERT INTO replies(chat_id,keyword,response,random_pool) VALUES(?,?,?,?)",
                           (update.effective_chat.id, keyword, variants[0], "|||".join(variants)))
    await update.effective_message.reply_text(f"🎲 Random Reply သိမ်းပြီးပါပြီ။ ID: {cur.lastrowid}")


async def set_reply_mode(update, context):
    if not await require_admin(update, context):
        return
    modes = {"exact", "contains", "startswith", "regex"}
    if len(context.args) != 2 or not context.args[0].isdigit() or context.args[1].lower() not in modes:
        await update.effective_message.reply_text("အသုံးပြုပုံ: /setreplymode ID exact|contains|startswith|regex")
        return
    with db() as conn:
        cur = conn.execute("UPDATE replies SET match_type=? WHERE id=? AND chat_id=?",
                           (context.args[1].lower(), int(context.args[0]), update.effective_chat.id))
    await update.effective_message.reply_text("✅ Match Mode ပြောင်းပြီးပါပြီ။" if cur.rowcount else "ဒီ ID ကို မတွေ့ပါဘူး။")


async def toggle_one_reply(update, context):
    if not await require_admin(update, context):
        return
    if len(context.args) != 2 or not context.args[0].isdigit() or context.args[1].lower() not in {"on", "off"}:
        await update.effective_message.reply_text("အသုံးပြုပုံ: /replytoggle ID on|off")
        return
    enabled = int(context.args[1].lower() == "on")
    with db() as conn:
        cur = conn.execute("UPDATE replies SET enabled=? WHERE id=? AND chat_id=?",
                           (enabled, int(context.args[0]), update.effective_chat.id))
    await update.effective_message.reply_text(("🟢 Reply ဖွင့်ပြီးပါပြီ။" if enabled else "🔴 Reply ပိတ်ပြီးပါပြီ။") if cur.rowcount else "ဒီ ID ကို မတွေ့ပါဘူး။")


async def edit_reply(update, context):
    if not await require_admin(update, context):
        return
    raw = update.effective_message.text.partition(" ")[2].strip()
    if "|" not in raw:
        await update.effective_message.reply_text("အသုံးပြုပုံ: /editreply 3 | ပြင်လိုသောစာသား")
        return
    left, response = (x.strip() for x in raw.split("|", 1))
    if not left.isdigit() or not response:
        await update.effective_message.reply_text("ID နဲ့ စာသား မှန်ကန်စွာ ထည့်ပါ။")
        return
    with db() as conn:
        cur = conn.execute(
            "UPDATE replies SET response=?, media_type='text', file_id='', caption='' WHERE id=? AND chat_id=?",
            (response, int(left), update.effective_chat.id),
        )
    await update.effective_message.reply_text("✏️ ပြင်ပြီးပါပြီ။" if cur.rowcount else "ဒီ ID ကို မတွေ့ပါဘူး။")


async def delete_reply(update, context):
    if not await require_admin(update, context):
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("အသုံးပြုပုံ: /delreply 12")
        return
    with db() as conn:
        cur = conn.execute(
            "DELETE FROM replies WHERE id=? AND chat_id=?",
            (int(context.args[0]), update.effective_chat.id),
        )
    await update.effective_message.reply_text("🗑️ ဖျက်ပြီးပါပြီ။" if cur.rowcount else "ဒီ ID ကို မတွေ့ပါဘူး။")


async def list_replies(update, context):
    if not await require_admin(update, context):
        return
    with db() as conn:
        rows = conn.execute(
            "SELECT id,keyword,response,media_type FROM replies WHERE chat_id=? ORDER BY id DESC LIMIT 50",
            (update.effective_chat.id,),
        ).fetchall()
    if not rows:
        await update.effective_message.reply_text("Reply မရှိသေးပါဘူး။")
        return
    lines = ["📚 Reply စာရင်း (နောက်ဆုံး 50 ခု)"]
    for row in rows:
        desc = row["response"].replace("\n", " ")[:55]
        if row["media_type"] != "text":
            desc = "[" + row["media_type"] + "]"
        lines.append(f'{row["id"]}. {row["keyword"]} → {desc}')
    await update.effective_message.reply_text("\n".join(lines))


async def toggle(update, context):
    if not await require_admin(update, context):
        return
    if not context.args or context.args[0].lower() not in ("on", "off"):
        await update.effective_message.reply_text("အသုံးပြုပုံ: /autoreply on သို့မဟုတ် /autoreply off")
        return
    value = int(context.args[0].lower() == "on")
    set_setting(update.effective_chat.id, "enabled", value)
    await update.effective_message.reply_text("✅ Auto Reply ဖွင့်ထားပါပြီ။" if value else "⛔ Auto Reply ပိတ်ထားပါပြီ။")


async def set_mode(update, context):
    if not await require_admin(update, context):
        return
    modes = {"exact", "contains", "startswith", "regex"}
    if not context.args or context.args[0].lower() not in modes:
        await update.effective_message.reply_text("အသုံးပြုပုံ: /setmode exact|contains|startswith")
        return
    set_setting(update.effective_chat.id, "match_mode", context.args[0].lower())
    await update.effective_message.reply_text("✅ Keyword စစ်နည်း ပြောင်းပြီးပါပြီ။")


async def set_chance(update, context):
    if not await require_admin(update, context):
        return
    if not context.args or not context.args[0].isdigit() or not 0 <= int(context.args[0]) <= 100:
        await update.effective_message.reply_text("အသုံးပြုပုံ: /setchance 80 (0-100)")
        return
    set_setting(update.effective_chat.id, "chance", int(context.args[0]))
    await update.effective_message.reply_text("🎯 Chance ကို " + context.args[0] + "% သတ်မှတ်ပြီးပါပြီ။")


async def set_cooldown(update, context):
    if not await require_admin(update, context):
        return
    if not context.args or not context.args[0].isdigit() or not 0 <= int(context.args[0]) <= 3600:
        await update.effective_message.reply_text("အသုံးပြုပုံ: /setcooldown 5 (စက္ကန့်)")
        return
    set_setting(update.effective_chat.id, "cooldown", int(context.args[0]))
    await update.effective_message.reply_text("⏱️ Cooldown သတ်မှတ်ပြီးပါပြီ။")


async def set_lang(update, context):
    if not await require_admin(update, context):
        return
    if not context.args or context.args[0].lower() not in ("my", "en", "both"):
        await update.effective_message.reply_text("အသုံးပြုပုံ: /setlang my|en|both")
        return
    set_setting(update.effective_chat.id, "language", context.args[0].lower())
    await update.effective_message.reply_text(
        "🌐 Help language: " + {"my": "မြန်မာ", "en": "English", "both": "မြန်မာ + English"}[context.args[0].lower()]
        + " သတ်မှတ်ပြီးပါပြီ။ /help ကို ပြန်ဖွင့်ကြည့်ပါ။"
    )


async def set_priority(update, context):
    if not await require_admin(update, context):
        return
    raw = update.effective_message.text.partition(" ")[2].strip()
    if "|" not in raw:
        await update.effective_message.reply_text("အသုံးပြုပုံ: /setpriority 5 | 20")
        return
    left, right = (x.strip() for x in raw.split("|", 1))
    if not left.isdigit() or not right.lstrip("-").isdigit() or not -100 <= int(right) <= 100:
        await update.effective_message.reply_text("ID မှန်ကန်စွာထည့်ပြီး Priority ကို -100 မှ 100 အတွင်းထားပါ။")
        return
    with db() as conn:
        cur = conn.execute("UPDATE replies SET priority=? WHERE id=? AND chat_id=?", (int(right), int(left), update.effective_chat.id))
    await update.effective_message.reply_text("⭐ Priority ပြောင်းပြီးပါပြီ။" if cur.rowcount else "ဒီ ID ကို မတွေ့ပါဘူး။")


async def set_group_cooldown(update, context):
    if not await require_admin(update, context):
        return
    if not context.args or not context.args[0].isdigit() or not 0 <= int(context.args[0]) <= 3600:
        await update.effective_message.reply_text("အသုံးပြုပုံ: /setgroupcooldown 10 (0-3600)")
        return
    set_setting(update.effective_chat.id, "group_cooldown", int(context.args[0]))
    await update.effective_message.reply_text("⏱️ Group Cooldown သတ်မှတ်ပြီးပါပြီ။")


async def set_flood(update, context):
    if not await require_admin(update, context):
        return
    if not context.args or not context.args[0].isdigit() or not 0 <= int(context.args[0]) <= 30:
        await update.effective_message.reply_text("အသုံးပြုပုံ: /setflood 6 (0=OFF၊ 1-30)")
        return
    set_setting(update.effective_chat.id, "flood_limit", int(context.args[0]))
    await update.effective_message.reply_text("🛡️ Flood protection ပြင်ဆင်ပြီးပါပြီ။")


async def set_welcome(update, context):
    if not await require_admin(update, context):
        return
    if not context.args or context.args[0].lower() not in ("on", "off"):
        await update.effective_message.reply_text("အသုံးပြုပုံ: /setwelcome on|off")
        return
    enabled = int(context.args[0].lower() == "on")
    set_setting(update.effective_chat.id, "welcome_enabled", enabled)
    await update.effective_message.reply_text("👋 Welcome ဖွင့်ပြီးပါပြီ။" if enabled else "Welcome ပိတ်ပြီးပါပြီ။")


async def set_goodbye(update, context):
    if not await require_admin(update, context):
        return
    if not context.args or context.args[0].lower() not in ("on", "off"):
        await update.effective_message.reply_text("အသုံးပြုပုံ: /setgoodbye on|off")
        return
    enabled = int(context.args[0].lower() == "on")
    set_setting(update.effective_chat.id, "goodbye_enabled", enabled)
    await update.effective_message.reply_text("🚪 Goodbye ဖွင့်ပြီးပါပြီ။" if enabled else "🚪 Goodbye ပိတ်ပြီးပါပြီ။")


DEFAULT_WELCOME_TEXT = "🎉 မင်္ဂလာပါ {name} ရေ!\n💖 {chat} မှ နွေးထွေးစွာ ကြိုဆိုပါတယ်။\n👥 အဖွဲ့ဝင်အမှတ်: {count}\n📌 စည်းကမ်းများကို လိုက်နာပေးပါနော်။"
DEFAULT_GOODBYE_TEXT = "👋 {name} တစ်ယောက် Group မှ ထွက်ခွာသွားပါပြီ။\n💬 ပြန်လာချင်တဲ့အခါ တံခါးဖွင့်ထားပါတယ်။\n👥 ကျန်ရှိသူ: {count} ဦး"


def render_member_message(template, member, chat, count):
    username = ("@" + member.username) if getattr(member, "username", None) else "မရှိပါ"
    values = {
        "{name}": member.full_name or "မသိရှိသူ",
        "{username}": username,
        "{id}": str(member.id),
        "{chat}": chat.title or "Group",
        "{count}": str(max(0, count)),
    }
    result = template or ""
    for key, value in values.items():
        result = result.replace(key, value)
    return result[:4000]


async def set_member_message_text(update, context, kind):
    if not await require_admin(update, context):
        return
    msg = update.effective_message
    value = msg.text.partition(" ")[2].strip()
    if not value:
        command = "/setwelcometext" if kind == "welcome" else "/setgoodbyetext"
        await msg.reply_text(
            f"အသုံးပြုပုံ: {command} သင့်စာသား\n\n"
            "အသုံးပြုနိုင်သော အစားထိုးစာလုံးများ:\n"
            "{name} — ဝင်လာ/ထွက်သွားသူအမည်\n"
            "{username} — Telegram Username\n"
            "{id} — User ID\n"
            "{chat} — Group အမည်\n"
            "{count} — လက်ရှိ Member အရေအတွက်\n\n"
            "စာသားပြင်ရန် Command နောက်မှာ စာသားရေးပို့ပါ။"
        )
        return
    if len(value) > 3500:
        await msg.reply_text("စာသားသည် ၃၅၀၀ စာလုံးထက် မကျော်ရပါ။")
        return
    column = "welcome_text" if kind == "welcome" else "goodbye_text"
    set_setting(update.effective_chat.id, column, value)
    await msg.reply_text(
        ("🎉 Welcome" if kind == "welcome" else "🚪 Goodbye")
        + " စာသားအသစ်ကို သိမ်းပြီးပါပြီ။\n"
        + "စမ်းကြည့်ရန်: /" + ("welcomepreview" if kind == "welcome" else "goodbyepreview")
    )


async def preview_member_message(update, context, kind):
    if not await require_admin(update, context):
        return
    chat = update.effective_chat
    user = update.effective_user
    settings = get_settings(chat.id)
    column = "welcome_text" if kind == "welcome" else "goodbye_text"
    sample_count = 101 if kind == "welcome" else 100
    rendered = render_member_message(settings[column], user, chat, sample_count)
    await update.effective_message.reply_text(
        ("🎉 Welcome Preview\n\n" if kind == "welcome" else "🚪 Goodbye Preview\n\n")
        + rendered
    )


async def reset_member_message_text(update, context, kind):
    if not await require_admin(update, context):
        return
    column = "welcome_text" if kind == "welcome" else "goodbye_text"
    default = DEFAULT_WELCOME_TEXT if kind == "welcome" else DEFAULT_GOODBYE_TEXT
    set_setting(update.effective_chat.id, column, default)
    await update.effective_message.reply_text("✅ မူလစာသားကို ပြန်ထားပြီးပါပြီ။")


async def member_update(update, context):
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not is_group(chat):
        return
    # Keep an explicit trace so missed Telegram service updates can be diagnosed in Render logs.
    if msg.new_chat_members:
        logger.info("New-member service update received: chat_id=%s count=%s", chat.id, len(msg.new_chat_members))
        try:
            await track_join_raid(context.bot, chat, msg.new_chat_members)
        except Exception:
            logger.exception("Anti-raid join tracking failed: chat_id=%s", chat.id)
        for joined_member in msg.new_chat_members:
            try:
                await verify_new_member(context.bot, chat, joined_member)
            except Exception:
                logger.exception("Member verification setup failed: chat_id=%s user_id=%s", chat.id, joined_member.id)
    if msg.left_chat_member:
        logger.info("Left-member service update received: chat_id=%s user_id=%s", chat.id, msg.left_chat_member.id)
    try:
        settings = get_settings(chat.id)
        if msg.new_chat_members and settings["welcome_enabled"]:
            for member in msg.new_chat_members:
                if not member.is_bot:
                    try:
                        count = await context.bot.get_chat_member_count(chat.id)
                    except TelegramError:
                        logger.exception("Could not get member count for welcome: chat_id=%s", chat.id)
                        count = 0
                    rendered = render_member_message(settings["welcome_text"], member, chat, count)
                    await msg.reply_text(rendered)
                    logger.info("Welcome message sent: chat_id=%s user_id=%s", chat.id, member.id)
        if msg.left_chat_member and settings["goodbye_enabled"] and not msg.left_chat_member.is_bot:
            try:
                count = await context.bot.get_chat_member_count(chat.id)
            except TelegramError:
                logger.exception("Could not get member count for goodbye: chat_id=%s", chat.id)
                count = 0
            rendered = render_member_message(settings["goodbye_text"], msg.left_chat_member, chat, count)
            await msg.reply_text(rendered)
            logger.info("Goodbye message sent: chat_id=%s user_id=%s", chat.id, msg.left_chat_member.id)
    except Exception:
        logger.exception("Welcome/Goodbye handler failed: chat_id=%s", chat.id)


async def bot_membership_update(update, context):
    """Notify only the configured Bot Owner when this bot joins or is promoted."""
    change = update.my_chat_member
    if not change or not OWNER_ID:
        return
    chat = change.chat
    if not is_group(chat):
        return
    old_status = change.old_chat_member.status
    new_status = change.new_chat_member.status
    joined = old_status in ("left", "kicked") and new_status in ("member", "administrator")
    promoted = old_status in ("member", "restricted") and new_status == "administrator"
    demoted = old_status == "administrator" and new_status == "member"
    removed = old_status in ("member", "administrator") and new_status in ("left", "kicked")
    if not (joined or promoted or demoted or removed):
        return

    actor = change.from_user
    if joined or promoted:
        with db() as conn:
            conn.execute(
                "INSERT INTO known_groups(chat_id,title,first_seen,active) VALUES(?,?,?,1) "
                "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title,active=1",
                (chat.id, chat.title or "", time.time()),
            )
    if removed:
        with db() as conn:
            conn.execute("UPDATE known_groups SET active=0 WHERE chat_id=?", (chat.id,))
        try:
            await context.bot.send_message(
                OWNER_ID,
                f"⚠️ Bot ကို Group မှ ဖယ်ရှားလိုက်ပါပြီ။\nGroup: {chat.title or 'Unknown'}\nGroup ID: {chat.id}\nလုပ်ဆောင်သူ: {actor.full_name} ({actor.id})",
            )
        except TelegramError:
            logger.exception("Could not notify Bot Owner about bot removal")
        return
    if demoted:
        try:
            await context.bot.send_message(
                OWNER_ID,
                f"⚠️ Bot ကို Group Admin အဖြစ်မှ ဖြုတ်လိုက်ပါပြီ။\nGroup: {chat.title or 'Unknown'}\nGroup ID: {chat.id}\nလုပ်ဆောင်သူ: {actor.full_name} ({actor.id})",
            )
        except TelegramError:
            logger.exception("Could not notify Bot Owner about bot demotion")
        return
    bot_member = change.new_chat_member
    admin_text = "Admin" if new_status == "administrator" else "Admin မဟုတ်သေးပါ"
    group_link = "မရနိုင်သေးပါ (Private Group သို့မဟုတ် Link မရနိုင်)"
    try:
        if chat.username:
            group_link = "https://t.me/" + chat.username
        elif new_status == "administrator":
            invite = await context.bot.create_chat_invite_link(chat.id, name="Bot Owner group notice")
            group_link = invite.invite_link
    except TelegramError:
        pass

    creator_text = "မရနိုင်သေးပါ"
    try:
        admins = await context.bot.get_chat_administrators(chat.id)
        creator = next((m.user for m in admins if m.status == "creator"), None)
        if creator:
            creator_text = f"{creator.full_name} (ID: {creator.id})"
    except TelegramError:
        pass

    actor_text = f"{actor.full_name} (ID: {actor.id})" if actor else "မသိရှိနိုင်ပါ"
    message = (
        "🆕 Bot ကို Group အသစ်ထဲ ထည့်သွင်းလိုက်ပါပြီ။\n\n"
        f"📌 Group: {chat.title or 'Unknown'}\n"
        f"🆔 Group ID: {chat.id}\n"
        f"🔗 Group Link: {group_link}\n"
        f"👑 Group Owner: {creator_text}\n"
        f"➕ Bot ထည့်သူ: {actor_text}\n"
        f"🤖 Bot Status: {admin_text}\n\n"
        "ဤအသိပေးချက်ကို Bot Owner ထံသို့သာ ပို့ထားပါသည်။"
    )
    try:
        await context.bot.send_message(chat_id=OWNER_ID, text=message, disable_web_page_preview=True)
    except TelegramError:
        logger.exception("Could not notify Bot Owner about new group")


async def reply_settings(update, context):
    if not await require_admin(update, context):
        return
    s = get_settings(update.effective_chat.id)
    await update.effective_message.reply_text(
        "⚙️ Group Settings\n"
        + "Auto Reply: " + ("ON" if s["enabled"] else "OFF") + "\n"
        + "Chance: " + str(s["chance"]) + "%\n"
        + "Cooldown: " + str(s["cooldown"]) + " sec\n"
        + "Match: " + s["match_mode"] + "\n"
        + "Language: " + s["language"] + "\n"
        + "Learning: ALWAYS ON 🧠\n"
        + "Learning threshold: " + str(get_learning_settings(update.effective_chat.id)["threshold"]) + "%"
    )


async def stats(update, context):
    if not await require_admin(update, context):
        return
    with db() as conn:
        count = conn.execute("SELECT COUNT(*) n FROM replies WHERE chat_id=?", (update.effective_chat.id,)).fetchone()["n"]
        hits = conn.execute("SELECT COALESCE(SUM(hits),0) n FROM replies WHERE chat_id=?", (update.effective_chat.id,)).fetchone()["n"]
        top = conn.execute("SELECT keyword,hits FROM replies WHERE chat_id=? ORDER BY hits DESC LIMIT 5", (update.effective_chat.id,)).fetchall()
    top_text = "\n".join(f'{r["keyword"]}: {r["hits"]} ကြိမ်' for r in top) or "မရှိသေးပါ"
    await update.effective_message.reply_text(f"📊 Group Statistics\nReply စည်းမျဉ်း: {count} ခု\nပို့ပြီးအကြိမ်: {hits}\n\n🏆 လူသုံးများသော Keyword\n{top_text}")


def build_group_panel(chat_id):
    settings = get_settings(chat_id)
    security = get_security(chat_id)
    moderation = get_moderation_settings(chat_id)
    state = lambda value: "🟢 ON" if value else "🔴 OFF"
    keyboard = [
        [InlineKeyboardButton("📚 Reply စာရင်း", callback_data="panel:list"),
         InlineKeyboardButton("📊 Stats", callback_data="panel:stats")],
        [InlineKeyboardButton("💬 Auto Reply " + state(settings["enabled"]), callback_data="panel:on" if not settings["enabled"] else "panel:off")],
        [InlineKeyboardButton("👋 Welcome " + state(settings["welcome_enabled"]), callback_data="panel:welcome"),
         InlineKeyboardButton("🚪 Goodbye " + state(settings["goodbye_enabled"]), callback_data="panel:goodbye")],
        [InlineKeyboardButton("🛡️ Security " + state(security["enabled"]), callback_data="panel:security"),
         InlineKeyboardButton("🔗 Anti-link " + state(security["anti_link"]), callback_data="panel:antilink")],
        [InlineKeyboardButton("🚫 Anti-spam " + state(security["anti_spam"]), callback_data="panel:antispam"),
         InlineKeyboardButton("🔞 Adult Filter " + state(moderation["adult_filter"]), callback_data="panel:adult")],
        [InlineKeyboardButton("🛡️ Security Center", callback_data="panel:securitycenter"),
         InlineKeyboardButton("👥 Member Safety", callback_data="panel:membersafety")],
        [InlineKeyboardButton("🔒 Lock & Filter", callback_data="panel:lockfilter"),
         InlineKeyboardButton("⚖️ Punishment", callback_data="panel:punishment")],
        [InlineKeyboardButton("👮 Admin Tools", callback_data="panel:admintools"),
         InlineKeyboardButton("📜 Security Logs", callback_data="panel:securitylogs")],
        [InlineKeyboardButton("🔗 Allowed Links", callback_data="panel:allowlinks"),
         InlineKeyboardButton("⚠️ Warn Settings", callback_data="panel:warnsettings")],
        [InlineKeyboardButton("🎮 Group Games " + state(games_enabled(chat_id)), callback_data="panel:game")],
        [InlineKeyboardButton("⚙️ Settings", callback_data="panel:settings"),
         InlineKeyboardButton("❔ Help", callback_data="panel:help")],
    ]
    text = (
        "💎 𝗣𝗥𝗢 𝗥𝗘𝗣𝗟𝗬 — 𝗚𝗥𝗢𝗨𝗣 𝗖𝗢𝗡𝗧𝗥𝗢𝗟\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "👥 " + (str(chat_id)) + "\n"
        "အောက်ပါခလုတ်များဖြင့် Group စနစ်ကို ထိန်းချုပ်ပါ။\n\n"
        "🟢 ON = ဖွင့်ထားသည်   🔴 OFF = ပိတ်ထားသည်\n"
        "မှတ်ချက် — Anti-link / Anti-spam အလုပ်လုပ်ရန် Security ကို ON ထားပါ။"
    )
    return text, InlineKeyboardMarkup(keyboard)


async def panel(update, context):
    if not await require_admin(update, context):
        return
    text, keyboard = build_group_panel(update.effective_chat.id)
    await update.effective_message.reply_text(text, reply_markup=keyboard)


async def panel_callback(update, context):
    q = update.callback_query
    if not q or not q.message:
        if q:
            await q.answer("ဒီ Panel ကို Group ထဲမှာ ပြန်ဖွင့်ပါ။", show_alert=True)
        return
    chat = q.message.chat
    user = q.from_user
    if OWNER_ID and user.id == OWNER_ID:
        allowed = True
    elif is_group(chat):
        try:
            member = await context.bot.get_chat_member(chat.id, user.id)
            allowed = member.status in ("administrator", "creator")
        except TelegramError:
            allowed = False
    else:
        allowed = False
    if not allowed:
        await q.answer("Group Admin များသာ အသုံးပြုနိုင်ပါတယ်။", show_alert=True)
        return

    action = q.data.split(":", 1)[1]
    await q.answer()
    if action in ("on", "off"):
        set_setting(chat.id, "enabled", int(action == "on"))
    elif action in ("welcome", "goodbye"):
        key = "welcome_enabled" if action == "welcome" else "goodbye_enabled"
        current = get_settings(chat.id)[key]
        set_setting(chat.id, key, int(not current))
    elif action in ("security", "antilink", "antispam"):
        key = {"security": "enabled", "antilink": "anti_link", "antispam": "anti_spam"}[action]
        current = get_security(chat.id)[key]
        set_security(chat.id, key, int(not current))
    elif action == "adult":
        current = get_moderation_settings(chat.id)["adult_filter"]
        set_moderation_setting(chat.id, "adult_filter", int(not current))
    elif action == "game":
        set_games_enabled(chat.id, not games_enabled(chat.id))
    elif action == "securitycenter":
        sec = get_security(chat.id)
        mod = get_moderation_settings(chat.id)
        from protection_suite import _settings as get_protection_settings
        pro = get_protection_settings(chat.id)
        body = (
            "🛡️ SECURITY CENTER\n━━━━━━━━━━━━━━━━━━━━\n"
            f"Master Security: {'ON' if sec['enabled'] else 'OFF'}\n"
            f"Anti-Link: {'ON' if sec['anti_link'] else 'OFF'}\n"
            f"Anti-Spam: {'ON' if sec['anti_spam'] else 'OFF'}\n"
            f"Pro Protection: {'ON' if pro['enabled'] else 'OFF'}\n"
            f"Flood / CAPS / Emoji / Scam / Rapid Edit: "
            f"{pro['anti_flood']} / {pro['anti_caps']} / {pro['anti_emoji']} / {pro['anti_scam']} / {pro['edit_guard']}\n"
            f"Adult Text Filter: {'ON' if mod['adult_filter'] else 'OFF'}\n\n"
            "/protection status — အခြေအနေကြည့်ရန်\n"
            "/protection on|off — Master Protection\n"
            "/protection flood|caps|emoji|scam|edit on|off\n"
            "/memberaccess allow|deny|remove USER_ID [reason]\n"
            "/emergency on|off|status — Group Lockdown"
        )
        await q.edit_message_text(body, reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🛡️ Master ON/OFF", callback_data="panel:security")],
            [InlineKeyboardButton("🔗 Anti-Link", callback_data="panel:antilink"),
             InlineKeyboardButton("🚫 Anti-Spam", callback_data="panel:antispam")],
            [InlineKeyboardButton("🔞 Adult Filter", callback_data="panel:adult")],
            [InlineKeyboardButton("⬅️ Main Menu", callback_data="panel:back")],
        ]))
        return
    elif action == "membersafety":
        sec = get_security(chat.id)
        body = (
            "👥 MEMBER SAFETY\n━━━━━━━━━━━━━━━━━━━━\n"
            f"Anti-Nuke Alert Threshold: {sec['raid_limit']} actions / 60 sec\n\n"
            "/setraidlimit 3 — သတိပေးအဆင့်ပြင်ရန်\n"
            "/rules — Group စည်းကမ်းကြည့်ရန်\n"
            "/setrules စည်းကမ်းစာသား — စည်းကမ်းသတ်မှတ်ရန်\n\n"
            "/raidguard status — Join-Raid အခြေအနေ\n"
            "/raidguard 8 60 — 60 စက္ကန့်အတွင်း 8 ယောက်ဝင်လျှင် Alert\n"
            "/raidguard on|off — Anti-Raid ဖွင့်/ပိတ်\n"
            "/verify status — Member Verification အခြေအနေ\n"
            "/verify on|off — Join Verification ဖွင့်/ပိတ်\n"
            "/verifytime 120 — Verify လုပ်ရန် အချိန်သတ်မှတ်\n"
            "/verifypending — Pending Member စာရင်း / Admin Approve\n"
            "/securitylogs 10 — နောက်ဆုံး Security Events\n"
            "/securityhealth — Bot Admin Permission စစ်ရန်\n"
            "/reportrisk — Report Command Abuse Risk မှတ်တမ်းကြည့်ရန်\n"
            "Possible Fake Admin Alert: Role-like name များကို Admin စစ်ဆေးရန် သတိပေးမည် (Auto-Ban မလုပ်ပါ)\n"
            "/reports — Open Reports ကြည့်ရန်\n\n"
            "CAPTCHA: ဂဏန်းပေါင်းမေးခွန်း ၄ ခုရွေးချယ်မှု။ ၅ ကြိမ်မှားလျှင် Admin Review သို့ပို့မည်။\n"
            "မှတ်ချက်: Verification မအောင်မြင်လျှင် Auto-Ban မလုပ်ပါ။"
        )
        await q.edit_message_text(body, reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("⬅️ Main Menu", callback_data="panel:back")],
        ]))
        return
    elif action == "lockfilter":
        body = (
            "🔒 LOCK & FILTER\n━━━━━━━━━━━━━━━━━━━━\n"
            "/lock — Group စာပို့ခွင့်အားလုံး Lock\n"
            "/unlock — Group စာပို့ခွင့် ပြန်ဖွင့်\n"
            "/medialocks — Media Lock အခြေအနေ\n"
            "/contentlock contact|location|poll|game on|off — အပို Lock များ\n"
            "/forwardlock on|off|status — Forward စာများပိတ်/ဖွင့်\n"
            "/servicemsg join|leave|pin on|off — Service Notice ထိန်းချုပ်ရန်\n"
            "/medialock photo|video|sticker|gif|voice|audio|document|video_note on|off\n"
            "/addfilterword စာသား — Blocked word ထည့်ရန်\n"
            "/listfilterwords — Filter စာရင်း\n"
            "/delfilterword ID — Filter ဖယ်ရန်\n"
            "/allowlink domain.com — ခွင့်ပြု Domain\n"
            "/allowedlinks — Domain စာရင်း\n"
            "/disallowlink domain.com — Domain ဖယ်ရန်\n\n"
            "Media Lock ကို အမျိုးအစားအလိုက် သီးခြားပိတ်နိုင်ပါတယ်။\n"
            "Emergency Lockdown: /emergency on|off (မူလ Permission ပြန်ထားပေးမည်)\n"
            "Content Lock: Contact / Location / Poll / Game"
        )
        await q.edit_message_text(body, reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("⬅️ Main Menu", callback_data="panel:back")],
        ]))
        return
    elif action == "punishment":
        cfg = get_moderation_settings(chat.id)
        body = (
            "⚖️ PUNISHMENT CENTER\n━━━━━━━━━━━━━━━━━━━━\n"
            f"Warn Limit: {cfg['warn_limit']}\n"
            f"Warn Action: {cfg['warn_action']}\n"
            f"Mute Duration: {cfg['mute_seconds']} seconds\n\n"
            "/warn — Reply လုပ်ပြီး Warn ပေးရန်\n"
            "/warns — Warn History\n"
            "/resetwarn — Warn ရှင်းရန်\n"
            "/tempban 10m|2h|1d — Reply လုပ်ထားသော User ကို ယာယီ Ban\n"
            "/unban — Reply လုပ်ထားသော User ကို Unban (သို့) /unban USER_ID\n"
            "/setwarnlimit 3 — Warn limit\n"
            "/setwarnaction mute|kick|ban — Auto action\n"
            "Deleted-message panel: Warn / Mute 1h / Ban"
        )
        await q.edit_message_text(body, reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("⚠️ Warn Settings", callback_data="panel:warnsettings")],
            [InlineKeyboardButton("⬅️ Main Menu", callback_data="panel:back")],
        ]))
        return
    elif action == "admintools":
        body = (
            "👮 ADMIN TOOLS\n━━━━━━━━━━━━━━━━━━━━\n"
            "• Group Admin စစ်ဆေးမှု\n"
            "• Action Button နှိပ်သူကို ပြန်လည်စစ်ဆေးမှု\n"
            "• Bot Owner / Group Admin ကာကွယ်မှု\n"
            "• Group တစ်ခုချင်းစီ သီးခြား Setting\n\n"
            "• Report Abuse Risk စောင့်ကြည့်မှု — /reportrisk\n"
            "• Open Reports စစ်ဆေးရန် — /reports /closereport ID\n\n"
            "Bot ကို Delete Messages နှင့် Restrict Members permission ပေးထားပါ။"
        )
        await q.edit_message_text(body, reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("⬅️ Main Menu", callback_data="panel:back")],
        ]))
        return
    elif action == "securitylogs":
        with db() as conn:
            warning_count = conn.execute("SELECT COUNT(*) n FROM warnings WHERE chat_id=? AND active=1", (chat.id,)).fetchone()["n"]
            recent_warnings = conn.execute("SELECT user_id,reason FROM warnings WHERE chat_id=? ORDER BY id DESC LIMIT 5", (chat.id,)).fetchall()
            raid_count = conn.execute("SELECT COUNT(*) n FROM raid_actions WHERE chat_id=? AND created_at>?", (chat.id, time.time()-86400)).fetchone()["n"]
            audit_rows = conn.execute("SELECT event_type,target_id,details FROM security_audit_logs WHERE chat_id=? ORDER BY id DESC LIMIT 5", (chat.id,)).fetchall()
        rows = [f"• {r['event_type']} · User {r['target_id']}: {r['details']}" for r in audit_rows]
        body = ("📜 SECURITY LOGS\n━━━━━━━━━━━━━━━━━━━━\n"
                f"Active Warnings: {warning_count}\n"
                f"Anti-Nuke events (24h): {raid_count}\n\n"
                + ("\n".join(rows) if rows else "Security Audit မှတ်တမ်း မရှိသေးပါ။")
                + "\n\nအသေးစိတ်: /securitylogs 10\nရှာရန်: /securitylogs search keyword\nCSV ထုတ်ရန်: /securitylogs export 200")
        await q.edit_message_text(body, reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("⬅️ Main Menu", callback_data="panel:back")],
        ]))
        return
    elif action == "allowlinks":
        domains = list_allowed_domains(chat.id)
        body = "\n".join("• " + d for d in domains) or "ခွင့်ပြုထားသော Domain မရှိသေးပါ။"
        await q.edit_message_text("🔗 ALLOWED LINK DOMAINS\n━━━━━━━━━━━━━━━━━━━━\n" + body + "\n\n/allowlink example.com\n/disallowlink example.com\n/allowedlinks", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Group Panel", callback_data="panel:back")]]))
        return
    elif action == "warnsettings":
        cfg = get_moderation_settings(chat.id)
        body = f'Warn Limit: {cfg["warn_limit"]}\nAction: {cfg["warn_action"]}\nMute: {cfg["mute_seconds"]} seconds\nAdult Filter: {"ON" if cfg["adult_filter"] else "OFF"}'
        await q.edit_message_text("⚠️ WARN & MODERATION SETTINGS\n━━━━━━━━━━━━━━━━━━━━\n" + body + "\n\n/setwarnlimit 3\n/setwarnaction mute|kick|ban\n/adultfilter on|off", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Group Panel", callback_data="panel:back")]]))
        return
    elif action == "list":
        with db() as conn:
            rows = conn.execute("SELECT id,keyword,media_type FROM replies WHERE chat_id=? ORDER BY id DESC LIMIT 30", (chat.id,)).fetchall()
        body = "\n".join(f'{r["id"]}. {r["keyword"]} [{r["media_type"]}]' for r in rows) or "Reply မရှိသေးပါ။"
        await q.edit_message_text("📚 𝗚𝗥𝗢𝗨𝗣 𝗥𝗘𝗣𝗟𝗬 𝗟𝗜𝗦𝗧\n━━━━━━━━━━━━━━━━━━━━\n" + body)
        return
    elif action == "stats":
        with db() as conn:
            n = conn.execute("SELECT COUNT(*) n FROM replies WHERE chat_id=?", (chat.id,)).fetchone()["n"]
            hits = conn.execute("SELECT COALESCE(SUM(hits),0) n FROM replies WHERE chat_id=?", (chat.id,)).fetchone()["n"]
        await q.edit_message_text(f"📊 𝗚𝗥𝗢𝗨𝗣 𝗦𝗧𝗔𝗧𝗦\n━━━━━━━━━━━━━━━━━━━━\n📚 Reply Rules: {n}\n⚡ Total Replies: {hits}")
        return
    elif action == "settings":
        s = get_settings(chat.id)
        sec = get_security(chat.id)
        mod = get_moderation_settings(chat.id)
        await q.edit_message_text(
            "⚙️ 𝗚𝗥𝗢𝗨𝗣 𝗦𝗘𝗧𝗧𝗜𝗡𝗚𝗦\n━━━━━━━━━━━━━━━━━━━━\n"
            f'Auto Reply: {s["enabled"]}\nChance: {s["chance"]}%\n'
            f'User Cooldown: {s["cooldown"]}s\nGroup Cooldown: {s["group_cooldown"]}s\n'
            f'Flood Limit: {s["flood_limit"]}\nMatch: {s["match_mode"]}\nLanguage: {s["language"]}\n'
            f'Security: {sec["enabled"]} | Anti-link: {sec["anti_link"]} | Anti-spam: {sec["anti_spam"]}\n'
            f'Adult Filter: {mod["adult_filter"]}\nWelcome: {s["welcome_enabled"]} | Goodbye: {s["goodbye_enabled"]}',
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Group Panel", callback_data="panel:back")]])
        )
        return
    elif action == "help":
        await q.edit_message_text("❔ Group Admin Help\n/panel — Control Panel\n/setrules — Set rules\n/rules — View rules\n/lock /unlock — Lock controls\n/warn — Warn a replied member\n/reports — View reports")
        return
    elif action == "back":
        pass

    text, keyboard = build_group_panel(chat.id)
    await q.edit_message_text(text, reply_markup=keyboard)


async def import_sqlite_command(update, context):
    user = update.effective_user
    msg = update.effective_message
    if not user or user.id != OWNER_ID:
        await msg.reply_text("⛔ Bot Owner သာ SQLite Backup တင်သွင်းနိုင်ပါတယ်။")
        return
    source = msg.reply_to_message
    document = source.document if source else None
    if not document:
        await msg.reply_text("SQLite Backup ဖိုင်ကို Bot ဆီ ပို့ပြီး အဲဒီဖိုင်ကို Reply လုပ်ကာ /importsqlite ပို့ပါ။")
        return
    filename = (document.file_name or "").lower()
    if not filename.endswith((".db", ".sqlite", ".sqlite3")):
        await msg.reply_text("❌ .db, .sqlite သို့မဟုတ် .sqlite3 ဖိုင်သာ လက်ခံပါတယ်။")
        return
    if update.effective_chat.type != "private":
        await msg.reply_text("လုံခြုံရေးအတွက် Bot Owner ရဲ့ Private Chat ထဲကနေသာ Import လုပ်ပါ။")
        return
    try:
        # Reuse an already-downloaded backup after a failed attempt; never overwrite it.
        if not DB_PATH.exists():
            telegram_file = await context.bot.get_file(document.file_id)
            await telegram_file.download_to_drive(custom_path=str(DB_PATH))
        result = migrate_sqlite_once()
        if result.get("status") == "imported":
            details = chr(10).join(f"{name}: {count}" for name, count in result.get("tables", {}).items())
            await msg.reply_text("✅ SQLite Data ကို PostgreSQL ထဲ ပြောင်းသွင်းပြီးပါပြီ။" + chr(10) + (details or "Table Data မတွေ့ပါ။"))
        elif result.get("status") == "already_done":
            await msg.reply_text("ℹ️ SQLite Data ကို အရင်က ပြောင်းသွင်းပြီးသားပါ။")
        else:
            await msg.reply_text("❌ Import မလုပ်နိုင်ပါ။ " + str(result.get("reason", "Unknown error")))
    except Exception:
        logger.exception("SQLite import failed")
        await msg.reply_text("❌ SQLite Import မအောင်မြင်ပါ။ Render Logs ကို စစ်ဆေးပါ။")


async def backup(update, context):
    user = update.effective_user
    msg = update.effective_message
    if not user or user.id != OWNER_ID:
        await msg.reply_text("⛔ Bot Owner သာ Database Backup ယူနိုင်ပါတယ်။")
        return
    if update.effective_chat.type != "private":
        await msg.reply_text("🔐 လုံခြုံရေးအတွက် Bot ကို Private Chat မှာ /backup ပို့ပါ။")
        return
    try:
        data = BytesIO(export_database_json())
        data.name = "pro-reply-postgresql-backup.json"
        await context.bot.send_document(
            chat_id=OWNER_ID,
            document=data,
            filename=data.name,
            caption="🗄️ PostgreSQL Database Backup",
        )
    except Exception:
        logger.exception("Manual database backup failed")
        await msg.reply_text("❌ Database Backup မအောင်မြင်ပါ။ Render Logs ကို စစ်ဆေးပါ။")


async def automatic_backup(context):
    if not OWNER_ID:
        return
    try:
        data = BytesIO(export_database_json())
        data.name = "automatic-pro-reply-postgresql-backup.json"
        await context.bot.send_document(
            chat_id=OWNER_ID,
            document=data,
            filename=data.name,
            caption="🗄️ Automatic PostgreSQL database backup",
        )
    except Exception:
        logger.exception("Automatic backup failed")




async def learned_list_command(update, context):
    if not await require_admin(update, context):
        return
    total, rows = list_learned(update.effective_chat.id)
    if not rows:
        await update.effective_message.reply_text("🧠 သင်ယူထားသော စကားတွဲ မရှိသေးပါ။ အဖွဲ့ဝင်များက တစ်ဦး၏စာကို တစ်ဦး Reply ပြန်သည့်အခါ အလိုအလျောက် သင်ယူပါမယ်။")
        return
    lines = [f"🧠 သင်ယူထားသော စကားတွဲ ({total} ခု၊ နောက်ဆုံး 30 ခု)"]
    for row in rows:
        lines.append(f'{row["id"]}. {row["prompt"][:45]} → {row["response"][:45]} ({row["hits"]} ကြိမ်)')
    await update.effective_message.reply_text("\n".join(lines))


async def forget_learned_command(update, context):
    if not await require_admin(update, context):
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("အသုံးပြုပုံ: /forgetlearned 12")
        return
    deleted = delete_learned(update.effective_chat.id, int(context.args[0]))
    await update.effective_message.reply_text("🗑️ ဖျက်ပြီးပါပြီ။" if deleted else "ဒီ ID ကို မတွေ့ပါဘူး။")


async def set_learn_threshold(update, context):
    if not await require_admin(update, context):
        return
    if not context.args or not context.args[0].isdigit() or not 50 <= int(context.args[0]) <= 95:
        await update.effective_message.reply_text("အသုံးပြုပုံ: /setlearnthreshold 72 (50-95)")
        return
    set_learning_setting(update.effective_chat.id, "threshold", int(context.args[0]))
    await update.effective_message.reply_text("🎯 Learning တူညီမှုအဆင့်ကို " + context.args[0] + "% သတ်မှတ်ပြီးပါပြီ။")


async def code_create_command(update, context):
    user = update.effective_user
    msg = update.effective_message
    if not user or user.id != OWNER_ID:
        await msg.reply_text("⛔ Coin Code ဖန်တီးခွင့်ကို Bot Owner သာ ရရှိပါတယ်။")
        return
    if not context.args or not context.args[0].isdigit():
        await msg.reply_text(
            "💎 MYAE COIN CODE STUDIO\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "အသုံးပြုပုံ: /codecreate AMOUNT [USES] [EXPIRY_HOURS]\n\n"
            "ဥပမာများ:\n"
            "• /codecreate 5000 — လူတစ်ယောက်သာ ရယူနိုင်\n"
            "• /codecreate 5000 20 — လူ ၂၀ ရယူနိုင်\n"
            "• /codecreate 10000 50 24 — လူ ၅၀၊ ၂၄ နာရီအတွင်းသာ\n\n"
            "Code တစ်ခုကို User တစ်ယောက်လျှင် တစ်ကြိမ်သာ ရယူနိုင်ပါတယ်။\n"
            "ဖန်တီးပြီးတာနဲ့ Bot ရှိတဲ့ Group အားလုံးကို အလိုအလျောက် ပို့ပေးပါမယ်။"
        )
        return
    amount = int(context.args[0])
    uses = int(context.args[1]) if len(context.args) > 1 and context.args[1].isdigit() else (1 if len(context.args) == 1 else 0)
    expiry = int(context.args[2]) if len(context.args) > 2 and context.args[2].isdigit() else (0 if len(context.args) < 3 else -1)
    if not 1 <= amount <= 1_000_000_000 or not 1 <= uses <= 100_000 or not 0 <= expiry <= 8760:
        await msg.reply_text("❌ Amount 1–1,000,000,000၊ Uses 1–100,000၊ Expiry 0–8760 နာရီ အတွင်း ထည့်ပါ။")
        return
    try:
        code = create_coin_code(amount, uses, user.id, expiry)
    except Exception:
        logger.exception("Coin code creation failed")
        await msg.reply_text("❌ Coin Code ဖန်တီးမရပါ။ Database ကို စစ်ဆေးပါ။")
        return

    expiry_text = f"{expiry} နာရီ" if expiry else "သက်တမ်းမကုန်"
    announcement = (
        "✨ 𝗠𝗬𝗔𝗘 • GLOBAL COIN DROP ✨\n"
        "╭━━━━━━━━━━━━━━━━━━━━╮\n"
        f"💎 Reward: +{amount:,} COINS\n"
        f"🎟️ အသုံးပြုခွင့်: {uses:,} ယောက်\n"
        f"⏳ သက်တမ်း: {expiry_text}\n"
        "╰━━━━━━━━━━━━━━━━━━━━╯\n\n"
        "🎁 COIN REWARD CODE\n"
        f"<code>{code}</code>\n\n"
        "🎯 ရယူရန် အောက်က Command ကို ပို့ပါ။\n"
        f"<code>/redeem {code}</code>\n\n"
        "⚠️ လူဦးရေကန့်သတ်ချက် ပြည့်သွားရင် ရယူလို့မရတော့ပါဘူး။"
    )

    # Send the code to the chat where the owner created it, then to every
    # other group currently recorded as active in known_groups.
    try:
        await msg.reply_text(announcement, parse_mode="HTML")
    except TelegramError:
        logger.exception("Could not send coin code announcement to creator chat")
        return

    with db() as conn:
        groups = [row["chat_id"] for row in conn.execute(
            "SELECT chat_id FROM known_groups WHERE active=1"
        ).fetchall()]

    current_chat = update.effective_chat.id if update.effective_chat else None
    sent = 1 if current_chat in groups else 0
    failed = 0
    for chat_id in groups:
        if chat_id == current_chat:
            continue
        for attempt in range(3):
            try:
                await context.bot.send_message(chat_id=chat_id, text=announcement, parse_mode="HTML")
                sent += 1
                break
            except RetryAfter as exc:
                if attempt == 2:
                    failed += 1
                else:
                    await asyncio.sleep(float(exc.retry_after) + 0.5)
            except Forbidden:
                failed += 1
                with db() as conn:
                    conn.execute("UPDATE known_groups SET active=0 WHERE chat_id=?", (chat_id,))
                break
            except TelegramError:
                failed += 1
                logger.exception("Coin code broadcast failed for group %s", chat_id)
                break
        await asyncio.sleep(0.1)

    await msg.reply_text(
        "📡 𝗠𝗬𝗔𝗘 • GLOBAL COIN DROP REPORT\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"✅ ပို့နိုင်သော Group: {sent:,}\n"
        f"❌ မပို့နိုင်သော Group: {failed:,}\n"
        f"🎯 စာရင်းရှိ Active Group: {len(groups):,}\n\n"
        "Member များသည် /redeem CODE ဖြင့် Coin ရယူနိုင်ပါပြီ။"
    )


async def redeem_code_command(update, context):
    user = update.effective_user
    msg = update.effective_message
    if not user or not context.args:
        await msg.reply_text("🎁 Code ရယူရန်: /redeem MYAE-XXXX-XXXX-XXXX")
        return
    result = redeem_coin_code(context.args[0], user.id)
    if not result["ok"]:
        messages = {
            "invalid": "❌ ဒီ Coin Code ကို ရှာမတွေ့ပါ။ စာလုံး/နံပါတ် ပြန်စစ်ပါ။",
            "inactive": "⛔ ဒီ Code ကို ပိတ်ထားပါတယ်။",
            "expired": "⌛ ဒီ Code သက်တမ်းကုန်သွားပါပြီ။",
            "used_up": "🎟️ ဒီ Code အသုံးပြုခွင့် ပြည့်သွားပါပြီ။",
            "already": "⚠️ ဒီ Code ကို သင် အရင်က ရယူပြီးသားပါ။",
        }
        await msg.reply_text("💗 MYAE COIN REDEEM\n" + messages.get(result["reason"], "❌ Code အသုံးမပြုနိုင်ပါ။"))
        return
    await msg.reply_text(
        "🎉 𝗖𝗢𝗜𝗡 𝗖𝗢𝗗𝗘 𝗥𝗘𝗗𝗘𝗘𝗠𝗘𝗗! 🎉\n"
        "╭━━━━━━━━━━━━━━━━━━━━╮\n"
        f"💎 ရရှိသော Coin: +{result['amount']:,}\n"
        f"🪙 လက်ကျန် Coin: {result['balance']:,}\n"
        f"🎟️ Code ကျန်အသုံးပြုခွင့်: {result['remaining']:,}\n"
        "╰━━━━━━━━━━━━━━━━━━━━╯\n"
        "💗 မြအေးနဲ့ ဂိမ်းဆက်ဆော့လို့ရပါပြီ။ /games"
    )


async def code_revoke_command(update, context):
    user = update.effective_user
    msg = update.effective_message
    if not user or user.id != OWNER_ID:
        await msg.reply_text("⛔ Bot Owner သာ Code ပိတ်နိုင်ပါတယ်။")
        return
    if update.effective_chat.type != "private":
        await msg.reply_text("🔐 Private Chat မှာ /coderevoke CODE သုံးပါ။")
        return
    if not context.args:
        await msg.reply_text("အသုံးပြုပုံ: /coderevoke MYAE-XXXX-XXXX-XXXX")
        return
    ok = revoke_coin_code(context.args[0])
    await msg.reply_text("🛑 Coin Code ကို ပိတ်ပြီးပါပြီ။" if ok else "❌ အသုံးပြုနိုင်ဆဲ Code မတွေ့ပါ။")


async def code_stats_command(update, context):
    user = update.effective_user
    msg = update.effective_message
    if not user or user.id != OWNER_ID:
        await msg.reply_text("⛔ Bot Owner သာ စာရင်းကြည့်နိုင်ပါတယ်။")
        return
    stats = coin_code_stats()
    await msg.reply_text(
        "📊 MYAE COIN CODE STATISTICS\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🎟️ ဖန်တီးထားသော Code: {stats['total']:,}\n"
        f"🟢 အသုံးပြုနိုင်ဆဲ Code: {stats['active']:,}\n"
        f"👥 Redeem အကြိမ်: {stats['redeemed']:,}\n"
        f"💎 ဖြန့်ဝေပြီး Coin: {stats['coins_sent']:,}"
    )


def smart_conversation_reply(text):
    """Return a short, context-aware Burmese reply for clear conversational cues."""
    value = " ".join((text or "").casefold().split())
    intents = [
        (("မင်္ဂလာပါ", "ဟယ်လို", "hello", "hi ", "ဟိုင်း", "နေကောင်းလား"),
         ["မင်္ဂလာပါရှင် 💗 အားလုံးပဲ နေကောင်းကြလား။", "ဟယ်လိုပါ 🥰 မြအေးလည်း ဒီမှာရှိတယ်နော်။"]),
        (("ကျေးဇူး", "thank you", "thanks", "thx"),
         ["ရပါတယ်ရှင် 💗 ကူညီနိုင်လို့ ဝမ်းသာပါတယ်။", "အေးဆေးပါနော် 🥰"]),
        (("ပျင်း", "bored", "ပျင်းတယ်"),
         ["ပျင်းနေရင် Quiz လေးဖြေမလား 😄 /games မှာ ဂိမ်းတွေရှိတယ်နော်။", "ဒါဆို အားလုံးနဲ့ စကားပြောကြမယ်လေ 💗"]),
        (("ဟားဟား", "ဟာဟ", "😂", "🤣", "lol", "lmao"),
         ["ဟားဟား 😂 ဒီ Group က ပျော်စရာကြီးပဲနော်။", "အဲဒါတော့ ရယ်ရတယ်နော် 🤣"]),
        (("စိတ်ညစ်", "ဝမ်းနည်း", "sad", "စိတ်မကောင်း"),
         ["အဆင်မပြေတာရှိရင် ဖြည်းဖြည်းချင်း ပြောလို့ရပါတယ်နော် 💗", "အားတင်းထားပါနော်။ အားလုံး အဆင်ပြေလာမှာပါ 🫶"]),
        (("ဘာလုပ်", "ဘာတွေလုပ်", "what are you doing"),
         ["မြအေးက ဒီမှာ အားလုံးနဲ့ စကားပြောဖို့ စောင့်နေတာပါ 😄", "Group ကို စောင့်ကြည့်ပြီး ကူညီပေးနေတာပါရှင် 💗"]),
    ]
    for keywords, replies in intents:
        if any(word in value for word in keywords):
            return random.choice(replies)
    if "?" in value or "？" in value or "လား" in value or "ဘယ်လို" in value:
        return random.choice([
            "စိတ်ဝင်စားစရာ မေးခွန်းလေးပဲနော် 🤔 အဖွဲ့ဝင်တွေထဲမှာ သိတဲ့သူရှိလား။",
            "မြအေးလည်း သိချင်တယ်ရှင် 😄 ဘယ်သူဖြေပေးနိုင်မလဲ။",
        ])
    return None


async def gemini_chat_reply(message_text, replied_text=""):
    """Generate a concise Burmese/English group reply with Gemini; return None if unavailable."""
    if not GEMINI_API_KEY:
        return None

    prompt = message_text or ""
    if replied_text:
        prompt = (
            "The member is replying to this earlier message from the bot:\n"
            f"{replied_text[:1200]}\n\n"
            "The member's new message is:\n"
            f"{message_text[:2000]}"
        )

    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent"
    )
    payload = {
        "systemInstruction": {
            "parts": [{
                "text": (
                    "You are Mya Aye, a friendly Telegram group assistant. "
                    "Reply naturally and directly to the member. Use Burmese when "
                    "they write Burmese and English when they write English. "
                    "Keep replies concise, do not claim to be human, do not invent "
                    "facts, and do not repeat greetings unnecessarily."
                )
            }]
        },
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.75, "maxOutputTokens": 180},
    }

    try:
        async with httpx.AsyncClient(timeout=25.0) as client:
            response = await client.post(
                url,
                params={"key": GEMINI_API_KEY},
                json=payload,
            )
        if response.status_code != 200:
            logger.warning(
                "Gemini request failed with HTTP %s: %s",
                response.status_code,
                response.text[:500],
            )
            return None
        data = response.json()
        parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        answer = " ".join(
            part.get("text", "").strip()
            for part in parts
            if part.get("text", "").strip()
        ).strip()
        return answer[:3500] if answer else None
    except Exception:
        logger.exception("Gemini conversation request failed")
        return None


async def handle_text(update, context):

    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not msg.text or not is_group(chat) or not user or user.is_bot:
        return

    s = get_settings(chat.id)
    now = time.time()

    # AI replies only when a member addresses Mya Aye or replies to the bot.
    normalized_text = " ".join(msg.text.casefold().split())
    replied_to_bot = bool(
        msg.reply_to_message
        and msg.reply_to_message.from_user
        and context.bot.id == msg.reply_to_message.from_user.id
    )
    addressed_to_bot = "မြအေး" in normalized_text
    if addressed_to_bot or replied_to_bot:
        replied_text = (
            msg.reply_to_message.text or msg.reply_to_message.caption or ""
            if replied_to_bot else ""
        )
        smart_reply = await gemini_chat_reply(msg.text, replied_text)
        if not smart_reply:
            smart_reply = (
                "ဟုတ်ကဲ့ရှင် 💗 မြအေး နားထောင်နေပါတယ်။ ဆက်ပြောပါနော်။"
                if replied_to_bot else
                "ရှင်၊ မြအေး ဒီမှာရှိပါတယ်။ ဘာကူညီပေးရမလဲ။"
            )
        await msg.reply_text(smart_reply, reply_to_message_id=msg.message_id)
        SMART_CHAT_LAST_REPLY[chat.id] = now
        SMART_USER_LAST_REPLY[(chat.id, user.id)] = now
        return

    limit = int(s.get("flood_limit", 0))
    if s["enabled"] and limit:
        queue = FLOOD_TRACKER[(chat.id, user.id)]
        while queue and now - queue[0] > 8:
            queue.popleft()
        queue.append(now)
        if len(queue) > limit:
            return
    learning = get_learning_settings(chat.id)
    try:
        # Keep learning even when automatic replies are switched off.
        replied_user = msg.reply_to_message.from_user if msg.reply_to_message else None
        if not msg.text.startswith("/"):
            record_conversation(
                chat.id, user.id, msg.message_id, msg.text,
                reply_to_message_id=(msg.reply_to_message.message_id if msg.reply_to_message else None),
            )
        learned = find_learned_reply(chat.id, msg.text, learning["threshold"]) if s["enabled"] else None
        if learned and s["enabled"] and random.randint(1, 100) <= s["chance"]:
            await msg.reply_text(learned["response"], reply_to_message_id=msg.message_id)
            with db() as conn:
                conn.execute("UPDATE learned_pairs SET hits=hits+1 WHERE id=?", (learned["id"],))
                conn.execute("INSERT INTO usage(chat_id,user_id,last_reply) VALUES(?,?,?) "
                             "ON CONFLICT(chat_id,user_id) DO UPDATE SET last_reply=excluded.last_reply",
                             (chat.id, user.id, now))
            clear_pending(chat.id)
            return
    except Exception:
        logger.exception("Always-on conversation learning failed")
    if not s["enabled"]:
        return
    with db() as conn:
        # Check every member independently; keyword replies have no per-user cooldown.
        rows = conn.execute("SELECT * FROM replies WHERE chat_id=? AND enabled=1 ORDER BY priority DESC,id DESC", (chat.id,)).fetchall()
    incoming = " ".join(msg.text.casefold().split())
    matches = []
    default_row = None
    for row in rows:
        mode = row["match_type"] or s["match_mode"]
        if mode == "default":
            if default_row is None:
                default_row = row
            continue
        key = " ".join(row["keyword"].casefold().split())
        if not key:
            continue
        try:
            if mode == "exact":
                matched = incoming == key
                score = 10000 + len(key) if matched else -1
            elif mode == "startswith":
                matched = incoming.startswith(key)
                score = 5000 + len(key) if matched else -1
            elif mode == "regex":
                matched = bool(re.search(row["keyword"], msg.text, flags=re.IGNORECASE))
                score = 7000 + len(key) if matched else -1
            else:
                matched = key in incoming
                score = 1000 + len(key) if matched else -1
        except re.error:
            logger.warning("Invalid regex in reply ID %s", row["id"])
            continue
        if matched:
            matches.append((int(row["priority"]), score, -int(row["id"]), row))
    selected = max(matches, key=lambda item: item[:3])[3] if matches else None
    if not selected:
        return
    try:
        pool = selected["random_pool"] or ""
        if pool:
            choices = [item for item in pool.split("|||") if item]
            if choices:
                selected = dict(selected)
                selected["response"] = random.choice(choices)
        await send_reply(msg, selected)
        GROUP_LAST_REPLY[chat.id] = now
        with db() as conn:
            conn.execute("UPDATE replies SET hits=hits+1 WHERE id=?", (selected["id"],))
            conn.execute(
                "INSERT INTO usage(chat_id,user_id,last_reply) VALUES(?,?,?) "
                "ON CONFLICT(chat_id,user_id) DO UPDATE SET last_reply=excluded.last_reply",
                (chat.id, user.id, now),
            )
    except Exception:
        logger.exception("Auto reply failed")



async def adult_filter_command(update, context):
    if not await require_admin(update, context): return
    if not context.args or context.args[0].lower() not in ("on", "off"):
        await update.effective_message.reply_text("အသုံးပြုပုံ: /adultfilter on|off"); return
    value = int(context.args[0].lower() == "on")
    set_moderation_setting(update.effective_chat.id, "adult_filter", value)
    await update.effective_message.reply_text("🔞 18+ စာသား Filter ဖွင့်ပြီးပါပြီ။" if value else "18+ Filter ပိတ်ပြီးပါပြီ။")

async def warn_command(update, context):
    if not await require_admin(update, context): return
    await manual_warn(update, context)

async def warns_command(update, context):
    if not await require_admin(update, context): return
    await show_warnings(update, context)

async def reset_warn_command(update, context):
    if not await require_admin(update, context): return
    await reset_warnings(update, context)


def parse_ban_duration(raw):
    match = re.fullmatch(r"([1-9][0-9]*)(m|h|d)", (raw or "").lower())
    if not match:
        return None
    amount, unit = int(match.group(1)), match.group(2)
    seconds = amount * {"m": 60, "h": 3600, "d": 86400}[unit]
    return seconds if 60 <= seconds <= 30 * 86400 else None


async def tempban_command(update, context):
    if not await require_admin(update, context):
        return
    msg, chat, actor = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or chat.type not in ("group", "supergroup"):
        return
    reply = msg.reply_to_message
    if not reply or not reply.from_user:
        await msg.reply_text("အသုံးပြုပုံ: User ရဲ့စာကို Reply လုပ်ပြီး /tempban 10m အကြောင်းပြချက်")
        return
    target = reply.from_user
    if target.is_bot or target.id == OWNER_ID or target.id == actor.id:
        await msg.reply_text("ဒီအကောင့်ကို Temporary Ban မလုပ်နိုင်ပါ။")
        return
    duration = parse_ban_duration(context.args[0] if context.args else "")
    if duration is None:
        await msg.reply_text("အချိန်ပုံစံ: 10m / 2h / 1d (1 မိနစ် မှ 30 ရက်အတွင်း)")
        return
    try:
        member = await context.bot.get_chat_member(chat.id, target.id)
        if member.status in ("administrator", "creator"):
            await msg.reply_text("Group Admin ကို Ban မလုပ်နိုင်ပါ။ အရင် Demote လုပ်ရန်လိုပါတယ်။")
            return
        until = int(time.time()) + duration
        await context.bot.ban_chat_member(chat.id, target.id, until_date=until)
        reason = " ".join(context.args[1:]).strip() or "Group စည်းကမ်းချိုးဖောက်မှု"
        try:
            from security_audit import log_security_event
            log_security_event(chat.id, "temporary_ban", reason, actor.id, target.id)
        except Exception:
            pass
        await msg.reply_text(f"⏳ {target.full_name} ကို {context.args[0]} အတွက် Temporary Ban လုပ်ပြီးပါပြီ။\nအကြောင်းပြချက်: {reason}\nTelegram က သတ်မှတ်ချိန်ပြည့်လျှင် Ban ကို အလိုအလျောက် ရုပ်သိမ်းပေးပါမယ်။")
    except TelegramError as exc:
        await msg.reply_text(f"❌ Temporary Ban မအောင်မြင်ပါ။ Bot ရဲ့ Ban Users permission စစ်ပါ။ ({type(exc).__name__})")




async def mute_command(update, context):
    if not await require_admin(update, context):
        return
    msg, chat, actor = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or chat.type not in ("group", "supergroup"):
        return
    if not msg.reply_to_message or not msg.reply_to_message.from_user:
        await msg.reply_text("အသုံးပြုပုံ: User ရဲ့စာကို Reply လုပ်ပြီး /mute 30m အကြောင်းပြချက်")
        return
    target = msg.reply_to_message.from_user
    if target.is_bot or target.id in (OWNER_ID, actor.id):
        await msg.reply_text("ဒီအကောင့်ကို Mute မလုပ်နိုင်ပါ။")
        return
    duration = parse_ban_duration(context.args[0] if context.args else "")
    if duration is None:
        await msg.reply_text("အချိန်ပုံစံ: 10m / 2h / 1d (1 မိနစ် မှ 30 ရက်အတွင်း)")
        return
    try:
        member = await context.bot.get_chat_member(chat.id, target.id)
        if member.status in ("administrator", "creator"):
            await msg.reply_text("Group Admin ကို Mute မလုပ်နိုင်ပါ။")
            return
        permissions = ChatPermissions(
            can_send_messages=False, can_send_audios=False, can_send_documents=False,
            can_send_photos=False, can_send_videos=False, can_send_video_notes=False,
            can_send_voice_notes=False, can_send_polls=False,
            can_send_other_messages=False, can_add_web_page_previews=False,
        )
        await context.bot.restrict_chat_member(chat.id, target.id, permissions=permissions, until_date=int(time.time()) + duration)
        reason = " ".join(context.args[1:]).strip() or "Admin သတ်မှတ်ထားသော Mute"
        from security_audit import log_security_event
        log_security_event(chat.id, "manual_mute", reason, actor.id, target.id)
        await msg.reply_text(f"🔇 {target.full_name} ကို {context.args[0]} Mute လုပ်ပြီးပါပြီ။\\nအကြောင်းပြချက်: {reason}")
    except TelegramError as exc:
        await msg.reply_text(f"❌ Mute မအောင်မြင်ပါ။ Bot ရဲ့ Restrict Members permission စစ်ပါ။ ({type(exc).__name__})")


async def unmute_command(update, context):
    if not await require_admin(update, context):
        return
    msg, chat, actor = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or chat.type not in ("group", "supergroup"):
        return
    if not msg.reply_to_message or not msg.reply_to_message.from_user:
        await msg.reply_text("အသုံးပြုပုံ: User ရဲ့စာကို Reply လုပ်ပြီး /unmute")
        return
    target = msg.reply_to_message.from_user
    if target.is_bot or target.id == OWNER_ID:
        await msg.reply_text("ဒီအကောင့်ကို Unmute မလုပ်နိုင်ပါ။")
        return
    try:
        member = await context.bot.get_chat_member(chat.id, target.id)
        if member.status in ("administrator", "creator"):
            await msg.reply_text("Group Admin ကို Unmute မလိုအပ်ပါ။")
            return
        group = await context.bot.get_chat(chat.id)
        if group.permissions is None:
            await msg.reply_text("Group ရဲ့ Default Permission ကို ဖတ်မရပါ။")
            return
        await context.bot.restrict_chat_member(chat.id, target.id, permissions=group.permissions)
        from security_audit import log_security_event
        log_security_event(chat.id, "manual_unmute", "Admin restored default group permissions", actor.id, target.id)
        await msg.reply_text(f"🔊 {target.full_name} ကို Unmute လုပ်ပြီးပါပြီ။")
    except TelegramError as exc:
        await msg.reply_text(f"❌ Unmute မအောင်မြင်ပါ။ Bot permission စစ်ပါ။ ({type(exc).__name__})")


async def unban_command(update, context):
    if not await require_admin(update, context):
        return
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat or chat.type not in ("group", "supergroup"):
        return
    target_id = None
    target_name = ""
    if msg.reply_to_message and msg.reply_to_message.from_user:
        target = msg.reply_to_message.from_user
        target_id, target_name = target.id, target.full_name
    elif context.args and context.args[0].isdigit():
        target_id = int(context.args[0])
        target_name = str(target_id)
    if not target_id:
        await msg.reply_text("အသုံးပြုပုံ: /unban (User ရဲ့စာကို Reply) သို့မဟုတ် /unban USER_ID")
        return
    if target_id == OWNER_ID:
        await msg.reply_text("Bot Owner ကို ဒီ command နဲ့ Unban မလုပ်နိုင်ပါ။")
        return
    try:
        await context.bot.unban_chat_member(chat.id, target_id, only_if_banned=True)
        try:
            from security_audit import log_security_event
            log_security_event(chat.id, "manual_unban", "Admin manually unbanned member", update.effective_user.id, target_id)
        except Exception:
            pass
        await msg.reply_text(f"✅ {target_name} ကို Unban လုပ်ပြီးပါပြီ။")
    except TelegramError as exc:
        await msg.reply_text(f"❌ Unban မအောင်မြင်ပါ။ User ID နဲ့ Bot Permission စစ်ပါ။ ({type(exc).__name__})")

async def set_warn_limit_command(update, context):
    if not await require_admin(update, context): return
    if not context.args or not context.args[0].isdigit() or not 2 <= int(context.args[0]) <= 20:
        await update.effective_message.reply_text("အသုံးပြုပုံ: /setwarnlimit 3 (2-20)"); return
    set_moderation_setting(update.effective_chat.id, "warn_limit", int(context.args[0]))
    await update.effective_message.reply_text("⚠️ Warn limit ပြင်ပြီးပါပြီ။")

async def set_warn_action_command(update, context):
    if not await require_admin(update, context): return
    if not context.args or context.args[0].lower() not in ("mute", "kick", "ban"):
        await update.effective_message.reply_text("အသုံးပြုပုံ: /setwarnaction mute|kick|ban"); return
    set_moderation_setting(update.effective_chat.id, "warn_action", context.args[0].lower())
    await update.effective_message.reply_text("⚖️ Warn ပြည့်လျှင် အရေးယူမည့်ပုံစံ ပြင်ပြီးပါပြီ။")

async def security_command(update, context):
    if not await require_admin(update, context): return
    if not context.args or context.args[0].lower() not in ("on","off"):
        await update.effective_message.reply_text("အသုံးပြုပုံ: /security on|off")
        return
    value=int(context.args[0].lower()=="on")
    set_security(update.effective_chat.id,"enabled",value)
    await update.effective_message.reply_text("🛡️ Group Security ဖွင့်ပြီးပါပြီ။" if value else "Group Security ပိတ်ပြီးပါပြီ။")
async def antilink_command(update, context):
    if not await require_admin(update, context): return
    if not context.args or context.args[0].lower() not in ("on","off"):
        await update.effective_message.reply_text("အသုံးပြုပုံ: /antilink on|off"); return
    value=int(context.args[0].lower()=="on")
    set_security(update.effective_chat.id,"anti_link",value)
    await update.effective_message.reply_text("🔗 Anti-Link ပြင်ဆင်ပြီးပါပြီ။")

async def antispam_command(update, context):
    if not await require_admin(update, context): return
    if not context.args or context.args[0].lower() not in ("on","off"):
        await update.effective_message.reply_text("အသုံးပြုပုံ: /antispam on|off"); return
    value=int(context.args[0].lower()=="on")
    set_security(update.effective_chat.id,"anti_spam",value)
    await update.effective_message.reply_text("🚫 Anti-Spam ပြင်ဆင်ပြီးပါပြီ။")

async def allow_link_command(update, context):
    if not await require_admin(update, context): return
    domain = update.effective_message.text.partition(' ')[2].strip()
    if not domain:
        await update.effective_message.reply_text('အသုံးပြုပုံ: /allowlink example.com')
        return
    ok = add_allowed_domain(update.effective_chat.id, domain)
    await update.effective_message.reply_text('✅ ခွင့်ပြု Link Domain ထည့်ပြီးပါပြီ။' if ok else '❌ Domain မမှန်ပါ သို့မဟုတ် ရှိပြီးသားပါ။')

async def allowed_links_command(update, context):
    if not await require_admin(update, context): return
    rows = list_allowed_domains(update.effective_chat.id)
    await update.effective_message.reply_text('🔗 ခွင့်ပြုထားသော Link များ\n' + ('\n'.join('• ' + x for x in rows) or 'မရှိသေးပါ။'))

async def disallow_link_command(update, context):
    if not await require_admin(update, context): return
    domain = context.args[0] if context.args else ''
    if not domain:
        await update.effective_message.reply_text('အသုံးပြုပုံ: /disallowlink example.com')
        return
    ok = delete_allowed_domain(update.effective_chat.id, domain)
    await update.effective_message.reply_text('🗑️ ခွင့်ပြုစာရင်းမှ ဖယ်ရှားပြီးပါပြီ။' if ok else 'Domain မတွေ့ပါ။')

async def set_raid_limit_command(update, context):
    if not await require_admin(update, context): return
    if not context.args or not context.args[0].isdigit() or not 2 <= int(context.args[0]) <= 20:
        await update.effective_message.reply_text("အသုံးပြုပုံ: /setraidlimit 3 (2-20 ကြိမ်/60 စက္ကန့်)"); return
    set_security(update.effective_chat.id,"raid_limit",int(context.args[0]))
    await update.effective_message.reply_text("🚨 Anti-Nuke သတိပေးအဆင့် ပြင်ပြီးပါပြီ။")


async def add_filter_word_command(update, context):
    if not await require_admin(update, context): return
    word=update.effective_message.text.partition(" ")[2].strip()
    if not word:
        await update.effective_message.reply_text("အသုံးပြုပုံ: /addfilterword စစ်ဆေးလိုသောစာသား")
        return
    ok=add_blocked_word(update.effective_chat.id,word)
    await update.effective_message.reply_text("🚫 Filter စာသားထည့်ပြီးပါပြီ။" if ok else "စာသားမမှန်ပါ သို့မဟုတ် ရှိပြီးသားပါ။")

async def list_filter_words_command(update, context):
    if not await require_admin(update, context): return
    rows=list_blocked_words(update.effective_chat.id)
    await update.effective_message.reply_text("🚫 Filter စာရင်း\n"+("\n".join(f'{r["id"]}. {r["word"]}' for r in rows) or "မရှိသေးပါ။"))

async def delete_filter_word_command(update, context):
    if not await require_admin(update, context): return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("အသုံးပြုပုံ: /delfilterword ID"); return
    ok=delete_blocked_word(update.effective_chat.id,int(context.args[0]))
    await update.effective_message.reply_text("🗑️ Filter ဖျက်ပြီးပါပြီ။" if ok else "ID မတွေ့ပါ။")

async def owner_security_callback(update, context):
    handled=await owner_raid_decision(update,context,OWNER_ID)
    if not handled:
        await update.callback_query.answer()

async def post_shutdown(app):
    """Stop optional music services and release PostgreSQL resources."""
    global _POT_PROVIDER_PROCESS
    try:
        await stop_music()
    except Exception:
        logger.exception("Could not stop Music Assistant")
    if _POT_PROVIDER_PROCESS and _POT_PROVIDER_PROCESS.poll() is None:
        try:
            _POT_PROVIDER_PROCESS.terminate()
            _POT_PROVIDER_PROCESS.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _POT_PROVIDER_PROCESS.kill()
        except Exception:
            logger.exception("Could not stop YouTube PO-token provider")
        _POT_PROVIDER_PROCESS = None
    try:
        from database import close_pool
        close_pool()
    except Exception:
        logger.exception("Could not close PostgreSQL connection pool")


async def _start_music_pot_provider():
    """Start the local bgutil PO-token service before the music downloader."""
    global _POT_PROVIDER_PROCESS
    deno = Path("/opt/render/project/.deno/bin/deno")
    modules = Path("/opt/render/project/bgutil-ytdlp-pot-provider/server/node_modules")
    if not deno.exists() or not modules.exists():
        logger.warning("YouTube PO-token provider files are missing; YouTube may fail")
        return
    try:
        _POT_PROVIDER_PROCESS = subprocess.Popen(
            [
                str(deno), "run", "--allow-env", "--allow-net",
                "--allow-ffi=.", "--allow-read=.", "../src/main.ts",
                "--host", "127.0.0.1",
            ],
            cwd=str(modules),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )
        for _ in range(40):
            if _POT_PROVIDER_PROCESS.poll() is not None:
                logger.error("YouTube PO-token provider exited during startup")
                _POT_PROVIDER_PROCESS = None
                return
            try:
                with socket.create_connection(("127.0.0.1", 4416), timeout=0.3):
                    logger.info("YouTube PO-token provider is ready on 127.0.0.1:4416")
                    return
            except OSError:
                await asyncio.sleep(0.25)
        logger.warning("YouTube PO-token provider did not become ready within 10 seconds")
    except Exception:
        logger.exception("Could not start YouTube PO-token provider")


async def post_init(app):
    # Expire verification challenges on schedule; members stay restricted
    # until they pass verification or an admin explicitly approves them.
    if app.job_queue:
        app.job_queue.run_repeating(
            expire_verification_challenges,
            interval=15,
            first=15,
            name="expire_member_verification_challenges",
        )

    # Start the local YouTube PO-token provider before yt-dlp is initialized.
    if all(os.getenv(key, "").strip() for key in (
        "MUSIC_API_ID", "MUSIC_API_HASH", "MUSIC_SESSION_STRING"
    )):
        await _start_music_pot_provider()

    # The separate user account joins group voice chats when credentials are configured.
    await start_music()

    # Profile changes are optional: Telegram may rate-limit these API calls.
    # Set SYNC_BOT_PROFILE=1 only when an intentional profile update is needed.
    if os.getenv("SYNC_BOT_PROFILE", "0").strip().lower() in {"1", "true", "yes", "on"}:
        try:
            await app.bot.set_my_name("မြအေး")
            await app.bot.set_my_description(
                "မြအေးပါ 💗 Group ထဲမှာ စကားပြောနိုင်ပြီး Coin စနစ်နဲ့ Quiz, Spin, Fish, Hunt, Mines, Duel ဂိမ်းတွေ ဆော့နိုင်ပါတယ်။"
            )
            await app.bot.set_my_short_description(
                "မြအေးနဲ့ စကားပြောမယ်၊ Coin နဲ့ ဂိမ်းတွေဆော့မယ် 💗"
            )
        except TelegramError as exc:
            logger.warning("Telegram profile sync skipped; bot startup will continue: %s", exc)

    try:
        await app.bot.set_my_commands([
        ("start", "Start bot"),
        ("owner", "Bot Owner control center"),
        ("ownerban", "Owner: block a user from using the bot"),
        ("ownerunban", "Owner: restore bot access"),
        ("love", "Relationship system menu"),
        ("loveprofile", "Create or edit 18+ profile"),
        ("lovepublish", "Publish your relationship profile"),
        ("lovesearch", "Find relationship profiles"),
        ("loveposts", "Group relationship post opt-in"),
        ("lovedm", "Relationship DM opt-in"),
        ("loveblock", "Block a relationship profile"),
        ("loveunblock", "Unblock a relationship profile"),
        ("lovedeleteposts", "Delete your relationship posts"),
        ("lovechannel", "Owner: configure required channels"),
        ("lovechannels", "Owner: list required channels"),
        ("lovereports", "Owner: review relationship reports"),
        ("importsqlite", "Bot Owner: import old SQLite backup"),
        ("ad", "Bot Owner: broadcast an ad"),
        ("adstats", "Bot Owner: advertising targets"),
        ("ads", "Manage private ad messages"),
        ("help", "Help and commands"),
        ("games", "Group games and coin commands"),
        ("play", "Play a YouTube song in group voice chat"),
        ("audio", "Send a song as chat audio"),
        ("panel", "Open group admin control panel"),
        ("pause", "Pause music"),
        ("resume", "Resume music"),
        ("skip", "Skip current song"),
        ("stop", "Stop music and clear queue"),
        ("queue", "Show music queue"),
        ("song", "Show current song"),
        ("volume", "Change music volume"),
        ("waifuadd", "Owner: add a waifu card by replying to a photo"),
        ("waifudrop", "Admin: drop a waifu card"),
        ("waifuauto", "Admin: enable or disable automatic drops"),
        ("waifuinterval", "Admin: set message count between drops"),
        ("harem", "View your collected waifu cards"),
        ("ultimate", "Open the Ultimate RPG world"),
        ("dungeon", "Fight monsters in the RPG dungeon"),
        ("summon", "Summon a collectible RPG hero"),
        ("heroes", "View your collected heroes"),
        ("treasure", "Explore for RPG treasure"),
        ("redeem", "Redeem a promotional coin code"),
        ("codecreate", "Owner: create coin reward codes"),
        ("coderevoke", "Owner: disable a coin code"),
        ("codestats", "Owner: coin code statistics"),
        ("balance", "Show your game coins, level and rank"),
        ("rank", "Show player rank profile"),
        ("toprank", "XP and rank leaderboard"),
        ("daily", "Claim daily game coins"),
        ("topcoins", "Global coin leaderboard"),
        ("quiz", "Start a group quiz"),
        ("answer", "Answer the active quiz"),
        ("fish", "Go fishing for coins"),
        ("hunt", "Fight a monster for rewards"),
        ("mines", "Play the 5x5 minefield"),
        ("pick", "Open a minefield cell 1-25"),
        ("cashout", "Collect minefield winnings"),
        ("spin", "Use the lucky spin"),
        ("duel", "Challenge a member to a duel"),
        ("duelaccept", "Accept a duel challenge"),
        ("dueldecline", "Decline a duel challenge"),
        ("rpg", "Show your RPG profile"),
        ("rpgdaily", "Claim RPG login streak rewards"),
        ("adventure", "Explore a solo RPG dungeon"),
        ("rpgtop", "Show the RPG XP leaderboard"),
        ("game", "Admin: enable or disable group games"),
        ("addreply", "Add keyword reply"),
        ("editreply", "Edit a saved reply"),
        ("delreply", "Delete a saved reply"),
        ("listreplies", "List replies"),
        ("autoreply", "Enable or disable auto replies"),
        ("setmode", "Set keyword matching mode"),
        ("setchance", "Set auto reply probability"),
        ("setcooldown", "Set per-user cooldown"),
        ("setlang", "Set help language"),
        ("setpriority", "Set reply priority"),
        ("adultfilter", "Toggle 18+ text filter"),
        ("warn", "Warn a replied-to member"),
        ("warns", "Show warning history"),
        ("resetwarn", "Reset warning history"),
        ("tempban", "Temporarily ban a replied-to member") ,
        ("unban", "Unban a member by reply or user ID"),
        ("mute", "Temporarily mute a replied-to member") ,
        ("unmute", "Restore group permissions for a muted member"),
        ("setwarnlimit", "Set warning threshold"),
        ("setwarnaction", "Set automatic warning action"),
        ("setflood", "Set flood protection"),
        ("setwelcome", "Toggle welcome messages"),
        ("setgoodbye", "Toggle goodbye messages"),
        ("setwelcometext", "Customize welcome message"),
        ("setgoodbyetext", "Customize goodbye message"),
        ("welcomepreview", "Preview welcome message"),
        ("goodbyepreview", "Preview goodbye message"),
        ("resetwelcome", "Reset welcome message"),
        ("resetgoodbye", "Reset goodbye message"),
        ("setgroupcooldown", "Set group cooldown"),
        ("replysettings", "Show auto reply settings"),
        ("stats", "Show group reply statistics"),
        ("backup", "Owner: download database backup"),
        ("security", "Toggle group security"),
        ("protection", "Configure Pro Max anti-flood / scam / spam"),
        ("memberaccess", "Admin: whitelist or blacklist a member"),
        ("contentlock", "Lock contact, location, poll or game"),
        ("emergency", "Emergency group lockdown / restore"),
        ("forwardlock", "Toggle forwarded-message lock"),
        ("servicemsg", "Configure join/leave/pin service notice cleanup"),
        ("antilink", "Delete unauthorized links"),
        ("antispam", "Delete repeated spam"),
        ("setraidlimit", "Set anti-nuke alert threshold"),
        ("medialock", "Lock or unlock one media type"),
        ("medialocks", "Show media lock status"),
        ("raidguard", "Configure join raid alerts"),
        ("verify", "Configure new-member verification"),
        ("verifytime", "Set member verification timeout"),
        ("verifypending", "Review pending new members"),
        ("securitylogs", "Show recent group security events"),
        ("securityhealth", "Check bot security permissions"),
        ("reportrisk", "Review suspicious report-command activity"),
        ("reportguard", "Toggle Gemini AI report-risk protection"),
        ("addfilterword", "Add blocked phrase"),
        ("listfilterwords", "List blocked phrases"),
        ("delfilterword", "Delete blocked phrase"),
        ("learned", "List learned conversations"),
        ("forgetlearned", "Delete learned pair"),
        ("setlearnthreshold", "Set learning similarity"),
        ("id", "Show Telegram IDs"),
        ("profile", "Show member profile"),
        ("report", "Report a message to group admins"),
        ("afk", "Set AFK status"),
        ("note", "Save a group note"),
        ("notes", "List your saved notes"),
        ("delnote", "Delete one of your notes"),
        ("reports", "Admin: review open reports"),
        ("closereport", "Admin: close a report"),
        ("setrules", "Admin: set group rules"),
        ("rules", "Show group rules"),
        ("lock", "Admin: lock group messages"),
        ("unlock", "Admin: unlock group messages"),
        ][:100])  # Telegram Bot API allows at most 100 commands per scope.
    except TelegramError as exc:
        logger.warning("Telegram command registration skipped; bot startup will continue: %s", exc)

    if OWNER_ID:
        app.job_queue.run_repeating(
            automatic_backup,
            interval=BACKUP_INTERVAL_HOURS * 3600,
            first=BACKUP_INTERVAL_HOURS * 3600,
            name="automatic-database-backup",
        )


def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is missing.")
    render_url = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
    if not render_url:
        raise RuntimeError("RENDER_EXTERNAL_URL is missing. Deploy this bot as a Render Web Service.")
    init_db()
    init_learning_db()
    init_security_db()
    init_forward_lock_db()
    init_service_message_db()
    init_moderation_db()
    init_action_db()
    init_advanced_security()
    init_member_verification()
    init_security_audit()
    init_report_abuse()
    init_report_guard_db()
    init_protection_suite()
    init_member_features()
    init_group_features()
    init_owner_control()
    init_relationship()
    init_games()
    init_rpg()
    init_rpg_expansion()
    init_rpg_ultimate()
    init_coin_codes()
    init_waifu()
    migration = migrate_sqlite_once()
    logger.info("SQLite migration result: %s", migration)
    app = Application.builder().token(BOT_TOKEN).concurrent_updates(12).post_init(post_init).post_shutdown(post_shutdown).build()
    app.add_handler(TypeHandler(Update, global_access_guard), group=-20)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("getfileid", get_start_image_file_id))
    app.add_handler(CallbackQueryHandler(start_menu_callback, pattern=r"^start:"))
    app.add_handler(CallbackQueryHandler(rpg_menu_callback, pattern=r"^rpg:"))
    app.add_handler(CallbackQueryHandler(rpg_ultimate_callback, pattern=r"^rpgx:"))
    app.add_handler(CallbackQueryHandler(mine_callback, pattern=r"^mine:"))
    app.add_handler(CommandHandler("owner", lambda u, c: owner_command(u, c, OWNER_ID)))
    app.add_handler(CommandHandler("ownerban", lambda u, c: owner_ban_command(u, c, OWNER_ID)))
    app.add_handler(CommandHandler("ownerunban", lambda u, c: owner_unban_command(u, c, OWNER_ID)))
    for love_handler in relationship_handlers():
        app.add_handler(love_handler)
    app.add_handler(CommandHandler("id", id_command))
    app.add_handler(CommandHandler("profile", profile_command))
    app.add_handler(CommandHandler("roast", roast_command))
    app.add_handler(CommandHandler("stoproast", stop_roast_command))
    app.add_handler(CommandHandler("report", report_command))
    app.add_handler(CommandHandler("reports", reports_command))
    app.add_handler(CommandHandler("closereport", close_report_command))
    app.add_handler(CommandHandler("afk", afk_command))
    app.add_handler(CommandHandler("note", note_command))
    app.add_handler(CommandHandler("notes", notes_command))
    app.add_handler(CommandHandler("delnote", delnote_command))
    app.add_handler(CommandHandler("setrules", set_rules_command))
    app.add_handler(CommandHandler("rules", rules_command))
    app.add_handler(CommandHandler("lock", lock_command))
    app.add_handler(CommandHandler("unlock", unlock_command))
    app.add_handler(CommandHandler("ad", owner_ad_command))
    app.add_handler(CommandHandler("adstats", owner_ad_stats))
    app.add_handler(CommandHandler("ads", ads_command))
    app.add_handler(MessageHandler(filters.ALL, track_chats), group=-10)
    app.add_handler(MessageHandler(filters.ALL, check_afk_mention), group=-9)
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CallbackQueryHandler(help_category_callback, pattern=r"^help:"))
    for music_handler in music_handlers():
        app.add_handler(music_handler)
    for waifu_handler in waifu_handlers():
        app.add_handler(waifu_handler)
    app.add_handler(waifu_tracker_handler(), group=2)
    app.add_handler(CommandHandler("games", game_help))
    app.add_handler(CommandHandler("rpg", rpg_profile))
    app.add_handler(CommandHandler("missions", missions_command))
    app.add_handler(CommandHandler("missionclaim", mission_claim_command))
    app.add_handler(CommandHandler("achievements", achievements_command))
    app.add_handler(CommandHandler("shop", shop_command))
    app.add_handler(CommandHandler("buy", buy_command))
    app.add_handler(CommandHandler("inventory", inventory_command))
    app.add_handler(CommandHandler("equip", equip_command))
    app.add_handler(CommandHandler("rpgdaily", rpg_daily_command))
    app.add_handler(CommandHandler("adventure", adventure_command))
    app.add_handler(CommandHandler("rpgtop", rpg_top_command))
    app.add_handler(CommandHandler("guildcreate", guild_create_command))
    app.add_handler(CommandHandler("guildjoin", guild_join_command))
    app.add_handler(CommandHandler("guildleave", guild_leave_command))
    app.add_handler(CommandHandler("guild", guild_command))
    app.add_handler(CommandHandler("guildtop", guild_top_command))
    app.add_handler(CommandHandler("gear", gear_command))
    app.add_handler(CommandHandler("gearbuy", gear_buy_command))
    app.add_handler(CommandHandler("gearequip", gear_equip_command))
    app.add_handler(CommandHandler("boss", world_boss_command))
    app.add_handler(CommandHandler("bossattack", world_boss_attack_command))
    app.add_handler(CommandHandler("ultimate", ultimate_menu_command))
    app.add_handler(CommandHandler("dungeon", dungeon_command))
    app.add_handler(CommandHandler("summon", summon_command))
    app.add_handler(CommandHandler("heroes", heroes_command))
    app.add_handler(CommandHandler("treasure", treasure_command))
    app.add_handler(CommandHandler("balance", balance))
    app.add_handler(CommandHandler("rank", rank))
    app.add_handler(CommandHandler("toprank", toprank))
    app.add_handler(CommandHandler("daily", daily))
    app.add_handler(CommandHandler("topcoins", topcoins))
    app.add_handler(CommandHandler("redeem", redeem_code_command))
    app.add_handler(CommandHandler("codecreate", code_create_command))
    app.add_handler(CommandHandler("coderevoke", code_revoke_command))
    app.add_handler(CommandHandler("codestats", code_stats_command))
    app.add_handler(CommandHandler("quiz", quiz))
    app.add_handler(CommandHandler("answer", answer))
    app.add_handler(CommandHandler("fish", fish))
    app.add_handler(CommandHandler("hunt", hunt))
    app.add_handler(CommandHandler("mines", mines))
    app.add_handler(CommandHandler("pick", pick_mine))
    app.add_handler(CommandHandler("cashout", cashout_mines))
    app.add_handler(CommandHandler("spin", spin))
    app.add_handler(CommandHandler("duel", duel))
    app.add_handler(CommandHandler("duelaccept", duel_accept))
    app.add_handler(CommandHandler("dueldecline", duel_decline))
    app.add_handler(CommandHandler("addcoins", addcoins))
    app.add_handler(CommandHandler("takecoins", takecoins))
    app.add_handler(CommandHandler("game", game_toggle))
    app.add_handler(CommandHandler("panel", panel))
    app.add_handler(CommandHandler("addreply", add_reply))
    app.add_handler(CommandHandler("addrandom", add_random_reply))
    app.add_handler(CommandHandler("setreplymode", set_reply_mode))
    app.add_handler(CommandHandler("replytoggle", toggle_one_reply))
    app.add_handler(CommandHandler("editreply", edit_reply))
    app.add_handler(CommandHandler("delreply", delete_reply))
    app.add_handler(CommandHandler("listreplies", list_replies))
    app.add_handler(CommandHandler("autoreply", toggle))
    app.add_handler(CommandHandler("setmode", set_mode))
    app.add_handler(CommandHandler("setchance", set_chance))
    app.add_handler(CommandHandler("setcooldown", set_cooldown))
    app.add_handler(CommandHandler("setlang", set_lang))
    app.add_handler(CommandHandler("setpriority", set_priority))
    app.add_handler(CommandHandler("setgroupcooldown", set_group_cooldown))
    app.add_handler(CommandHandler("setflood", set_flood))
    app.add_handler(CommandHandler("setwelcome", set_welcome))
    app.add_handler(CommandHandler("setgoodbye", set_goodbye))
    app.add_handler(CommandHandler("setwelcometext", lambda u, ctx: set_member_message_text(u, ctx, "welcome")))
    app.add_handler(CommandHandler("setgoodbyetext", lambda u, ctx: set_member_message_text(u, ctx, "goodbye")))
    app.add_handler(CommandHandler("welcomepreview", lambda u, ctx: preview_member_message(u, ctx, "welcome")))
    app.add_handler(CommandHandler("goodbyepreview", lambda u, ctx: preview_member_message(u, ctx, "goodbye")))
    app.add_handler(CommandHandler("resetwelcome", lambda u, ctx: reset_member_message_text(u, ctx, "welcome")))
    app.add_handler(CommandHandler("resetgoodbye", lambda u, ctx: reset_member_message_text(u, ctx, "goodbye")))
    app.add_handler(CommandHandler("adultfilter", adult_filter_command))
    app.add_handler(CommandHandler("warn", warn_command))
    app.add_handler(CommandHandler("warns", warns_command))
    app.add_handler(CommandHandler("resetwarn", reset_warn_command))
    app.add_handler(CommandHandler("tempban", tempban_command))
    app.add_handler(CommandHandler("unban", unban_command))
    app.add_handler(CommandHandler("mute", mute_command))
    app.add_handler(CommandHandler("unmute", unmute_command))
    app.add_handler(CommandHandler("setwarnlimit", set_warn_limit_command))
    app.add_handler(CommandHandler("setwarnaction", set_warn_action_command))
    app.add_handler(CommandHandler("security", security_command))
    app.add_handler(CommandHandler("protection", protection_command))
    app.add_handler(CommandHandler("memberaccess", member_access_command))
    app.add_handler(CommandHandler("contentlock", content_lock_command))
    app.add_handler(CommandHandler("emergency", emergency_command))
    app.add_handler(CommandHandler("antilink", antilink_command))
    app.add_handler(CommandHandler("antispam", antispam_command))
    app.add_handler(CommandHandler("forwardlock", forward_lock_command))
    app.add_handler(CommandHandler("servicemsg", service_message_command))
    app.add_handler(CommandHandler("allowlink", allow_link_command))
    app.add_handler(CommandHandler("allowedlinks", allowed_links_command))
    app.add_handler(CommandHandler("disallowlink", disallow_link_command))
    app.add_handler(CommandHandler("setraidlimit", set_raid_limit_command))
    app.add_handler(CommandHandler("addfilterword", add_filter_word_command))
    app.add_handler(CommandHandler("listfilterwords", list_filter_words_command))
    app.add_handler(CommandHandler("delfilterword", delete_filter_word_command))
    app.add_handler(CommandHandler("medialock", media_lock_command))
    app.add_handler(CommandHandler("medialocks", media_locks_command))
    app.add_handler(CommandHandler("raidguard", raid_guard_command))
    app.add_handler(CommandHandler("verify", verification_command))
    app.add_handler(CommandHandler("verifytime", verification_timeout_command))
    app.add_handler(CommandHandler("verifypending", verification_pending_command))
    app.add_handler(CommandHandler("securitylogs", security_logs_command))
    app.add_handler(CommandHandler("securityhealth", security_health_command))
    app.add_handler(CommandHandler("reportrisk", report_risk_command))
    app.add_handler(CommandHandler("reportguard", report_guard_command))
    app.add_handler(CommandHandler("learned", learned_list_command))
    app.add_handler(CommandHandler("forgetlearned", forget_learned_command))
    app.add_handler(CommandHandler("setlearnthreshold", set_learn_threshold))
    app.add_handler(CommandHandler("replysettings", reply_settings))
    app.add_handler(CommandHandler("stats", stats))
    app.add_handler(CommandHandler("backup", backup))
    app.add_handler(CommandHandler("importsqlite", import_sqlite_command))
    app.add_handler(CallbackQueryHandler(owner_security_callback, pattern=r"^raid:"))
    app.add_handler(CallbackQueryHandler(moderation_action_callback, pattern=r"^modact:"))
    app.add_handler(CallbackQueryHandler(verification_callback, pattern=r"^verify:"))
    app.add_handler(CallbackQueryHandler(verification_admin_callback, pattern=r"^vadmin:"))
    app.add_handler(CallbackQueryHandler(lambda u, c: owner_callback(u, c, OWNER_ID), pattern=r"^owner:"))
    app.add_handler(CallbackQueryHandler(panel_callback, pattern=r"^panel:"))
    app.add_handler(ChatMemberHandler(lambda u, ctx: monitor_member_change(u, ctx, OWNER_ID), ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(ChatMemberHandler(bot_membership_update, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, report_guard_message), group=-6)
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, lambda u, ctx: enforce_content_locks(u, ctx, OWNER_ID)), group=-5)
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, lambda u, ctx: enforce_media_lock(u, ctx, OWNER_ID)), group=-3)
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, lambda u, ctx: enforce_service_message_cleanup(u, ctx, OWNER_ID), block=False), group=-4)
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, lambda u, ctx: enforce_forward_lock(u, ctx, OWNER_ID)), group=-2)
    app.add_handler(MessageHandler((filters.TEXT & ~filters.COMMAND) | filters.CAPTION, lambda u, ctx: moderate_content(u, ctx, OWNER_ID)), group=2)
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, lambda u, ctx: enforce_protection(u, ctx, OWNER_ID)), group=-1)
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, lambda u, ctx: moderate_message(u, ctx, OWNER_ID)), group=0)
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, lambda u, ctx: enforce_edit_guard(u, ctx, OWNER_ID)), group=1)
    app.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS | filters.StatusUpdate.LEFT_CHAT_MEMBER, member_update), group=-8)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text), group=3)
    app.add_handler(MessageHandler((filters.PHOTO | filters.Document.IMAGE) & filters.ChatType.GROUPS, automatic_character_finder), group=4)

    webhook_path = hashlib.sha256(BOT_TOKEN.encode("utf-8")).hexdigest()
    port = int(os.getenv("PORT", "10000"))
    logger.info("PRO Reply Bot Ultimate X starting in webhook mode")
    app.run_webhook(
        listen="0.0.0.0",
        port=port,
        url_path=webhook_path,
        webhook_url=f"{render_url}/{webhook_path}",
        secret_token=webhook_path,
        allowed_updates=Update.ALL_TYPES,
        bootstrap_retries=-1,
    )


if __name__ == "__main__":
    main()