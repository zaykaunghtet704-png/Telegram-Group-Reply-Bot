"""Inline moderation actions shown after an offending message is deleted."""
import html
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ChatPermissions
from telegram.error import TelegramError

from database import connect

OWNER_ID = 7974865879


def init_action_db():
    with connect() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS moderation_action_cases (
            id BIGSERIAL PRIMARY KEY,
            chat_id BIGINT NOT NULL,
            target_id BIGINT NOT NULL,
            reason TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at DOUBLE PRECISION NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_mod_action_pending ON moderation_action_cases(chat_id,status,created_at)")


async def send_violation_panel(bot, chat_id, user, reason):
    """Post a compact action panel after the original offending message is deleted."""
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO moderation_action_cases(chat_id,target_id,reason,created_at) VALUES(?,?,?,?)",
            (chat_id, user.id, str(reason)[:250], time.time()),
        )
        case_id = cur.lastrowid

    # Admins are moderated too, but Telegram does not let a bot sanction
    # another administrator. Give every case a review action; only ordinary
    # members receive Warn/Mute/Ban controls.
    try:
        target_member = await bot.get_chat_member(chat_id, user.id)
        target_is_admin = target_member.status in ("administrator", "creator")
        target_status_known = True
    except TelegramError:
        # Fail closed: if Telegram cannot confirm the target's role, do not
        # expose sanction buttons. Admins must review the case manually.
        target_is_admin = True
        target_status_known = False
    rows = []
    if target_status_known and not target_is_admin:
        rows.append([
            InlineKeyboardButton("⚠️ Warn", callback_data=f"modact:{case_id}:warn"),
            InlineKeyboardButton("🔇 Mute 1h", callback_data=f"modact:{case_id}:mute"),
            InlineKeyboardButton("⛔ Ban", callback_data=f"modact:{case_id}:ban"),
        ])
    rows.append([InlineKeyboardButton("🔎 Admin Review", callback_data=f"modact:{case_id}:review")])
    keyboard = InlineKeyboardMarkup(rows)
    mention = user.mention_html()
    await bot.send_message(
        chat_id,
        f"🛡️ <b>မြအေး • Group Security</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"👤 Member: {mention}\n"
        f"⚠️ Reason: {html.escape(str(reason))}\n"
        f"🗑️ Message: Deleted\n\n"
        f"အရေးယူမှုကို Admin က ရွေးချယ်ပါ။",
        parse_mode="HTML",
        reply_markup=keyboard,
        disable_web_page_preview=True,
    )


async def moderation_action_callback(update, context, owner_id=OWNER_ID):
    query = update.callback_query
    if not query or not query.data or not query.data.startswith("modact:"):
        return False

    try:
        _, raw_case_id, action = query.data.split(":", 2)
        case_id = int(raw_case_id)
    except (ValueError, TypeError):
        await query.answer("Button အချက်အလက် မမှန်ကန်ပါ။", show_alert=True)
        return True

    chat = query.message.chat if query.message else None
    if not chat or chat.type not in ("group", "supergroup"):
        await query.answer("Group ထဲမှာသာ အသုံးပြုနိုင်ပါတယ်။", show_alert=True)
        return True

    # Every click is re-authorized; never trust the person who received the button.
    if owner_id and query.from_user.id == owner_id:
        is_admin = True
    else:
        try:
            actor = await context.bot.get_chat_member(chat.id, query.from_user.id)
            is_admin = actor.status in ("administrator", "creator")
        except TelegramError:
            is_admin = False
    if not is_admin:
        await query.answer("Group Admin များသာ အရေးယူနိုင်ပါတယ်။", show_alert=True)
        return True

    with connect() as conn:
        case = conn.execute(
            "SELECT * FROM moderation_action_cases WHERE id=? AND chat_id=?",
            (case_id, chat.id),
        ).fetchone()

    if not case or case["status"] != "pending":
        await query.answer("ဒီအမှုကို အရေးယူပြီးပါပြီ သို့မဟုတ် သက်တမ်းကုန်သွားပါပြီ။", show_alert=True)
        return True
    if action == "review":
        with connect() as conn:
            claimed = conn.execute(
                "UPDATE moderation_action_cases SET status='reviewed' "
                "WHERE id=? AND chat_id=? AND status='pending'",
                (case_id, chat.id),
            )
        if claimed.rowcount != 1:
            await query.answer("ဒီအမှုကို အခြား Admin က ကိုင်တွယ်နေပါပြီ။", show_alert=True)
            return True
        from security_audit import log_security_event
        log_security_event(chat.id, "moderation_reviewed", case["reason"], query.from_user.id, int(case["target_id"]))
        await query.answer("Review မှတ်တမ်းတင်ပြီးပါပြီ။")
        try:
            await query.edit_message_text(
                (query.message.text or "") + f"\n\n🔎 Admin Review ပြီးပါပြီ။\n👮 By: {query.from_user.mention_html()}",
                parse_mode="HTML",
                reply_markup=None,
            )
        except TelegramError:
            pass
        return True

    if action not in ("warn", "mute", "ban"):
        await query.answer("အရေးယူမှု မမှန်ကန်ပါ။", show_alert=True)
        return True

    target_id = int(case["target_id"])
    if owner_id and target_id == owner_id:
        await query.answer("Bot Owner ကို အရေးယူ၍မရပါ။", show_alert=True)
        return True

    try:
        target = await context.bot.get_chat_member(chat.id, target_id)
        if target.status in ("administrator", "creator"):
            await query.answer("Group Admin ကို ဒီ Button ကနေ အရေးယူလို့မရပါ။", show_alert=True)
            return True
        if target.status in ("left", "kicked"):
            await query.answer("ဒီ Member က Group ထဲမှာ မရှိတော့ပါ။", show_alert=True)
            return True
    except TelegramError:
        await query.answer("Member အချက်အလက် စစ်ဆေးမရပါ။", show_alert=True)
        return True

    # Claim the case atomically so two admins cannot apply the same action twice.
    with connect() as conn:
        claimed = conn.execute(
            "UPDATE moderation_action_cases SET status='processing' "
            "WHERE id=? AND chat_id=? AND status='pending'",
            (case_id, chat.id),
        )
    if claimed.rowcount != 1:
        await query.answer("ဒီအမှုကို အခြား Admin က ကိုင်တွယ်နေပါပြီ။", show_alert=True)
        return True

    try:
        if action == "warn":
            from moderation import add_warning, get_settings as get_moderation_settings
            settings = get_moderation_settings(chat.id)
            _, total, result = await add_warning(
                context.bot, chat.id, target_id, query.from_user.id,
                case["reason"], settings,
            )
            outcome = f"⚠️ Warn {total}/{settings['warn_limit']} ပေးပြီးပါပြီ။\n{result}"
        elif action == "mute":
            await context.bot.restrict_chat_member(
                chat.id, target_id,
                permissions=ChatPermissions(
                    can_send_messages=False,
                    can_send_audios=False,
                    can_send_documents=False,
                    can_send_photos=False,
                    can_send_videos=False,
                    can_send_video_notes=False,
                    can_send_voice_notes=False,
                    can_send_polls=False,
                    can_send_other_messages=False,
                    can_add_web_page_previews=False,
                ),
                until_date=int(time.time()) + 3600,
            )
            outcome = "🔇 Member ကို ၁ နာရီ Mute လုပ်ပြီးပါပြီ။"
        else:
            await context.bot.ban_chat_member(chat.id, target_id)
            outcome = "⛔ Member ကို Ban လုပ်ပြီးပါပြီ။"
    except Exception as exc:
        with connect() as conn:
            conn.execute(
                "UPDATE moderation_action_cases SET status='pending' WHERE id=? AND status='processing'",
                (case_id,),
            )
        await query.answer(f"မအောင်မြင်ပါ။ Bot Admin Permission စစ်ပါ ({type(exc).__name__})။", show_alert=True)
        return True

    with connect() as conn:
        conn.execute(
            "UPDATE moderation_action_cases SET status=? WHERE id=? AND status='processing'",
            (action, case_id),
        )
    from security_audit import log_security_event
    log_security_event(chat.id, "moderation_" + action, case["reason"], query.from_user.id, target_id)
    await query.answer("အရေးယူမှု ပြီးပါပြီ။")
    try:
        await query.edit_message_text(
            (query.message.text or "") + f"\n\n{outcome}\n👮 By: {query.from_user.mention_html()}",
            parse_mode="HTML",
            reply_markup=None,
        )
    except TelegramError:
        pass
    return True
