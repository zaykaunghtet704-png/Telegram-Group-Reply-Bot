"""Owner-only roast text generator.

Creates one Telegram text message containing the requested number of playful
lines. Telegram's message-size limit is checked before sending.
"""
import logging
import os
import random
import re

logger = logging.getLogger(__name__)
OWNER_ID = int(os.getenv("OWNER_ID", "7974865879") or 7974865879)
TELEGRAM_TEXT_LIMIT = 4096

ROAST_LINES = [
    "Wi-Fi လိုပဲ မင်းအတွေးက လိုင်းပျောက်နေတယ်။",
    "မင်း Plan က Draft ထဲမှာပဲ အောင်မြင်တယ်။",
    "မင်း Logic ကို Update လုပ်ဖို့လိုနေပြီ။",
    "မင်း Loading က အတွေးထက်မြန်တယ်။",
    "မင်းဆုံးဖြတ်ချက်က Random ဆန်လွန်းတယ်။",
    "မင်း Focus က Notification နဲ့ပျောက်တယ်။",
    "မင်းအကြံက Battery 1% လိုပဲ။",
    "မင်း Browser မှာ Internet မရှိသလိုပဲ။",
    "မင်းက Error မဟုတ်ဘူး၊ Feature ပါ။",
    "မင်း Plan မှာ GPS မပါဘူးထင်တယ်။",
]


async def roast_command(update, context):
    msg = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not msg or not user or not chat or chat.type not in ("group", "supergroup"):
        if msg:
            await msg.reply_text("ဒီ command ကို Group ထဲမှာ သုံးပါ။")
        return

    if not OWNER_ID or user.id != OWNER_ID:
        await msg.reply_text("ဒီ Command ကို Bot Owner သာ အသုံးပြုနိုင်ပါတယ်။")
        return

    args = context.args or []
    if len(args) != 2 or not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", args[0]):
        await msg.reply_text("အသုံးပြုပုံ: /roast @username 100\nအရေအတွက်: 100, 200, 300")
        return

    try:
        count = int(args[1])
    except (TypeError, ValueError):
        count = 0

    if count not in (100, 200, 300):
        await msg.reply_text("အရေအတွက်ကို 100၊ 200 သို့မဟုတ် 300 ရွေးပါ။")
        return

    target = args[0]
    lines = [f"{i + 1}. {target} — {random.choice(ROAST_LINES)}" for i in range(count)]
    text = "\n".join(lines)
    if len(text.encode("utf-16-le")) // 2 > TELEGRAM_TEXT_LIMIT:
        await msg.reply_text(
            "ဒီအရေအတွက်က Telegram စာတစ်စောင်ရဲ့ အများဆုံးအရှည်ကို ကျော်နေပါတယ်။ "
            "100 ကိုရွေးပြီး စမ်းကြည့်ပါ။"
        )
        return

    await msg.reply_text(text)


async def stop_roast_command(update, context):
    msg = update.effective_message
    if msg:
        await msg.reply_text("Roast ကို စာတစ်စောင်တည်းအဖြစ် ပို့တာဖြစ်လို့ ရပ်စရာ မရှိပါ။")
