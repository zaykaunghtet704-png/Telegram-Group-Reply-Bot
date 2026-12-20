"""Abuse signals for the bot's own group-report workflow.

Telegram does not expose native report/complaint identities to bots. This module
only scores repeated use of this bot's /report command and never auto-punishes.
"""
import html
import time

from database import connect


def init_report_abuse():
    with connect() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS report_abuse_signals (
            id BIGSERIAL PRIMARY KEY,
            chat_id BIGINT NOT NULL,
            reporter_id BIGINT NOT NULL,
            report_id BIGINT NOT NULL,
            risk_score INTEGER NOT NULL,
            risk_level TEXT NOT NULL,
            signals TEXT NOT NULL DEFAULT '',
            created_at DOUBLE PRECISION NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_report_abuse_chat_time ON report_abuse_signals(chat_id,created_at DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_report_abuse_reporter_time ON report_abuse_signals(chat_id,reporter_id,created_at DESC)")


def calculate_report_risk(recent_count, same_target_count, same_reason_count):
    """Return a conservative risk score from prior reports, excluding this one."""
    score = 0
    signals = []
    if recent_count >= 4:
        score += 30
        signals.append("many reports in 10 minutes")
    elif recent_count >= 2:
        score += 15
        signals.append("multiple reports in 10 minutes")
    if same_target_count >= 2:
        score += 25
        signals.append("repeated reports against the same member")
    if same_reason_count >= 3:
        score += 20
        signals.append("repeated identical report reason")
    level = "high" if score >= 50 else "medium" if score >= 25 else "low"
    return {"score": score, "level": level, "signals": signals, "blocked": recent_count >= 5}


def assess_report(chat_id, reporter_id, target_id, reason, now=None):
    now = time.time() if now is None else float(now)
    normalized = " ".join((reason or "").casefold().split())[:500]
    with connect() as conn:
        recent = conn.execute(
            "SELECT COUNT(*) n FROM member_reports WHERE chat_id=? AND reporter_id=? AND created_at>=?",
            (chat_id, reporter_id, now - 600),
        ).fetchone()["n"]
        same_target = conn.execute(
            "SELECT COUNT(*) n FROM member_reports WHERE chat_id=? AND reporter_id=? AND target_id=? AND created_at>=?",
            (chat_id, reporter_id, target_id, now - 3600),
        ).fetchone()["n"]
        same_reason = conn.execute(
            "SELECT COUNT(*) n FROM member_reports WHERE chat_id=? AND reporter_id=? AND lower(trim(reason))=? AND created_at>=?",
            (chat_id, reporter_id, normalized, now - 3600),
        ).fetchone()["n"]
    result = calculate_report_risk(int(recent), int(same_target), int(same_reason))
    result["recent_count"] = int(recent)
    return result


def record_report_risk(chat_id, reporter_id, report_id, assessment, now=None):
    if not assessment or assessment["score"] <= 0:
        return
    now = time.time() if now is None else float(now)
    signals = "; ".join(assessment["signals"])
    with connect() as conn:
        conn.execute(
            "INSERT INTO report_abuse_signals(chat_id,reporter_id,report_id,risk_score,risk_level,signals,created_at) VALUES(?,?,?,?,?,?,?)",
            (chat_id, reporter_id, report_id, assessment["score"], assessment["level"], signals, now),
        )
    try:
        from security_audit import log_security_event
        log_security_event(
            chat_id, "report_abuse_signal",
            f"Report #{report_id}: {assessment['level']} risk ({assessment['score']}) — {signals}",
            reporter_id, 0,
        )
    except Exception:
        pass


async def report_risk_command(update, context):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type not in ("group", "supergroup"):
        if msg:
            await msg.reply_text("ဒီ command ကို Group ထဲမှာ သုံးပါ။")
        return
    from security_audit import _admin_for_chat
    if not await _admin_for_chat(context.bot, chat.id, user.id):
        await msg.reply_text("Group Admin များသာ Report Abuse Risk ကြည့်နိုင်ပါတယ်။")
        return
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM report_abuse_signals WHERE chat_id=? ORDER BY id DESC LIMIT 10",
            (chat.id,),
        ).fetchall()
    if not rows:
        await msg.reply_text("🛡️ သံသယဖြစ်ဖွယ် /report အသုံးပြုမှု မှတ်တမ်းမရှိသေးပါ။")
        return
    lines = ["🛡️ <b>REPORT ABUSE SIGNALS</b>", "မှတ်ချက်: Risk Signal သာဖြစ်ပြီး Report လုပ်သူအပေါ် အပြစ်ရှိကြောင်း သက်သေမဟုတ်ပါ။"]
    for row in rows:
        lines.append(
            f"\n<b>#{row['report_id']} · {str(row['risk_level']).upper()} ({row['risk_score']}/100)</b>"
            f"\nReporter: <code>{row['reporter_id']}</code>"
            f"\n{html.escape(str(row['signals']))}"
        )
    await msg.reply_text("\n".join(lines), parse_mode="HTML")
