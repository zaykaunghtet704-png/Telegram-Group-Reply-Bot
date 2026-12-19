"""Owner-only roast text generator.

The selected count is delivered as one text document, not as repeated Telegram
messages. This avoids flooding a group or targeting a user with message spam.
"""
import io
import logging
import os
import random
import re

logger = logging.getLogger(__name__)
OWNER_ID = int(os.getenv("OWNER_ID", "7974865879") or 7974865879)

ROAST_LINES = [
    "မင်းရဲ့ Wi-Fi signal လိုပဲ အတွေးလည်း တစ်ခါတလေ ပျောက်တတ်တယ်နော်။",
    "မင်းရဲ့ Loading screen ကတော့ အတွေးထက်တောင် မြန်နေသေးတယ်။",
    "မင်းရဲ့ Plan က GPS မရှိဘဲ ခရီးထွက်သလိုပဲ။",
    "မင်းရဲ့ Logic ကို Update တစ်ခါလောက် လုပ်ကြည့်ပါဦး။",
    "မင်းရဲ့ အကြံဉာဏ်က Battery 1% နဲ့ တစ်နေ့လုံးသုံးသလိုပဲ။",
    "မင်းရဲ့ ဆုံးဖြတ်ချက်တွေက Random button ကိုနှိပ်ထားသလိုပဲ။",
    "မင်းရဲ့ အာရုံစူးစိုက်မှုက Notification တစ်ခုနဲ့တင် ပျောက်သွားတတ်တယ်။",
    "မင်းရဲ့ အစီအစဉ်ကတော့ Draft ထဲမှာပဲ အောင်မြင်နေတယ်။",
    "မင်းရဲ့ အတွေးတွေက Internet မရှိတဲ့ Browser လိုပဲ။",
    "မင်းကတော့ Error မဟုတ်ပါဘူး၊ Feature လို့ပဲ သတ်မှတ်လိုက်မယ်။",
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
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    document = io.BytesIO(payload)
    document.name = f"roast_{count}.txt"
    await msg.reply_document(
        document=document,
        filename=document.name,
        caption=f"{target} အတွက် ဟာသစာတို {count} ကြောင်း။ စာတစ်ဖိုင်တည်းအဖြစ် ပို့ထားပါတယ်။",
    )


async def stop_roast_command(update, context):
    msg = update.effective_message
    if msg:
        await msg.reply_text("စာတိုတွေကို တစ်ဖိုင်တည်း ပို့ထားတာဖြစ်လို့ ရပ်စရာ မရှိပါ။")
