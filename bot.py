import logging
import os
import sqlite3
from datetime import datetime, timezone

from dotenv import load_dotenv
from telegram import (
    Update,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ConversationHandler,
    ContextTypes,
    filters,
)

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
WEBHOOK_PATH = os.getenv("WEBHOOK_PATH", "timebook-webhook").strip().strip("/")
DATABASE_PATH = os.getenv("DB_PATH", "timebook.db")
ADMIN_IDS = {
    int(value.strip())
    for value in os.getenv("ADMIN_IDS", "").split(",")
    if value.strip().isdigit()
}

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is not set.")
if not WEBHOOK_SECRET:
    raise RuntimeError("WEBHOOK_SECRET is not set.")
if not (1 <= len(WEBHOOK_SECRET) <= 256):
    raise RuntimeError("WEBHOOK_SECRET must be 1 to 256 characters.")
if any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for ch in WEBHOOK_SECRET):
    raise RuntimeError("WEBHOOK_SECRET can contain only letters, numbers, _ and -.")

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("timebook")

CONSENT, NAME, PHONE, DESCRIPTION = range(4)


def init_db():
    with sqlite3.connect(DATABASE_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_user_id INTEGER NOT NULL,
                username TEXT,
                full_name TEXT NOT NULL,
                phone TEXT NOT NULL,
                description TEXT NOT NULL,
                category TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        conn.commit()


def classify_request(description: str) -> str:
    """Simple keyword sorting. This is not medical diagnosis or AI."""
    text = description.casefold()
    groups = {
        "دندان‌پزشکی": ["دندان", "لثه", "ارتودنسی", "عصب‌کشی"],
        "پوست و مو": ["پوست", "مو", "جوش", "ریزش مو"],
        "چشم‌پزشکی": ["چشم", "بینایی", "عینک"],
        "عمومی": ["سرماخوردگی", "تب", "سرفه", "معاینه"],
    }
    for category, keywords in groups.items():
        if any(word in text for word in keywords):
            return category
    return "نیازمند بررسی پذیرش"


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    keyboard = [[
        InlineKeyboardButton("می‌پذیرم و ادامه می‌دهم", callback_data="consent_yes"),
        InlineKeyboardButton("لغو", callback_data="consent_no"),
    ]]
    await update.message.reply_text(
        "سلام. به سامانه پذیرش Time Book خوش آمدی.\n\n"
        "برای ثبت درخواست، اطلاعاتی مثل نام، شماره تماس و شرح کوتاه درخواست دریافت می‌شود "
        "و برای پیگیری در اختیار پذیرش قرار می‌گیرد.\n"
        "این ربات تشخیص پزشکی یا توصیه درمانی ارائه نمی‌کند.\n\n"
        "با ادامه، با ثبت این اطلاعات برای پیگیری درخواست موافقت می‌کنی؟",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    return CONSENT


async def consent_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.data == "consent_no":
        await query.edit_message_text("درخواست ثبت نشد. هر زمان خواستی می‌توانی دوباره /start را بزنی.")
        return ConversationHandler.END

    await query.edit_message_text("لطفاً نام و نام خانوادگی خود را وارد کن:")
    return NAME


async def receive_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name = update.message.text.strip()
    if len(name) < 3 or len(name) > 100:
        await update.message.reply_text("نام باید بین ۳ تا ۱۰۰ نویسه باشد. دوباره وارد کن:")
        return NAME
    context.user_data["full_name"] = name
    keyboard = [[KeyboardButton("ارسال شماره تماس", request_contact=True)]]
    await update.message.reply_text(
        "شماره تماس را با دکمه زیر ارسال کن یا شماره را به‌صورت دستی بنویس:",
        reply_markup=ReplyKeyboardMarkup(keyboard, resize_keyboard=True, one_time_keyboard=True),
    )
    return PHONE


async def receive_phone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.contact:
        contact = update.message.contact
        if contact.user_id and contact.user_id != update.effective_user.id:
            await update.message.reply_text("لطفاً شماره تماس خودت را ارسال کن یا آن را دستی بنویس.")
            return PHONE
        phone = contact.phone_number
    else:
        phone = update.message.text.strip()
        digits = "".join(ch for ch in phone if ch.isdigit())
        if len(digits) < 8 or len(digits) > 15:
            await update.message.reply_text("شماره واردشده معتبر به نظر نمی‌رسد. دوباره وارد کن:")
            return PHONE

    context.user_data["phone"] = phone
    await update.message.reply_text(
        "حالا در یک پیام کوتاه توضیح بده برای چه موضوعی درخواست داری:",
        reply_markup=ReplyKeyboardRemove(),
    )
    return DESCRIPTION


async def receive_description(update: Update, context: ContextTypes.DEFAULT_TYPE):
    description = update.message.text.strip()
    if len(description) < 5 or len(description) > 1500:
        await update.message.reply_text("شرح درخواست باید بین ۵ تا ۱۵۰۰ نویسه باشد. دوباره بنویس:")
        return DESCRIPTION

    user = update.effective_user
    full_name = context.user_data.get("full_name", "ثبت‌نشده")
    phone = context.user_data.get("phone", "ثبت‌نشده")
    category = classify_request(description)
    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    with sqlite3.connect(DATABASE_PATH) as conn:
        cursor = conn.execute(
            """INSERT INTO requests
               (telegram_user_id, username, full_name, phone, description, category, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (user.id, user.username, full_name, phone, description, category, created_at),
        )
        request_id = cursor.lastrowid
        conn.commit()

    await update.message.reply_text(
        f"درخواستت ثبت شد.\n\n"
        f"کد پیگیری: TB-{request_id:05d}\n"
        f"دسته‌بندی اولیه: {category}\n\n"
        "این دسته‌بندی فقط برای مرتب‌سازی درخواست‌هاست و تشخیص پزشکی محسوب نمی‌شود.",
        reply_markup=ReplyKeyboardRemove(),
    )

    admin_text = (
        f"درخواست جدید Time Book\n"
        f"کد: TB-{request_id:05d}\n"
        f"نام: {full_name}\n"
        f"شماره: {phone}\n"
        f"دسته‌بندی اولیه: {category}\n"
        f"شرح: {description}\n"
        f"شناسه تلگرام: {user.id}"
    )
    for admin_id in ADMIN_IDS:
        try:
            await context.bot.send_message(chat_id=admin_id, text=admin_text)
        except Exception:
            logger.exception("Could not notify admin %s", admin_id)

    context.user_data.clear()
    return ConversationHandler.END


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text(
        "فرایند ثبت درخواست لغو شد.",
        reply_markup=ReplyKeyboardRemove(),
    )
    return ConversationHandler.END


async def health_check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Time Book is online.")


def main():
    init_db()

    render_url = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
    if not render_url:
        raise RuntimeError("RENDER_EXTERNAL_URL is missing. Deploy this app as a Render Web Service.")

    application = Application.builder().token(BOT_TOKEN).build()

    conversation = ConversationHandler(
        entry_points=[CommandHandler("start", start)],
        states={
            CONSENT: [CallbackQueryHandler(consent_choice, pattern=r"^consent_(yes|no)$")],
            NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_name)],
            PHONE: [
                MessageHandler(filters.CONTACT, receive_phone),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_phone),
            ],
            DESCRIPTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_description)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        allow_reentry=True,
    )

    application.add_handler(CommandHandler("health", health_check))
    application.add_handler(conversation)

    logger.info("Starting Time Book webhook service.")
    application.run_webhook(
        listen="0.0.0.0",
        port=int(os.getenv("PORT", "10000")),
        url_path=WEBHOOK_PATH,
        webhook_url=f"{render_url}/{WEBHOOK_PATH}",
        secret_token=WEBHOOK_SECRET,
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    main()
