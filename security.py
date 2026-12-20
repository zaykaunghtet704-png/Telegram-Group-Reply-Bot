import html
import re
import time
from urllib.parse import urlparse
from collections import defaultdict, deque
from database import connect as _db
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ApplicationHandlerStop
from moderation_actions import send_violation_panel

SPAM_WINDOW = defaultdict(deque)
FLOOD_WINDOW = defaultdict(deque)

def init_security_db():
    with _db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS security_settings(
            chat_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0,
            anti_link INTEGER NOT NULL DEFAULT 0, anti_spam INTEGER NOT NULL DEFAULT 0,
            raid_limit INTEGER NOT NULL DEFAULT 3)""")
        c.execute("""CREATE TABLE IF NOT EXISTS blocked_words(
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, word TEXT NOT NULL,
            UNIQUE(chat_id,word))""")
        c.execute("""CREATE TABLE IF NOT EXISTS raid_actions(
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
            actor_id INTEGER NOT NULL, target_id INTEGER NOT NULL,
            action TEXT NOT NULL, created_at REAL NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS fake_admin_alerts(
            chat_id BIGINT NOT NULL, user_id BIGINT NOT NULL, alerted_at DOUBLE PRECISION NOT NULL,
            PRIMARY KEY(chat_id,user_id))""")
        c.execute("""CREATE TABLE IF NOT EXISTS owner_cases(
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
            actor_id INTEGER NOT NULL, target_id INTEGER NOT NULL,
            action TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            created_at REAL NOT NULL)""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_raid_actor ON raid_actions(chat_id,actor_id,created_at)")
        c.execute("""CREATE TABLE IF NOT EXISTS allowed_link_domains(chat_id INTEGER NOT NULL, domain TEXT NOT NULL, PRIMARY KEY(chat_id,domain))""")

def get_security(chat_id):
    with _db() as c:
        c.execute("INSERT OR IGNORE INTO security_settings(chat_id) VALUES(?)",(chat_id,))
        return dict(c.execute("SELECT * FROM security_settings WHERE chat_id=?",(chat_id,)).fetchone())

def set_security(chat_id,key,value):
    if key not in {"enabled","anti_link","anti_spam","raid_limit"}: raise ValueError("invalid setting")
    with _db() as c:
        c.execute("INSERT OR IGNORE INTO security_settings(chat_id) VALUES(?)",(chat_id,))
        c.execute(f"UPDATE security_settings SET {key}=? WHERE chat_id=?",(value,chat_id))

def add_blocked_word(chat_id, word):
    word = word.strip().casefold()
    if not word or len(word) > 100:
        return False
    with _db() as c:
        cur = c.execute("INSERT OR IGNORE INTO blocked_words(chat_id,word) VALUES(?,?)",(chat_id,word))
        return cur.rowcount > 0

def list_blocked_words(chat_id):
    with _db() as c:
        return [dict(row) for row in c.execute("SELECT id,word FROM blocked_words WHERE chat_id=? ORDER BY id",(chat_id,)).fetchall()]

def delete_blocked_word(chat_id, word_id):
    with _db() as c:
        cur = c.execute("DELETE FROM blocked_words WHERE chat_id=? AND id=?",(chat_id,word_id))
        return cur.rowcount > 0

def _extract_domains(text, entities=None):
    found = set()
    patterns = re.findall(r"(?i)(?:https?://|www\.)[^\s<>]+|(?:t\.me/|telegram\.me/)[^\s<>]+|\b(?:[a-z0-9-]+\.)+(?:com|net|org|io|me|xyz|site|online|info|app|dev|gg|co|tv)\b[^\s<>]*", text or "")
    for raw in patterns:
        parsed = urlparse(raw.rstrip(".,!?)]}") if "://" in raw else "https://" + raw.rstrip(".,!?)]}"))
        host = (parsed.hostname or "").casefold().removeprefix("www.")
        if host: found.add(host)
    for entity in entities or []:
        url = getattr(entity, "url", None)
        if url:
            parsed = urlparse(url if "://" in url else "https://" + url)
            host = (parsed.hostname or "").casefold().removeprefix("www.")
            if host: found.add(host)
    return found

def contains_link(text):
    return bool(_extract_domains(text))

def add_allowed_domain(chat_id, domain):
    value = (domain or "").strip().casefold().removeprefix("https://").removeprefix("http://").removeprefix("www.").split("/")[0].split(":")[0].strip(".")
    if not value or len(value) > 253 or not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", value): return False
    with _db() as c:
        cur = c.execute("INSERT OR IGNORE INTO allowed_link_domains(chat_id,domain) VALUES(?,?)", (chat_id, value))
        return cur.rowcount > 0

def list_allowed_domains(chat_id):
    with _db() as c:
        return [row["domain"] for row in c.execute("SELECT domain FROM allowed_link_domains WHERE chat_id=? ORDER BY domain", (chat_id,)).fetchall()]

def delete_allowed_domain(chat_id, domain):
    value = (domain or "").strip().casefold().removeprefix("www.")
    with _db() as c:
        cur = c.execute("DELETE FROM allowed_link_domains WHERE chat_id=? AND domain=?", (chat_id, value))
        return cur.rowcount > 0

def _domain_allowed(domain, allowlist):
    return any(domain == allowed or domain.endswith("." + allowed) for allowed in allowlist)

def is_admin_member(member):
    return member.status in ("administrator", "creator")


def count_message_mentions(body, entities):
    """Count distinct explicit mentions without double-counting entity/@username pairs."""
    found = set()
    text = body or ""
    for entity in entities or []:
        kind = getattr(entity, "type", "")
        if kind == "text_mention":
            target = getattr(entity, "user", None)
            if target:
                found.add(("id", target.id))
        elif kind == "mention":
            found.add(("name", text[entity.offset:entity.offset + entity.length].casefold()))
    for username in re.findall(r"(?<![A-Za-z0-9_])@[A-Za-z0-9_]{5,32}", text):
        found.add(("name", username.casefold()))
    return len(found)

async def moderate_message(update, context, owner_id):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or chat.type not in ("group", "supergroup") or not user or user.is_bot or (owner_id and user.id == owner_id): return
    cfg = get_security(chat.id)
    if not cfg["enabled"]: return
    # Scan ordinary members and group admins alike. Only the configured bot owner
    # is exempt above; admin status is not a content-moderation bypass.
    try:
        await context.bot.get_chat_member(chat.id, user.id)
    except Exception:
        return
    # Alert-only impersonation heuristic: role-like display names are not proof of intent.
    identity = " ".join([user.full_name or "", user.username or ""]).casefold()
    role_terms = ("admin", "administrator", "moderator", "mod team", "owner", "official", "support team", "security team")
    if any(term in identity for term in role_terms):
        now = time.time()
        with _db() as c:
            prior = c.execute("SELECT alerted_at FROM fake_admin_alerts WHERE chat_id=? AND user_id=?", (chat.id, user.id)).fetchone()
            if not prior or now - float(prior["alerted_at"]) >= 1800:
                c.execute("""INSERT INTO fake_admin_alerts(chat_id,user_id,alerted_at) VALUES(?,?,?)
                    ON CONFLICT(chat_id,user_id) DO UPDATE SET alerted_at=excluded.alerted_at""", (chat.id,user.id,now))
                should_alert = True
            else:
                should_alert = False
        if should_alert:
            try:
                from security_audit import log_security_event
                log_security_event(chat.id, "possible_admin_impersonation", "Role-like display name; admin review required", 0, user.id)
                await context.bot.send_message(chat.id,
                    f"⚠️ <b>Admin အယောင်ဆောင်မှု ဖြစ်နိုင်ခြေ သတိပေးချက်</b>\n"
                    f"အကောင့်: {html.escape(user.full_name)} (@{html.escape(user.username or 'မရှိ')})\n"
                    f"ID: <code>{user.id}</code>\n"
                    "ဒီအကောင့်ဟာ Group Admin မဟုတ်ပါ။ နာမည်တစ်ခုတည်းနဲ့ အတည်မပြုနိုင်တဲ့အတွက် Admin များ စစ်ဆေးပေးပါ။",
                    parse_mode="HTML")
            except Exception:
                pass
    body = msg.text or msg.caption or ""
    entities = list(msg.entities or []) + list(msg.caption_entities or [])
    reason = None
    if cfg["anti_link"]:
        allowed = list_allowed_domains(chat.id)
        blocked = sorted(d for d in _extract_domains(body, entities) if not _domain_allowed(d, allowed))
        if blocked: reason = "ခွင့်မပြုထားသော Link (" + blocked[0] + ")"
    if not reason and body:
        with _db() as c:
            words = [row["word"] for row in c.execute("SELECT word FROM blocked_words WHERE chat_id=?", (chat.id,)).fetchall()]
        normalized = " ".join(body.casefold().split())
        if any(word and word in normalized for word in words): reason = "ခွင့်မပြုထားသော စာသား ပါဝင်နေပါသည်"
    if not reason and cfg["anti_spam"] and count_message_mentions(body, entities) >= 5:
        reason = "အဖွဲ့ဝင်များကို အများအပြား Mention ခေါ်ခြင်း (Mention Spam)"
    if not reason and cfg["anti_spam"]:
        now, key = time.time(), (chat.id, user.id)
        flood = FLOOD_WINDOW[key]
        while flood and now - flood[0] > 10: flood.popleft()
        flood.append(now)
        if len(flood) >= 7: reason = "စာတိုများ အလွန်မြန်ဆန်စွာ ပို့ခြင်း (Flood)"
        if not reason:
            media_signature = ""
            for attr in ("photo", "animation", "video", "sticker", "voice", "audio", "document"):
                item = getattr(msg, attr, None)
                if item:
                    obj = item[-1] if attr == "photo" else item
                    media_signature = attr + ":" + obj.file_unique_id
                    break
            normalized = " ".join((body or media_signature).casefold().split())
            recent = SPAM_WINDOW[key]
            while recent and now - recent[0][0] > 20: recent.popleft()
            if normalized and sum(1 for _, value in recent if value == normalized) >= 2:
                reason = "တူညီသောစာ/Media ကို ထပ်ခါထပ်ခါ ပို့ခြင်း (Spam)"
            if normalized: recent.append((now, normalized))
    if not reason: return
    try: await msg.delete()
    except Exception: return
    try:
        await send_violation_panel(context.bot, chat.id, user, reason)
    except Exception:
        # A failed notice must not stop the security handler or undo message deletion.
        pass
    # Stop later handlers (especially Auto Reply) after a message was removed.
    raise ApplicationHandlerStop

async def monitor_member_change(update, context, owner_id):
    change=update.chat_member
    if not change or not owner_id: return
    chat=change.chat
    if chat.type not in ("group","supergroup"): return
    actor=change.from_user
    target=change.new_chat_member.user
    if actor.is_bot or actor.id==owner_id or target.id==owner_id or actor.id==target.id: return
    old=change.old_chat_member.status
    new=change.new_chat_member.status
    removal=(new in ("kicked", "left") and old not in ("kicked", "left"))
    demotion=(old in ("administrator", "creator") and new not in ("administrator", "creator"))
    if not (removal or demotion): return
    action="member removal" if removal else "admin demotion"
    now=time.time()
    # Read group security settings before opening the event-write transaction.
    # get_security() opens its own pooled connection.
    cfg=get_security(chat.id)
    with _db() as c:
        c.execute("INSERT INTO raid_actions(chat_id,actor_id,target_id,action,created_at) VALUES(?,?,?,?,?)",(chat.id,actor.id,target.id,action,now))
        c.execute("DELETE FROM raid_actions WHERE created_at<?",(now-120,))
        if not cfg["enabled"]: return
        n=c.execute("SELECT COUNT(*) n FROM raid_actions WHERE chat_id=? AND actor_id=? AND created_at>=?",(chat.id,actor.id,now-60)).fetchone()["n"]
        if n < cfg["raid_limit"]: return
        recent=c.execute("SELECT id FROM owner_cases WHERE chat_id=? AND actor_id=? AND status='pending' AND created_at>=?",(chat.id,actor.id,now-300)).fetchone()
        if recent: return
        cur=c.execute("INSERT INTO owner_cases(chat_id,actor_id,target_id,action,created_at) VALUES(?,?,?,?,?)",(chat.id,actor.id,target.id,action,now))
        case_id=cur.lastrowid
    keyboard=InlineKeyboardMarkup([[
        InlineKeyboardButton("🔨 Ban လုပ်မယ်",callback_data=f"raid:ban:{case_id}"),
        InlineKeyboardButton("🛡️ မဘန်းပါ",callback_data=f"raid:ignore:{case_id}")
    ]])
    try:
        await context.bot.send_message(owner_id,
            chr(10).join([f"🚨 Anti-Nuke သတိပေးချက်", f"Group: {chat.title} ({chat.id})", f"လုပ်ဆောင်သူ: {actor.full_name} ({actor.id})", f"နောက်ဆုံး ၆၀ စက္ကန့်အတွင်း Member ဖယ်ရှား/ Admin ဖြုတ်မှု {n} ကြိမ်။", "ဆုံးဖြတ်ပါ။"]),
            reply_markup=keyboard)
    except Exception:
        pass

async def owner_raid_decision(update, context, owner_id):
    q=update.callback_query
    if not q or not q.data.startswith("raid:"):
        return False
    if not owner_id or q.from_user.id != owner_id:
        await q.answer("Bot Owner သာ ဆုံးဖြတ်နိုင်ပါတယ်။", show_alert=True)
        return True
    _, decision, raw_id = q.data.split(":")
    case_id = int(raw_id)
    with _db() as c:
        case = c.execute("SELECT * FROM owner_cases WHERE id=?", (case_id,)).fetchone()
    if not case or case["status"] != "pending":
        await q.answer("ဒီအမှုကို ဆုံးဖြတ်ပြီးပါပြီ။", show_alert=True)
        return True
    if decision == "ban":
        try:
            await context.bot.ban_chat_member(case["chat_id"], case["actor_id"])
            with _db() as c:
                c.execute("UPDATE owner_cases SET status='ban' WHERE id=?", (case_id,))
            result = "✅ သံသယရှိသူကို Ban လုပ်ပြီးပါပြီ။"
        except Exception as e:
            result = ("❌ Ban မအောင်မြင်ပါ။ Bot ကို Ban Users permission ပေးပါ။ "
                      "သံသယရှိသူက Group Admin ဖြစ်နေပါက Group Creator က အရင် Demote လုပ်ရန်လိုနိုင်ပါတယ်။ "
                      f"({type(e).__name__})")
    else:
        with _db() as c:
            c.execute("UPDATE owner_cases SET status='ignored' WHERE id=?", (case_id,))
        result = "🛡️ Owner ဆုံးဖြတ်ချက်အရ Ban မလုပ်ပါ။"
    await q.answer("ဆုံးဖြတ်ချက် ဆောင်ရွက်ပြီးပါပြီ။")
    keep_buttons = q.message.reply_markup if decision == "ban" and result.startswith("❌") else None
    await q.edit_message_text((q.message.text or "") + chr(10)*2 + result, reply_markup=keep_buttons)
    return True


def init_forward_lock_db():
    """Create opt-in per-group forwarded-message lock settings."""
    with _db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS forward_lock_settings (
            chat_id BIGINT PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 0,
            updated_by BIGINT NOT NULL DEFAULT 0,
            updated_at DOUBLE PRECISION NOT NULL DEFAULT 0
        )""")


def get_forward_lock(chat_id):
    with _db() as conn:
        row = conn.execute(
            "SELECT enabled FROM forward_lock_settings WHERE chat_id=?", (chat_id,)
        ).fetchone()
    return bool(row["enabled"]) if row else False


def set_forward_lock(chat_id, enabled, actor_id=0):
    with _db() as conn:
        conn.execute(
            """INSERT INTO forward_lock_settings(chat_id,enabled,updated_by,updated_at)
            VALUES(?,?,?,?) ON CONFLICT(chat_id) DO UPDATE SET
            enabled=excluded.enabled,updated_by=excluded.updated_by,updated_at=excluded.updated_at""",
            (chat_id, int(bool(enabled)), actor_id, time.time()),
        )


def is_forwarded_message(message):
    """Support Telegram's modern forward_origin and legacy forward fields."""
    return bool(
        getattr(message, "forward_origin", None)
        or getattr(message, "forward_from", None)
        or getattr(message, "forward_from_chat", None)
        or getattr(message, "forward_sender_name", None)
        or getattr(message, "forward_date", None)
    )


async def forward_lock_command(update, context):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or chat.type not in ("group", "supergroup") or not user:
        if msg:
            await msg.reply_text("ဒီ command ကို Group ထဲမှာ သုံးပါ။")
        return
    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
    except Exception:
        await msg.reply_text("Admin အခွင့်အရေး စစ်ဆေးမရပါ။")
        return
    if not is_admin_member(member):
        await msg.reply_text("Group Admin များသာ အသုံးပြုနိုင်ပါတယ်။")
        return
    if not context.args or context.args[0].lower() not in ("on", "off", "status"):
        await msg.reply_text("အသုံးပြုပုံ: /forwardlock on|off|status")
        return
    mode = context.args[0].lower()
    if mode == "status":
        enabled = get_forward_lock(chat.id)
        await msg.reply_text("📨 Forward Lock: " + ("ON 🔒" if enabled else "OFF 🔓"))
        return
    enabled = mode == "on"
    set_forward_lock(chat.id, enabled, user.id)
    from security_audit import log_security_event
    log_security_event(chat.id, "forward_lock_changed", "enabled" if enabled else "disabled", user.id, 0)
    await msg.reply_text("🔒 Forward စာများ ပိတ်ပြီးပါပြီ။" if enabled else "🔓 Forward စာများ ပြန်ခွင့်ပြုပြီးပါပြီ။")


async def enforce_forward_lock(update, context, owner_id=0):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or chat.type not in ("group", "supergroup") or not user or user.is_bot:
        return
    if owner_id and user.id == owner_id:
        return
    if not get_forward_lock(chat.id) or not is_forwarded_message(msg):
        return
    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
        if is_admin_member(member):
            return
    except Exception:
        return
    try:
        await msg.delete()
    except Exception:
        return
    try:
        await send_violation_panel(context.bot, chat.id, user, "Admin က Forward စာများကို ပိတ်ထားခြင်း")
    except Exception:
        pass
    raise ApplicationHandlerStop


def init_service_message_db():
    with _db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS service_message_settings (
            chat_id BIGINT PRIMARY KEY,
            hide_joins INTEGER NOT NULL DEFAULT 0,
            hide_leaves INTEGER NOT NULL DEFAULT 0,
            hide_pins INTEGER NOT NULL DEFAULT 0,
            updated_by BIGINT NOT NULL DEFAULT 0
        )""")


def get_service_message_settings(chat_id):
    with _db() as conn:
        row = conn.execute("SELECT * FROM service_message_settings WHERE chat_id=?", (chat_id,)).fetchone()
    return dict(row) if row else {"hide_joins": 0, "hide_leaves": 0, "hide_pins": 0}


async def service_message_command(update, context):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or chat.type not in ("group", "supergroup") or not user:
        if msg:
            await msg.reply_text("ဒီ command ကို Group ထဲမှာ သုံးပါ။")
        return
    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
    except Exception:
        await msg.reply_text("Admin အခွင့်အရေး စစ်ဆေးမရပါ။")
        return
    if not is_admin_member(member):
        await msg.reply_text("Group Admin များသာ အသုံးပြုနိုင်ပါတယ်။")
        return
    if not context.args or context.args[0].lower() == "status":
        cfg = get_service_message_settings(chat.id)
        await msg.reply_text(
            "🧹 Service Message Cleanup\n"
            f"Join notices: {'ON' if cfg['hide_joins'] else 'OFF'}\n"
            f"Leave notices: {'ON' if cfg['hide_leaves'] else 'OFF'}\n"
            f"Pin notices: {'ON' if cfg['hide_pins'] else 'OFF'}\n"
            "အသုံးပြုပုံ: /servicemsg join|leave|pin on|off"
        )
        return
    if len(context.args) != 2 or context.args[0].lower() not in ("join", "leave", "pin") or context.args[1].lower() not in ("on", "off"):
        await msg.reply_text("အသုံးပြုပုံ: /servicemsg join|leave|pin on|off သို့မဟုတ် /servicemsg status")
        return
    key = {"join": "hide_joins", "leave": "hide_leaves", "pin": "hide_pins"}[context.args[0].lower()]
    enabled = int(context.args[1].lower() == "on")
    with _db() as conn:
        conn.execute("INSERT INTO service_message_settings(chat_id) VALUES(?) ON CONFLICT(chat_id) DO NOTHING", (chat.id,))
        conn.execute(f"UPDATE service_message_settings SET {key}=?,updated_by=? WHERE chat_id=?", (enabled, user.id, chat.id))
    from security_audit import log_security_event
    log_security_event(chat.id, "service_message_setting", f"{key}={'on' if enabled else 'off'}", user.id, 0)
    await msg.reply_text(f"🧹 {context.args[0].capitalize()} service notice {'ဖျောက်မယ်' if enabled else 'ပြန်ပြမယ်'}။")


async def enforce_service_message_cleanup(update, context, owner_id=0):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat or chat.type not in ("group", "supergroup"):
        return
    cfg = get_service_message_settings(chat.id)
    kind = None
    if msg.new_chat_members and cfg["hide_joins"]:
        kind = "Join"
    elif msg.left_chat_member and cfg["hide_leaves"]:
        kind = "Leave"
    elif msg.pinned_message and cfg["hide_pins"]:
        kind = "Pin"
    if not kind:
        return
    actor = msg.from_user
    if actor and (actor.id == owner_id or actor.is_bot):
        return
    if actor:
        try:
            member = await context.bot.get_chat_member(chat.id, actor.id)
            if is_admin_member(member):
                return
        except Exception:
            pass
    try:
        await msg.delete()
        from security_audit import log_security_event
        log_security_event(chat.id, "service_message_deleted", f"{kind} service notice hidden", 0, actor.id if actor else 0)
    except Exception:
        pass
