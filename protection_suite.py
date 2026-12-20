"""Opt-in Pro Max group protection controls.

Conservative by design: suspicious signals are moderated with a delete + review
panel; account identity is never guessed and no mass-ban automation is performed.
"""
import json
import re
import time
import unicodedata
from collections import defaultdict, deque
from urllib.parse import urlparse

from database import connect
from telegram import ChatPermissions
from telegram.error import TelegramError
from telegram.ext import ApplicationHandlerStop

WINDOWS = defaultdict(deque)
EDIT_WINDOWS = defaultdict(deque)
SHORTENERS = {"bit.ly", "tinyurl.com", "t.co", "cutt.ly", "rb.gy", "is.gd", "rebrand.ly", "shorturl.at"}
SCAM_TERMS = ("verify wallet", "claim free crypto", "seed phrase", "password reset", "airdrop claim", "အကောင့်အတည်ပြု", "ဆုငွေရယူရန်")
MEDIA_LOCKS = {
    "contact": ("contact", "Contact"),
    "location": ("location", "Location"),
    "poll": ("poll", "Poll"),
    "game": ("game", "Game / Dice"),
}


def init_protection_suite():
    with connect() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS pro_protection_settings(
            chat_id BIGINT PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 0,
            anti_flood INTEGER NOT NULL DEFAULT 0,
            anti_caps INTEGER NOT NULL DEFAULT 0,
            anti_emoji INTEGER NOT NULL DEFAULT 0,
            anti_scam INTEGER NOT NULL DEFAULT 0,
            edit_guard INTEGER NOT NULL DEFAULT 0,
            flood_count INTEGER NOT NULL DEFAULT 7,
            flood_window INTEGER NOT NULL DEFAULT 10,
            caps_ratio DOUBLE PRECISION NOT NULL DEFAULT 0.75,
            emoji_ratio DOUBLE PRECISION NOT NULL DEFAULT 0.65
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS pro_member_access(
            chat_id BIGINT NOT NULL, user_id BIGINT NOT NULL,
            mode TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
            actor_id BIGINT NOT NULL DEFAULT 0, updated_at DOUBLE PRECISION NOT NULL,
            PRIMARY KEY(chat_id,user_id)
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS pro_content_locks(
            chat_id BIGINT NOT NULL, kind TEXT NOT NULL, locked INTEGER NOT NULL DEFAULT 0,
            actor_id BIGINT NOT NULL DEFAULT 0, updated_at DOUBLE PRECISION NOT NULL,
            PRIMARY KEY(chat_id,kind)
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS pro_emergency_state(
            chat_id BIGINT PRIMARY KEY, permissions_json TEXT NOT NULL,
            enabled_at DOUBLE PRECISION NOT NULL, actor_id BIGINT NOT NULL
        )""")


def _admin(member):
    return member.status in ("administrator", "creator")


async def _is_admin(update, context):
    chat, user, msg = update.effective_chat, update.effective_user, update.effective_message
    if not chat or chat.type not in ("group", "supergroup") or not user:
        if msg: await msg.reply_text("ဒီ command ကို Group ထဲမှာ သုံးပါ။")
        return False
    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
        if _admin(member): return True
    except TelegramError:
        pass
    if msg: await msg.reply_text("Group Admin များသာ အသုံးပြုနိုင်ပါတယ်။")
    return False


def _settings(chat_id):
    with connect() as c:
        c.execute("INSERT OR IGNORE INTO pro_protection_settings(chat_id) VALUES(?)", (chat_id,))
        return dict(c.execute("SELECT * FROM pro_protection_settings WHERE chat_id=?", (chat_id,)).fetchone())


def _access(chat_id, user_id):
    with connect() as c:
        row = c.execute("SELECT mode,reason FROM pro_member_access WHERE chat_id=? AND user_id=?", (chat_id,user_id)).fetchone()
    return dict(row) if row else None


def _log(chat_id, event, details, actor=0, target=0):
    try:
        from security_audit import log_security_event
        log_security_event(chat_id, event, details[:500], actor, target)
    except Exception:
        pass


async def protection_command(update, context):
    if not await _is_admin(update, context): return
    chat, msg = update.effective_chat, update.effective_message
    args = [x.lower() for x in context.args]
    if not args or args[0] == "status":
        cfg = _settings(chat.id)
        rows = [f"🛡️ PROTECTION: {'ON' if cfg['enabled'] else 'OFF'}"]
        for key, label in (("anti_flood","Flood"),("anti_caps","CAPS"),("anti_emoji","Emoji Spam"),("anti_scam","Scam Link"),("edit_guard","Rapid Edit")):
            rows.append(f"{'🟢' if cfg[key] else '⚪'} {label}: {'ON' if cfg[key] else 'OFF'}")
        rows.append("ပြင်ရန်: /protection on|off | /protection flood|caps|emoji|scam|edit on|off")
        await msg.reply_text("\n".join(rows)); return
    if len(args)==1 and args[0] in ("on","off"):
        with connect() as c:
            c.execute("INSERT INTO pro_protection_settings(chat_id,enabled) VALUES(?,?) ON CONFLICT(chat_id) DO UPDATE SET enabled=excluded.enabled", (chat.id,int(args[0]=="on")))
        _log(chat.id,"protection_toggle",args[0],update.effective_user.id)
        await msg.reply_text("🛡️ Pro Protection "+("ဖွင့်ပြီးပါပြီ။" if args[0]=="on" else "ပိတ်ပြီးပါပြီ။")); return
    aliases={"flood":"anti_flood","caps":"anti_caps","emoji":"anti_emoji","scam":"anti_scam","edit":"edit_guard"}
    if len(args)==2 and args[0] in aliases and args[1] in ("on","off"):
        key=aliases[args[0]]
        with connect() as c:
            c.execute("INSERT INTO pro_protection_settings(chat_id) VALUES(?) ON CONFLICT(chat_id) DO NOTHING", (chat.id,))
            c.execute(f"UPDATE pro_protection_settings SET {key}=? WHERE chat_id=?", (int(args[1]=="on"),chat.id))
        _log(chat.id,"protection_rule_changed",f"{args[0]} {args[1]}",update.effective_user.id)
        await msg.reply_text(f"✅ {args[0]} protection {args[1].upper()}"); return
    await msg.reply_text("အသုံးပြုပုံ: /protection status | on|off | flood|caps|emoji|scam|edit on|off")


async def member_access_command(update, context):
    if not await _is_admin(update, context): return
    msg, chat = update.effective_message, update.effective_chat
    if len(context.args)<2 or context.args[0].lower() not in ("allow","deny","remove") or not context.args[1].lstrip("-").isdigit():
        await msg.reply_text("အသုံးပြုပုံ: /memberaccess allow|deny|remove USER_ID [reason]"); return
    mode, target = context.args[0].lower(), int(context.args[1])
    if target == context.bot.id or target == update.effective_user.id and mode == "deny":
        await msg.reply_text("Bot ကို သို့မဟုတ် ကိုယ့်ကိုယ်ကို ဒီနည်းနဲ့ ပိတ်လို့မရပါ။"); return
    if mode == "remove":
        with connect() as c: c.execute("DELETE FROM pro_member_access WHERE chat_id=? AND user_id=?", (chat.id,target))
        await msg.reply_text("Member access စာရင်းမှ ဖယ်ရှားပြီးပါပြီ။"); return
    reason=" ".join(context.args[2:])[:250]
    with connect() as c:
        c.execute("""INSERT INTO pro_member_access(chat_id,user_id,mode,reason,actor_id,updated_at)
        VALUES(?,?,?,?,?,?) ON CONFLICT(chat_id,user_id) DO UPDATE SET
        mode=excluded.mode,reason=excluded.reason,actor_id=excluded.actor_id,updated_at=excluded.updated_at""",
        (chat.id,target,mode,reason,update.effective_user.id,time.time()))
    _log(chat.id,"member_access_changed",f"{mode}: {reason}",update.effective_user.id,target)
    await msg.reply_text(f"✅ Member {target}: {mode.upper()} ပြီးပါပြီ။")


async def content_lock_command(update, context):
    if not await _is_admin(update, context): return
    msg, chat = update.effective_message, update.effective_chat
    args=[x.lower() for x in context.args]
    if not args or args[0]=="status":
        with connect() as c: rows=c.execute("SELECT kind,locked FROM pro_content_locks WHERE chat_id=?", (chat.id,)).fetchall()
        state={r["kind"]:bool(r["locked"]) for r in rows}
        await msg.reply_text("🔐 CONTENT LOCKS\n"+"\n".join(f"{label}: {'LOCK' if state.get(k) else 'UNLOCK'}" for k,(_,label) in MEDIA_LOCKS.items())+"\n/ contentlock contact|location|poll|game on|off"); return
    if len(args)!=2 or args[0] not in MEDIA_LOCKS or args[1] not in ("on","off"):
        await msg.reply_text("အသုံးပြုပုံ: /contentlock contact|location|poll|game on|off"); return
    with connect() as c:
        c.execute("""INSERT INTO pro_content_locks(chat_id,kind,locked,actor_id,updated_at) VALUES(?,?,?,?,?)
        ON CONFLICT(chat_id,kind) DO UPDATE SET locked=excluded.locked,actor_id=excluded.actor_id,updated_at=excluded.updated_at""",
        (chat.id,args[0],int(args[1]=="on"),update.effective_user.id,time.time()))
    _log(chat.id,"content_lock_changed",f"{args[0]} {args[1]}",update.effective_user.id)
    await msg.reply_text(f"🔐 {MEDIA_LOCKS[args[0]][1]} {args[1].upper()}")


async def enforce_content_locks(update, context, owner_id=0):
    msg, chat, user=update.effective_message,update.effective_chat,update.effective_user
    if not msg or not chat or chat.type not in ("group","supergroup") or not user or user.is_bot or user.id==owner_id: return
    kind=None
    if msg.contact: kind="contact"
    elif msg.location or msg.venue: kind="location"
    elif msg.poll: kind="poll"
    elif msg.dice or msg.game: kind="game"
    if not kind: return
    with connect() as c:
        row=c.execute("SELECT locked FROM pro_content_locks WHERE chat_id=? AND kind=?", (chat.id,kind)).fetchone()
    if not row or not row["locked"]: return
    # Group admins are subject to content checks too; owner exemption is above.
    try:
        await context.bot.get_chat_member(chat.id,user.id)
    except TelegramError:
        return
    try:
        await msg.delete()
    except TelegramError:
        return
    try:
        await context.bot.send_message(chat.id,f"🔒 {MEDIA_LOCKS[kind][1]} ပို့ခြင်းကို ပိတ်ထားပါတယ်။")
    except TelegramError:
        pass
    raise ApplicationHandlerStop


def _is_emoji(char):
    cp=ord(char)
    return unicodedata.category(char) in ("So","Sk") or 0x1F000<=cp<=0x1FAFF or 0x2600<=cp<=0x27BF


def _scam_signal(body):
    low=(body or "").casefold()
    domains=set()
    for raw in re.findall(r"(?i)(?:https?://|www\.)[^\s<>]+|\b(?:[a-z0-9-]+\.)+(?:com|net|org|io|me|xyz|site|online|info|app|dev|gg|co)\b[^\s<>]*",body or ""):
        host=(urlparse(raw if "://" in raw else "https://"+raw).hostname or "").casefold().removeprefix("www.")
        if host: domains.add(host)
    return bool(domains & SHORTENERS) or (bool(domains) and any(term in low for term in SCAM_TERMS))


async def enforce_protection(update, context, owner_id=0):
    msg,chat,user=update.effective_message,update.effective_chat,update.effective_user
    if not msg or not chat or chat.type not in ("group","supergroup") or not user or user.is_bot or (owner_id and user.id==owner_id): return
    cfg=_settings(chat.id)
    if not cfg["enabled"]: return
    # Do not exempt group admins from suspicious-content checks.
    try:
        await context.bot.get_chat_member(chat.id,user.id)
    except TelegramError: return
    access=_access(chat.id,user.id)
    if access and access["mode"]=="allow": return
    body=msg.text or msg.caption or ""
    reason=None
    if access and access["mode"]=="deny": reason="Admin သတ်မှတ်ထားသော Blacklist Member"
    now=time.time(); key=(chat.id,user.id)
    if not reason and cfg["anti_flood"]:
        q=WINDOWS[key]
        while q and now-q[0]>int(cfg["flood_window"]): q.popleft()
        q.append(now)
        if len(q)>=int(cfg["flood_count"]): reason="Flood / စာအမြန်ပို့မှု"
    if not reason and cfg["anti_caps"] and len(re.findall(r"[A-Za-z]",body))>=12:
        letters=re.findall(r"[A-Za-z]",body)
        if sum(ch.isupper() for ch in letters)/len(letters)>=float(cfg["caps_ratio"]): reason="CAPS Spam"
    if not reason and cfg["anti_emoji"]:
        visible=[ch for ch in body if not ch.isspace()]
        if len(visible)>=8 and sum(_is_emoji(ch) for ch in visible)/len(visible)>=float(cfg["emoji_ratio"]): reason="Emoji Spam"
    if not reason and cfg["anti_scam"] and _scam_signal(body): reason="သံသယဖြစ်ဖွယ် Scam / Shortened Link"
    if not reason: return
    try:
        await msg.delete()
    except TelegramError:
        return
    try:
        from moderation_actions import send_violation_panel
        await send_violation_panel(context.bot,chat.id,user,reason)
    except Exception:
        pass
    _log(chat.id,"protection_violation",reason,0,user.id)
    raise ApplicationHandlerStop


async def enforce_edit_guard(update, context, owner_id=0):
    msg,chat,user=update.edited_message,update.effective_chat,update.effective_user
    if not msg or not chat or chat.type not in ("group","supergroup") or not user or user.is_bot or (owner_id and user.id==owner_id): return
    cfg=_settings(chat.id)
    if not cfg["enabled"] or not cfg["edit_guard"]: return
    # Rapid-edit protection applies to admins as well as members.
    try:
        await context.bot.get_chat_member(chat.id,user.id)
    except TelegramError: return
    now=time.time(); q=EDIT_WINDOWS[(chat.id,user.id)]
    while q and now-q[0]>60: q.popleft()
    q.append(now)
    if len(q)<4: return
    try:
        await msg.delete()
        from moderation_actions import send_violation_panel
        await send_violation_panel(context.bot,chat.id,user,"စာတစ်စောင်ကို ၆၀ စက္ကန့်အတွင်း အကြိမ်များစွာ ပြင်ဆင်ခြင်း")
        _log(chat.id,"rapid_edit_spam","4+ edits in 60 seconds",0,user.id)
    except Exception:
        pass
    raise ApplicationHandlerStop


async def emergency_command(update, context):
    if not await _is_admin(update,context): return
    msg,chat=update.effective_message,update.effective_chat
    mode=context.args[0].lower() if context.args else "status"
    with connect() as c: row=c.execute("SELECT permissions_json FROM pro_emergency_state WHERE chat_id=?", (chat.id,)).fetchone()
    if mode=="status":
        await msg.reply_text("🚨 Emergency Mode: "+("ON" if row else "OFF")+"\n/emergency on|off"); return
    if mode=="on":
        if row:
            await msg.reply_text("Emergency Mode ဖွင့်ထားပြီးသားပါ။"); return
        try:
            bot_member=await context.bot.get_chat_member(chat.id,context.bot.id)
            if not _admin(bot_member) or not getattr(bot_member,"can_restrict_members",False):
                await msg.reply_text("Bot ကို Restrict Members permission ပေးပါ။"); return
            # Fetch a fresh Chat object: the update's Chat snapshot may not contain
            # the current default permissions. Never enter lockdown without a
            # restorable, non-empty permission snapshot.
            fresh_chat = await context.bot.get_chat(chat.id)
            if not fresh_chat.permissions:
                await msg.reply_text(
                    "မူလ Group Permission ကို Telegram မှ မရရှိပါ။ "
                    "လုံခြုံစွာ ပြန်ဖွင့်နိုင်ရန် Emergency Mode မဖွင့်ထားပါ။"
                )
                return
            saved = fresh_chat.permissions.to_dict()
            if not saved or not any(value is not None for value in saved.values()):
                await msg.reply_text(
                    "မူလ Permission အချက်အလက် မပြည့်စုံပါ။ "
                    "Emergency Mode ကို မဖွင့်ထားပါ။"
                )
                return
            with connect() as c:
                c.execute("INSERT INTO pro_emergency_state(chat_id,permissions_json,enabled_at,actor_id) VALUES(?,?,?,?)",
                          (chat.id,json.dumps(saved),time.time(),update.effective_user.id))
            try:
                await context.bot.set_chat_permissions(chat.id,ChatPermissions(can_send_messages=False,can_send_audios=False,can_send_documents=False,can_send_photos=False,can_send_videos=False,can_send_video_notes=False,can_send_voice_notes=False,can_send_polls=False,can_send_other_messages=False,can_add_web_page_previews=False))
            except TelegramError:
                with connect() as c: c.execute("DELETE FROM pro_emergency_state WHERE chat_id=?", (chat.id,))
                raise
            _log(chat.id,"emergency_lockdown","Group default permissions locked",update.effective_user.id)
            await msg.reply_text("🚨 Emergency Mode ဖွင့်ပြီးပါပြီ။ Group ပို့ခွင့်များ ယာယီပိတ်ထားပါတယ်။")
        except (TelegramError,TypeError,ValueError) as exc:
            await msg.reply_text(f"ဖွင့်မရပါ။ Permission စစ်ပါ။ ({type(exc).__name__})")
        return
    if mode=="off":
        if not row:
            await msg.reply_text("Emergency Mode ဖွင့်မထားပါ။"); return
        try:
            saved_permissions = json.loads(row["permissions_json"])
            if (not isinstance(saved_permissions, dict) or not saved_permissions
                    or not any(value is not None for value in saved_permissions.values())):
                raise ValueError("Saved group permissions are empty; refusing an unsafe restore")
            permissions = ChatPermissions(**saved_permissions)
            await context.bot.set_chat_permissions(chat.id,permissions)
            with connect() as c: c.execute("DELETE FROM pro_emergency_state WHERE chat_id=?", (chat.id,))
            _log(chat.id,"emergency_unlock","Saved group permissions restored",update.effective_user.id)
            await msg.reply_text("✅ Emergency Mode ပိတ်ပြီး မူလ Group Permission ပြန်ထားပြီးပါပြီ။")
        except (TelegramError,TypeError,ValueError) as exc:
            await msg.reply_text(f"ပြန်ဖွင့်မရပါ။ Admin က permission စစ်ပါ။ ({type(exc).__name__})")
        return
    await msg.reply_text("အသုံးပြုပုံ: /emergency on|off|status")
