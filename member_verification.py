"""Button-based new-member verification for Telegram groups.

New members are restricted only when an admin enables verification.
Verification failures never trigger an automatic ban.
"""
import secrets
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ChatPermissions
from telegram.error import TelegramError

from database import connect


def init_member_verification():
    with connect() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS member_verification_settings (
            chat_id BIGINT PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 0,
            timeout_seconds INTEGER NOT NULL DEFAULT 120
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS member_verification_challenges (
            chat_id BIGINT NOT NULL,
            user_id BIGINT NOT NULL,
            token TEXT NOT NULL,
            expires_at DOUBLE PRECISION NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            answer INTEGER NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(chat_id, user_id)
        )""")
        # Backward-compatible columns for challenges created by earlier Phase 3.
        cols = {row["name"] for row in conn.execute("SELECT column_name AS name FROM information_schema.columns WHERE table_name='member_verification_challenges'")}
        if "answer" not in cols:
            conn.execute("ALTER TABLE member_verification_challenges ADD COLUMN answer INTEGER NOT NULL DEFAULT 0")
        if "attempts" not in cols:
            conn.execute("ALTER TABLE member_verification_challenges ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")


async def _is_admin(update, context):
    user, chat = update.effective_user, update.effective_chat
    if not user or not chat or chat.type not in ("group", "supergroup"):
        return False
    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
        return member.status in ("administrator", "creator")
    except TelegramError:
        return False


async def verification_command(update, context):
    if not await _is_admin(update, context):
        await update.effective_message.reply_text("Group Admin များသာ အသုံးပြုနိုင်ပါတယ်။")
        return
    chat_id = update.effective_chat.id
    args = [x.lower() for x in context.args]
    if not args or args[0] == "status":
        with connect() as conn:
            conn.execute("INSERT INTO member_verification_settings(chat_id) VALUES(?) ON CONFLICT(chat_id) DO NOTHING", (chat_id,))
            row = conn.execute("SELECT * FROM member_verification_settings WHERE chat_id=?", (chat_id,)).fetchone()
        await update.effective_message.reply_text(
            "🧩 MEMBER VERIFICATION\n"
            f"Status: {'ON' if row['enabled'] else 'OFF'}\n"
            f"Timeout: {row['timeout_seconds']} seconds\n"
            "ဖွင့်/ပိတ်: /verify on|off\n"
            "အချိန်ပြင်: /verifytime 120"
        )
        return
    if len(args) == 1 and args[0] in ("on", "off"):
        enabled = args[0] == "on"
        with connect() as conn:
            conn.execute(
                "INSERT INTO member_verification_settings(chat_id,enabled) VALUES(?,?) "
                "ON CONFLICT(chat_id) DO UPDATE SET enabled=excluded.enabled",
                (chat_id, int(enabled)),
            )
        restored = 0
        pending = 0
        if not enabled:
            try:
                chat = await context.bot.get_chat(chat_id)
                permissions = chat.permissions or ChatPermissions(
                    can_send_messages=True,
                    can_send_audios=True,
                    can_send_documents=True,
                    can_send_photos=True,
                    can_send_videos=True,
                    can_send_video_notes=True,
                    can_send_voice_notes=True,
                    can_send_polls=True,
                    can_send_other_messages=True,
                    can_add_web_page_previews=True,
                )
                with connect() as conn:
                        rows = conn.execute(
                            """SELECT user_id FROM member_verification_challenges
                            WHERE chat_id=? AND status IN ('pending','review','expired')""",
                            (chat_id,),
                        ).fetchall()
                for row in rows:
                    target_id = int(row["user_id"])
                    try:
                        member = await context.bot.get_chat_member(chat_id, target_id)
                        if member.status not in ("left", "kicked"):
                            await context.bot.restrict_chat_member(chat_id, target_id, permissions=permissions)
                            restored += 1
                        with connect() as conn:
                            conn.execute(
                                "UPDATE member_verification_challenges SET status='disabled' WHERE chat_id=? AND user_id=? AND status IN ('pending','review','expired')",
                                (chat_id, target_id),
                            )
                    except TelegramError:
                        pending += 1
            except TelegramError:
                pending = 1
        message = "🧩 Member Verification " + ("ဖွင့်ပြီးပါပြီ။" if enabled else "ပိတ်ပြီးပါပြီ။")
        if not enabled and restored:
            message += f"\n🔓 Pending Member {restored} ဦး၏ ပို့ခွင့် ပြန်ဖွင့်ပေးပြီးပါပြီ။"
        if not enabled and pending:
            message += f"\n⚠️ Member {pending} ဦး၏ Permission ကို ပြန်ဖွင့်မရပါ။ /verifypending မှာ စစ်ဆေးပါ။"
        await update.effective_message.reply_text(message)
        return
    await update.effective_message.reply_text("အသုံးပြုပုံ: /verify on|off သို့မဟုတ် /verify status")


async def verification_timeout_command(update, context):
    if not await _is_admin(update, context):
        await update.effective_message.reply_text("Group Admin များသာ အသုံးပြုနိုင်ပါတယ်။")
        return
    if len(context.args) != 1 or not context.args[0].isdigit():
        await update.effective_message.reply_text("အသုံးပြုပုံ: /verifytime 120 (30-600 စက္ကန့်)")
        return
    seconds = int(context.args[0])
    if not 30 <= seconds <= 600:
        await update.effective_message.reply_text("30 မှ 600 စက္ကန့်အတွင်း သတ်မှတ်ပါ။")
        return
    with connect() as conn:
        conn.execute(
            "INSERT INTO member_verification_settings(chat_id,timeout_seconds) VALUES(?,?) "
            "ON CONFLICT(chat_id) DO UPDATE SET timeout_seconds=excluded.timeout_seconds",
            (update.effective_chat.id, seconds),
        )
    await update.effective_message.reply_text(f"⏱ Verification အချိန်ကို {seconds} စက္ကန့် သတ်မှတ်ပြီးပါပြီ။")


async def verify_new_member(bot, chat, user):
    if not chat or not user or user.is_bot or chat.type not in ("group", "supergroup"):
        return
    with connect() as conn:
        conn.execute("INSERT INTO member_verification_settings(chat_id) VALUES(?) ON CONFLICT(chat_id) DO NOTHING", (chat.id,))
        settings = conn.execute("SELECT * FROM member_verification_settings WHERE chat_id=?", (chat.id,)).fetchone()
    if not settings["enabled"]:
        return
    try:
        member = await bot.get_chat_member(chat.id, user.id)
        if member.status in ("administrator", "creator", "restricted"):
            return
        # Use the group's configured default permissions; never invent wider permissions.
        permissions = chat.permissions
        if permissions is None:
            await bot.send_message(chat.id, "⚠️ Member Verification မစတင်နိုင်ပါ။ Group default permissions ကို မရရှိပါ။")
            return
        await bot.restrict_chat_member(chat.id, user.id, permissions=ChatPermissions(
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
        ))
    except TelegramError:
        # If Telegram permissions cannot be applied, do not pretend verification is active.
        await bot.send_message(chat.id, f"⚠️ {user.mention_html()} ကို Verification restriction မလုပ်နိုင်ပါ။ Bot Admin permission စစ်ဆေးပါ။", parse_mode="HTML")
        return

    token = secrets.token_hex(4)
    left, right = secrets.randbelow(8) + 2, secrets.randbelow(8) + 2
    answer = left + right
    choices = {answer}
    while len(choices) < 4:
        choices.add(max(2, answer + secrets.choice([-5, -3, -2, -1, 1, 2, 3, 5])))
    shuffled = list(choices)
    secrets.SystemRandom().shuffle(shuffled)
    expires = time.time() + int(settings["timeout_seconds"])
    with connect() as conn:
        conn.execute(
            """INSERT INTO member_verification_challenges(chat_id,user_id,token,expires_at,status,answer,attempts)
            VALUES(?,?,?,?, 'pending',?,0)
            ON CONFLICT(chat_id,user_id) DO UPDATE SET
            token=excluded.token, expires_at=excluded.expires_at, status='pending',
            answer=excluded.answer, attempts=0""",
            (chat.id, user.id, token, expires, answer),
        )
    buttons = [
        InlineKeyboardButton(str(value), callback_data=f"verify:{chat.id}:{user.id}:{token}:{value}")
        for value in shuffled
    ]
    keyboard = InlineKeyboardMarkup([buttons[:2], buttons[2:]])
    from security_audit import log_security_event
    log_security_event(chat.id, "verification_challenge_created", "Arithmetic CAPTCHA issued", 0, user.id)
    await bot.send_message(
        chat.id,
        f"🧩 {user.mention_html()} မင်္ဂလာပါ။ အောက်ပါ မေးခွန်းကို ဖြေပြီး Verify လုပ်ပါ။\n"
        f"<b>{left} + {right} = ?</b>\n"
        f"⏱ အချိန်: {int(settings['timeout_seconds'])} စက္ကန့်",
        reply_markup=keyboard,
        parse_mode="HTML",
    )


async def expire_verification_challenges(context):
    """Expire timed-out challenges and notify each affected group once."""
    now = time.time()
    with connect() as conn:
        rows = conn.execute(
            """UPDATE member_verification_challenges
            SET status='expired'
            WHERE status='pending' AND expires_at<=?
            RETURNING chat_id,user_id""",
            (now,),
        ).fetchall()
    if not rows:
        return
    by_chat = {}
    from security_audit import log_security_event
    for row in rows:
        chat_id = int(row["chat_id"])
        by_chat[chat_id] = by_chat.get(chat_id, 0) + 1
        log_security_event(chat_id, "verification_expired", "Verification timeout", 0, int(row["user_id"]))
    for chat_id, count in by_chat.items():
        try:
            await context.bot.send_message(
                chat_id,
                f"⏱️ Verification အချိန်ကုန်သွားသော Member {count} ဦးရှိပါတယ်။ "
                "Admin များက /verifypending မှာ စစ်ဆေးပေးပါ။",
            )
        except TelegramError:
            pass


async def verification_callback(update, context):
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    try:
        prefix, chat_raw, user_raw, token, choice_raw = query.data.split(":", 4)
        chat_id, target_id, choice = int(chat_raw), int(user_raw), int(choice_raw)
    except (ValueError, AttributeError):
        await query.answer("Verification data မမှန်ပါ။", show_alert=True)
        return
    if user.id != target_id:
        await query.answer("ဒီ Verify ခလုတ်က အခြား Member အတွက်ပါ။", show_alert=True)
        return
    invalid_challenge = False
    expired_challenge = False
    wrong_attempts = None
    review_required = False
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM member_verification_challenges WHERE chat_id=? AND user_id=?",
            (chat_id, target_id),
        ).fetchone()
        if not row or row["token"] != token or row["status"] != "pending":
            invalid_challenge = True
        elif time.time() > float(row["expires_at"]):
            conn.execute(
                "UPDATE member_verification_challenges SET status='expired' WHERE chat_id=? AND user_id=?",
                (chat_id, target_id),
            )
            expired_challenge = True
        elif choice != int(row["answer"]):
            wrong_attempts = int(row["attempts"]) + 1
            review_required = wrong_attempts >= 5
            status = "review" if review_required else "pending"
            conn.execute(
                "UPDATE member_verification_challenges SET attempts=?, status=? WHERE chat_id=? AND user_id=? AND token=?",
                (wrong_attempts, status, chat_id, target_id, token),
            )

    # Do not hold a pooled PostgreSQL connection while writing the audit log
    # or calling Telegram; concurrent verification callbacks must not exhaust
    # the pool by nesting a second connection inside the first transaction.
    if invalid_challenge:
        await query.answer("ဒီ Verification ကို အသုံးပြု၍မရတော့ပါ။", show_alert=True)
        return
    if expired_challenge:
        from security_audit import log_security_event
        log_security_event(chat_id, "verification_expired", "Verification timeout", 0, target_id)
        await query.answer("အချိန်ကုန်သွားပါပြီ။ Admin ကို ဆက်သွယ်ပါ။", show_alert=True)
        return
    if wrong_attempts is not None:
        if review_required:
            from security_audit import log_security_event
            log_security_event(chat_id, "verification_review_required", "Five incorrect CAPTCHA attempts", 0, target_id)
            await query.answer("အဖြေ ၅ ကြိမ်မှားနေပါတယ်။ Admin စစ်ဆေးရန်လိုပါသည်။", show_alert=True)
            try:
                await query.edit_message_text("⚠️ Verification မအောင်မြင်ပါ။ Admin ကို ဆက်သွယ်ပါ။")
            except TelegramError:
                pass
        else:
            await query.answer(f"အဖြေမမှန်ပါ။ ထပ်ကြိုးစားပါ ({wrong_attempts}/5)", show_alert=True)
        return
    try:
        chat = await context.bot.get_chat(chat_id)
        permissions = chat.permissions
        if permissions is None:
            raise RuntimeError("Group default permissions unavailable")
        await context.bot.restrict_chat_member(chat_id, target_id, permissions=permissions)
        with connect() as conn:
            conn.execute(
                "UPDATE member_verification_challenges SET status='verified' WHERE chat_id=? AND user_id=? AND token=?",
                (chat_id, target_id, token),
            )
        from security_audit import log_security_event
        log_security_event(chat_id, "verification_passed", "Arithmetic CAPTCHA passed", target_id, target_id)
        await query.answer("အတည်ပြုပြီးပါပြီ။")
        try:
            await query.edit_message_text(f"✅ {user.mention_html()} Verification အောင်မြင်ပါပြီ။", parse_mode="HTML")
        except TelegramError:
            pass
    except (TelegramError, RuntimeError):
        with connect() as conn:
            conn.execute(
                "UPDATE member_verification_challenges SET status='pending' WHERE chat_id=? AND user_id=? AND token=?",
                (chat_id, target_id, token),
            )
        await query.answer("Group permission ပြန်ဖွင့်မရပါ။ Admin ကို ဆက်သွယ်ပါ။", show_alert=True)
