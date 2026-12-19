"""Consensual, rate-limited roast mode for group chats."""
import asyncio
import logging
import random
import re
import time
from collections import defaultdict

from database import connect as db

logger = logging.getLogger(__name__)

# Keep the roast content playful and non-threatening.
SUBJECTS = ["မင်းရဲ့ Logic", "မင်းရဲ့ အတွေး", "မင်းရဲ့ အစီအစဉ်", "မင်းရဲ့ ဆုံးဖြတ်ချက်", "မင်းရဲ့ အပြော", "မင်းရဲ့ အလုပ်", "မင်းရဲ့ အာရုံ", "မင်းရဲ့ အိုင်ဒီယာ", "မင်းရဲ့ ခန့်မှန်းချက်", "မင်းရဲ့ စွမ်းဆောင်ရည်"]
METAPHORS = ["ဘက်ထရီ ၁% နဲ့ ပြေးနေတဲ့ဖုန်း", "လိုင်းမမိတဲ့ Wi-Fi", "Update မတက်တဲ့ App", "Error တက်နေတဲ့ Software", "ဖွင့်မရတဲ့ ZIP ဖိုင်", "မီးမလာတဲ့ မီးသီး", "လမ်းပျောက်နေတဲ့ GPS", "အသံမထွက်တဲ့ Speaker", "အလုပ်မလုပ်တဲ့ Remote", "Loading မှာပဲ ရပ်နေတဲ့ Game"]
OPENERS = ["ဟေ့", "အေး", "တကယ်ပြောတာ", "နားထောင်ဦး", "တစ်ခုတော့ရှိတယ်", "အမှန်အတိုင်းပြောရရင်", "စဉ်းစားကြည့်ဦး", "သတိထားဦး", "ပြောရမယ်ဆို", "အံ့ဩစရာပဲ"]
ENDINGS = ["တော်တော်ထူးခြားတယ်နော်။", "ဒါကတော့ မင်းရဲ့ Signature ပဲ။", "ဒီအဆင့်ကိုတော့ မလွယ်ဘူး။", "အဲဒီအပိုင်းမှာတော့ မင်းက Champion ပဲ။", "ဒီလောက်နဲ့တောင် အံ့ဩရတယ်။", "ခဏလောက် Restart ချလိုက်ဦး။", "တစ်ချက်လောက် Update လုပ်ဖို့လိုနေပြီ။", "အဲဒါကိုတော့ History ထဲမှတ်ထားရမယ်။", "တကယ်ကို မေ့မရနိုင်ဘူး။", "တစ်ကမ္ဘာလုံးက စောင့်ကြည့်နေပြီ။"]

ACTIVE = {}
LAST_START = defaultdict(float)
MAX_LINES = 20
INTERVAL = 2.0
START_COOLDOWN = 30.0


def init_roast_mode():
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS roast_optins (
            chat_id BIGINT NOT NULL,
            user_id BIGINT NOT NULL,
            username TEXT NOT NULL DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 0,
            updated_at DOUBLE PRECISION NOT NULL,
            PRIMARY KEY(chat_id, user_id)
        )""")


def _variants():
    for opener in OPENERS:
        for subject in SUBJECTS:
            for metaphor in METAPHORS:
                for ending in ENDINGS:
                    yield f"{opener}၊ {subject} က {metaphor} လိုပဲ။ {ending}"


LINES = tuple(_variants())


async def roastme_command(update, context):
    msg, user, chat = update.effective_message, update.effective_user, update.effective_chat
    if not msg or not user or not chat or chat.type not in ("group", "supergroup"):
        if msg:
            await msg.reply_text("ဒီ command ကို Group ထဲမှာ သုံးပါ။")
        return

    action = context.args[0].lower() if context.args else ""
    if action not in ("on", "off", "status"):
        await msg.reply_text(
            "အသုံးပြုပုံ: /roastme on | /roastme off | /roastme status\n"
            "ကိုယ်တိုင်ခွင့်ပြုထားမှသာ ကိုယ့်ကို Roast လုပ်နိုင်ပါတယ်။"
        )
        return

    try:
        if action == "status":
            with db() as conn:
                row = conn.execute(
                    "SELECT enabled FROM roast_optins WHERE chat_id=? AND user_id=?",
                    (chat.id, user.id),
                ).fetchone()
            enabled = bool(row and row["enabled"])
            await msg.reply_text(
                "ဒီ Group မှာ Roast ခွင့်ပြုထားပါတယ်။" if enabled
                else "ဒီ Group မှာ Roast ခွင့်ပြုမထားသေးပါ။ /roastme on နဲ့ ဖွင့်နိုင်ပါတယ်။"
            )
            return

        enabled = int(action == "on")
        username = (user.username or "").lstrip("@").lower()
        with db() as conn:
            conn.execute("""INSERT INTO roast_optins(chat_id,user_id,username,enabled,updated_at)
                VALUES(?,?,?,?,?) ON CONFLICT(chat_id,user_id) DO UPDATE SET
                username=excluded.username, enabled=excluded.enabled, updated_at=excluded.updated_at""",
                (chat.id, user.id, username, enabled, time.time()))
        await msg.reply_text(
            "Roast ခွင့်ပြုထားပါပြီ။ ဒီ Group မှာ တစ်ခါဖွင့်ထားရင် ဆက်လက်မှတ်ထားပါမယ်။"
            if enabled else "Roast ခွင့်ပြုချက် ပိတ်ပြီးပါပြီ။"
        )
    except Exception:
        logger.exception("Failed to update roast opt-in (chat_id=%s, user_id=%s)", chat.id, user.id)
        await msg.reply_text("Roast ခွင့်ပြုချက် သိမ်းဆည်းရာမှာ Database Error ဖြစ်နေပါတယ်။ Log ကိုစစ်ဆေးပါ။")


async def roast_command(update, context):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat or chat.type not in ("group", "supergroup"):
        if msg:
            await msg.reply_text("ဒီ command ကို Group ထဲမှာ သုံးပါ။")
        return

    if not context.args or not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", context.args[0]):
        await msg.reply_text(
            "အသုံးပြုပုံ: /roast @username\n"
            "Target က ဒီ Group ထဲမှာ /roastme on နဲ့ ကိုယ်တိုင်ခွင့်ပြုထားရပါမယ်။"
        )
        return

    username = context.args[0][1:].lower()
    try:
        with db() as conn:
            row = conn.execute(
                """SELECT user_id FROM roast_optins
                   WHERE chat_id=? AND username=? AND enabled=1
                   LIMIT 1""",
                (chat.id, username),
            ).fetchone()
    except Exception:
        logger.exception("Failed to check roast opt-in (chat_id=%s, username=%s)", chat.id, username)
        await msg.reply_text("Roast ခွင့်ပြုချက် စစ်ဆေးရာမှာ Database Error ဖြစ်နေပါတယ်။")
        return

    if not row:
        await msg.reply_text(
            "ဒီ Username ပိုင်ရှင်က ဒီ Group မှာ Roast ခွင့်ပြုမထားသေးပါ။ "
            "သူကိုယ်တိုင် /roastme on လုပ်ထားမှ စနိုင်ပါတယ်။"
        )
        return

    if chat.id in ACTIVE and not ACTIVE[chat.id].done():
        await msg.reply_text("ဒီ Group မှာ Roast လုပ်နေပြီးသားပါ။ /stoproast နဲ့ ရပ်နိုင်ပါတယ်။")
        return

    now = time.monotonic()
    remaining = START_COOLDOWN - (now - LAST_START[chat.id])
    if remaining > 0:
        await msg.reply_text(f"Roast အသစ်မစခင် စက္ကန့် {int(remaining) + 1} လောက် စောင့်ပါ။")
        return

    LAST_START[chat.id] = now
    target = context.args[0]

    async def run():
        current_task = asyncio.current_task()
        pool = list(LINES)
        random.shuffle(pool)
        try:
            for line in pool[:MAX_LINES]:
                await context.bot.send_message(chat_id=chat.id, text=f"{target} {line}")
                await asyncio.sleep(INTERVAL)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Roast delivery failed (chat_id=%s, target=%s)", chat.id, target)
            try:
                await context.bot.send_message(
                    chat_id=chat.id,
                    text="Roast စာတိုပို့ရာမှာ Telegram API Error ဖြစ်သွားပါတယ်။ Bot ရဲ့ Group Permission နဲ့ Log ကိုစစ်ပါ။",
                )
            except Exception:
                logger.exception("Could not send roast failure notice (chat_id=%s)", chat.id)
        finally:
            if ACTIVE.get(chat.id) is current_task:
                ACTIVE.pop(chat.id, None)

    task = asyncio.create_task(run())
    ACTIVE[chat.id] = task
    await msg.reply_text(
        f"{target} က Roast ခွင့်ပြုထားတဲ့အတွက် စတင်ပါပြီ။ "
        f"စာတို {MAX_LINES} ကြောင်းအထိ ပို့မယ်။ ရပ်ရန် /stoproast"
    )


async def stop_roast_command(update, context):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat:
        return
    task = ACTIVE.get(chat.id)
    if task and not task.done():
        task.cancel()
        await msg.reply_text("Roast ရပ်လိုက်ပါပြီ။")
    else:
        await msg.reply_text("လက်ရှိ Roast လုပ်နေခြင်း မရှိပါ။")
