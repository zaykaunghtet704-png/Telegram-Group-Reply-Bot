"""Owner-only roast message sender.

Sends a small, bounded number of playful one-line messages separately.
"""
import asyncio
import logging
import os
import random
import re

logger = logging.getLogger(__name__)
OWNER_ID = int(os.getenv("OWNER_ID", "7974865879") or 7974865879)
ALLOWED_COUNTS = (1, 3, 5)
MESSAGE_INTERVAL_SECONDS = 1.0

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
        await msg.reply_text(
            "အသုံးပြုပုံ: /roast @username 5\nအရေအတွက်: 1, 3, 5"
        )
        return

    try:
        count = int(args[1])
    except (TypeError, ValueError):
        count = 0

    if count not in ALLOWED_COUNTS:
        await msg.reply_text("အရေအတွက်ကို 1၊ 3 သို့မဟုတ် 5 ရွေးပါ။")
        return

    target = args[0]
    for index in range(count):
        line = random.choice(ROAST_LINES)
        await msg.reply_text(f"{target} — {line}")
        if index < count - 1:
            await asyncio.sleep(MESSAGE_INTERVAL_SECONDS)


async def stop_roast_command(update, context):
    msg = update.effective_message
    if msg:
        await msg.reply_text(
            "Roast ပို့ခြင်းကို အများဆုံး 5 စောင်အထိသာ ခွင့်ပြုထားပါတယ်။"
        )
