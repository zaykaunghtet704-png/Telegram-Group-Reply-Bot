"""Owner-controlled, one-message playful roast command."""
import logging
import os
import random
import re

logger = logging.getLogger(__name__)
OWNER_ID = int(os.getenv("OWNER_ID", "7974865879") or 7974865879)

# Light, non-threatening jokes only; one message per command.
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


async def roastme_command(update, context):
    msg = update.effective_message
    if msg:
        await msg.reply_text(
            "Roast ကို Bot Owner ကသာ စတင်နိုင်ပါတယ်။ "
            "တစ်ကြိမ်လျှင် ဟာသစာတိုတစ်ကြောင်းသာ ပို့ပါတယ်။"
        )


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

    target = context.args[0] if context.args else ""
    if not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", target):
        await msg.reply_text("အသုံးပြုပုံ: /roast @username")
        return

    await msg.reply_text(f"{target} {random.choice(ROAST_LINES)}")


async def stop_roast_command(update, context):
    msg = update.effective_message
    if msg:
        await msg.reply_text("Roast က တစ်ကြိမ်စာသာ ပို့တာဖြစ်လို့ ရပ်စရာ မရှိပါ။")
