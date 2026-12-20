"""Security audit log and admin review tools for group verification."""
import csv
import html
import time
from io import BytesIO, StringIO

from telegram import InputFile

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ChatPermissions
from telegram.error import TelegramError

from database import connect

OWNER_ID = 7974865879


def init_security_audit():
    with connect() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS security_audit_logs (
            id BIGSERIAL PRIMARY KEY,
            chat_id BIGINT NOT NULL,
            actor_id BIGINT NOT NULL DEFAULT 0,
            target_id BIGINT NOT NULL DEFAULT 0,
            event_type TEXT NOT NULL,
            details TEXT NOT NULL DEFAULT '',
            created_at DOUBLE PRECISION NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_security_audit_chat_time ON security_audit_logs(chat_id,created_at DESC)")


def build_security_logs_csv(rows):
    """Return UTF-8-BOM CSV bytes for admin-only audit export."""
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(["id", "created_at_local", "event_type", "actor_id", "target_id", "details"])
    for row in rows:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(row["created_at"])))
        writer.writerow([row["id"], stamp, row["event_type"], row["actor_id"], row["target_id"], row["details"]])
    return output.getvalue().encode("utf-8-sig")


def log_security_event(chat_id, event_type, details="", actor_id=0, target_id=0):
    try:
        with connect() as conn:
            conn.execute(
                "INSERT INTO security_audit_logs(chat_id,actor_id,target_id,event_type,details,created_at) VALUES(?,?,?,?,?,?)",
                (int(chat_id), int(actor_id or 0), int(target_id or 0), str(event_type)[:60], str(details)[:500], time.time()),
            )
    except Exception:
        # Audit logging must never interrupt moderation or verification.
        pass


async def _admin_for_chat(bot, chat_id, user_id):
    if user_id == OWNER_ID:
        return True
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status in ("administrator", "creator")
    except TelegramError:
        return False


async def security_logs_command(update, context):
    chat, msg, user = update.effective_chat, update.effective_message, update.effective_user
    if not chat or chat.type not in ("group", "supergroup") or not user:
        if msg:
            await msg.reply_text("ဒီ command ကို Group ထဲမှာ သုံးပါ။")
        return
    if not await _admin_for_chat(context.bot, chat.id, user.id):
        await msg.reply_text("Group Admin များသာ Security Logs ကြည့်နိုင်ပါတယ်။")
        return

    mode = (context.args[0].lower() if context.args else "10")
    if mode == "export":
        limit = 200
        if len(context.args) > 1:
            if not context.args[1].isdigit() or not 1 <= int(context.args[1]) <= 1000:
                await msg.reply_text("အသုံးပြုပုံ: /securitylogs export 200 (1-1000)")
                return
            limit = int(context.args[1])
        with connect() as conn:
            rows = conn.execute(
                "SELECT id,created_at,event_type,actor_id,target_id,details FROM security_audit_logs WHERE chat_id=? ORDER BY id DESC LIMIT ?",
                (chat.id, limit),
            ).fetchall()
        if not rows:
            await msg.reply_text("📋 Export လုပ်ရန် Security Logs မရှိသေးပါ။")
            return
        payload = BytesIO(build_security_logs_csv(rows))
        payload.name = f"security_logs_{chat.id}.csv"
        await context.bot.send_document(
            chat_id=chat.id,
            document=InputFile(payload, filename=payload.name),
            caption=f"🛡️ Security Logs CSV · {len(rows)} records",
        )
        return

    if mode == "search":
        if len(context.args) < 2:
            await msg.reply_text("အသုံးပြုပုံ: /securitylogs search keyword")
            return
        term = " ".join(context.args[1:]).strip()[:80]
        pattern = f"%{term}%"
        with connect() as conn:
            rows = conn.execute(
                """SELECT * FROM security_audit_logs WHERE chat_id=?
                AND (LOWER(event_type) LIKE LOWER(?) OR LOWER(details) LIKE LOWER(?))
                ORDER BY id DESC LIMIT 20""",
                (chat.id, pattern, pattern),
            ).fetchall()
        heading = f"🔎 <b>SECURITY LOG SEARCH</b> · {html.escape(term)}"
    else:
        limit = 10
        if context.args:
            if not context.args[0].isdigit() or not 1 <= int(context.args[0]) <= 20:
                await msg.reply_text("အသုံးပြုပုံ: /securitylogs 10 | search keyword | export 200")
                return
            limit = int(context.args[0])
        with connect() as conn:
            rows = conn.execute(
                "SELECT * FROM security_audit_logs WHERE chat_id=? ORDER BY id DESC LIMIT ?",
                (chat.id, limit),
            ).fetchall()
        heading = "🛡️ <b>SECURITY AUDIT LOGS</b>"

    if not rows:
        await msg.reply_text("📋 သက်ဆိုင်ရာ Security Logs မရှိသေးပါ။")
        return
    lines = [heading]
    for row in rows:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(row["created_at"])))
        detail = html.escape(str(row["details"])[:150])
        lines.append(
            f"\n<b>#{row['id']} {html.escape(str(row['event_type']))}</b> · {stamp}"
            f"\nActor: <code>{row['actor_id']}</code> · Target: <code>{row['target_id']}</code>"
            + (f"\n{detail}" if detail else "")
        )
    await msg.reply_text("\n".join(lines), parse_mode="HTML", disable_web_page_preview=True)


async def security_health_command(update, context):
    """Read-only check of Telegram permissions required by group protection."""
    chat, msg, user = update.effective_chat, update.effective_message, update.effective_user
    if not chat or chat.type not in ("group", "supergroup") or not user:
        if msg:
            await msg.reply_text("ဒီ command ကို Group ထဲမှာ သုံးပါ။")
        return
    if not await _admin_for_chat(context.bot, chat.id, user.id):
        await msg.reply_text("Group Admin များသာ Security Health စစ်ဆေးနိုင်ပါတယ်။")
        return
    try:
        me = await context.bot.get_me()
        member = await context.bot.get_chat_member(chat.id, me.id)
    except TelegramError:
        await msg.reply_text("❌ Bot ရဲ့ Group အခြေအနေကို စစ်ဆေးမရပါ။")
        return

    is_admin = member.status in ("administrator", "creator")
    checks = [
        ("Bot Group Admin", is_admin),
        ("Delete Messages", bool(getattr(member, "can_delete_messages", False))),
        ("Restrict / Ban Members (Mute / Verify / Ban)", bool(getattr(member, "can_restrict_members", False))),
    ]
    lines = ["🩺 <b>SECURITY HEALTH CHECK</b>", "━━━━━━━━━━━━━━━━━━━━"]
    for label, ok in checks:
        lines.append(f"{'✅' if ok else '❌'} {label}: {'ရရှိ' if ok else 'မရရှိ'}")
    missing = [label for label, ok in checks if not ok]
    lines.append("")
    if missing:
        lines.append("⚠️ <b>လိုအပ်သော ပြင်ဆင်ချက်</b>")
        lines.append("Group Settings → Administrators → မြအေး ကိုဝင်ပြီး အထက်က ❌ Permission များ ဖွင့်ပေးပါ။")
        lines.append("ပြီးလျှင် /securityhealth နဲ့ ထပ်စစ်ပါ။")
    else:
        lines.append("🟢 အဓိက Security Permission များ ပြည့်စုံပါပြီ။")
    lines.append("\nမှတ်ချက်: ဒီစစ်ဆေးမှုက Permission ကိုသာ ဖတ်စစ်တာဖြစ်ပြီး Group Setting ကို မပြောင်းပါ။")
    await msg.reply_text("\n".join(lines), parse_mode="HTML")


async def verification_pending_command(update, context):
    chat, msg, user = update.effective_chat, update.effective_message, update.effective_user
    if not chat or chat.type not in ("group", "supergroup") or not user:
        if msg:
            await msg.reply_text("ဒီ command ကို Group ထဲမှာ သုံးပါ။")
        return
    if not await _admin_for_chat(context.bot, chat.id, user.id):
        await msg.reply_text("Group Admin များသာ Pending Member စာရင်းကြည့်နိုင်ပါတယ်။")
        return
    with connect() as conn:
        rows = conn.execute(
            """SELECT user_id,status,attempts,expires_at FROM member_verification_challenges
            WHERE chat_id=? AND status IN ('pending','review','expired')
            ORDER BY expires_at ASC LIMIT 10""",
            (chat.id,),
        ).fetchall()
    if not rows:
        await msg.reply_text("✅ Pending Verification Member မရှိပါ။")
        return
    await msg.reply_text(f"🧩 <b>PENDING MEMBER REVIEW</b> · {len(rows)} ဦး", parse_mode="HTML")
    for row in rows:
        target_id = int(row["user_id"])
        try:
            member = await context.bot.get_chat_member(chat.id, target_id)
            name = html.escape(member.user.full_name)
            state = member.status
        except TelegramError:
            name, state = "Unknown member", "unknown"
        status = str(row["status"]).upper()
        attempts = int(row["attempts"] or 0)
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Admin Approve", callback_data=f"vadmin:approve:{chat.id}:{target_id}")
        ]])
        await msg.reply_text(
            f"👤 <b>{name}</b> · <code>{target_id}</code>\n"
            f"Status: <b>{status}</b> · Attempts: {attempts}/5 · Telegram: {state}",
            parse_mode="HTML",
            reply_markup=keyboard,
        )


async def verification_admin_callback(update, context):
    query = update.callback_query
    if not query or not query.data:
        return
    try:
        prefix, action, raw_chat, raw_user = query.data.split(":", 3)
        chat_id, target_id = int(raw_chat), int(raw_user)
    except (ValueError, AttributeError):
        await query.answer("Button အချက်အလက် မမှန်ပါ။", show_alert=True)
        return
    if prefix != "vadmin" or action != "approve":
        await query.answer("Action မမှန်ပါ။", show_alert=True)
        return
    if not await _admin_for_chat(context.bot, chat_id, query.from_user.id):
        await query.answer("Group Admin များသာ အတည်ပြုနိုင်ပါတယ်။", show_alert=True)
        return
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM member_verification_challenges WHERE chat_id=? AND user_id=?",
            (chat_id, target_id),
        ).fetchone()
    if not row or row["status"] not in ("pending", "review", "expired"):
        await query.answer("ဒီ Member ကို Review လုပ်၍မရတော့ပါ။", show_alert=True)
        return
    try:
        chat = await context.bot.get_chat(chat_id)
        if chat.permissions is None:
            raise RuntimeError("Group default permissions unavailable")
        member = await context.bot.get_chat_member(chat_id, target_id)
        if member.status in ("left", "kicked"):
            await query.answer("ဒီ Member က Group ထဲမှာ မရှိတော့ပါ။", show_alert=True)
            return
        await context.bot.restrict_chat_member(chat_id, target_id, permissions=chat.permissions)
    except (TelegramError, RuntimeError):
        await query.answer("ခွင့်ပြုချက် ပြန်ဖွင့်မရပါ။ Bot Admin permission စစ်ပါ။", show_alert=True)
        return
    with connect() as conn:
        conn.execute(
            "UPDATE member_verification_challenges SET status='approved' WHERE chat_id=? AND user_id=?",
            (chat_id, target_id),
        )
    log_security_event(chat_id, "verification_admin_approved", "Admin manually approved pending member", query.from_user.id, target_id)
    await query.answer("Member ကို အတည်ပြုပြီးပါပြီ။")
    try:
        await query.edit_message_text((query.message.text or "") + "\n\n✅ Admin က ခွင့်ပြုပြီးပါပြီ။", parse_mode="HTML", reply_markup=None)
    except TelegramError:
        pass
