import asyncio
import logging
import os
from contextlib import suppress

from aiohttp import web
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

try:
    import asyncpg
except ImportError:
    asyncpg = None


BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_TELEGRAM_ID = int(os.getenv("OWNER_TELEGRAM_ID", "6939310373"))
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
PORT = int(os.getenv("PORT", "3000"))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("telegram-assistant")

db_pool = None
started_at = None


def is_owner(update: Update) -> bool:
    user = update.effective_user
    return bool(user and user.id == OWNER_TELEGRAM_ID)


async def reject_non_owner(update: Update) -> bool:
    if is_owner(update):
        return False
    if update.effective_message:
        await update.effective_message.reply_text("Unauthorized user.")
    return True


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await reject_non_owner(update):
        return
    await update.effective_message.reply_text("Hello boss, how can I help you?")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await reject_non_owner(update):
        return
    message = (
        "Your Telegram Assistant\n\n"
        "You can give me instructions in normal language. The control bot is "
        "being prepared first; personal-account actions will become available "
        "after a separate secure authorization step.\n\n"
        "Available commands:\n"
        "/start - Open the assistant\n"
        "/help - Show this help\n"
        "/status - Check service and database status\n"
        "/connect - See the secure account-connection status"
    )
    await update.effective_message.reply_text(message)


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await reject_non_owner(update):
        return
    db_status = "not configured"
    if DATABASE_URL:
        db_status = "connected" if db_pool is not None else "unavailable"
    await update.effective_message.reply_text(
        "Assistant status\n"
        "Control bot: running\n"
        f"Neon database: {db_status}\n"
        "Personal Telegram account: not connected"
    )


async def connect_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await reject_non_owner(update):
        return
    await update.effective_message.reply_text(
        "Your personal Telegram account is not connected yet. "
        "For your security, never send Telegram login codes, 2-step "
        "verification passwords, or session files to this bot. "
        "A separate authorization method on your own trusted device "
        "must be set up before account actions can be enabled."
    )


async def text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await reject_non_owner(update):
        return
    await update.effective_message.reply_text(
        "I received your instruction. Personal-account actions are not enabled "
        "until the separate secure account-authorization step is completed. "
        "You can use /help to see the current setup."
    )


async def health(request: web.Request) -> web.Response:
    return web.json_response(
        {
            "ok": True,
            "service": "telegram-personal-assistant",
            "database": "connected" if db_pool is not None else (
                "not_configured" if not DATABASE_URL else "unavailable"
            ),
        }
    )


async def init_database() -> None:
    global db_pool
    if not DATABASE_URL:
        logger.info("DATABASE_URL is not configured; running without database.")
        return
    if asyncpg is None:
        logger.warning("asyncpg is unavailable; database features are disabled.")
        return
    try:
        db_pool = await asyncpg.create_pool(
            DATABASE_URL,
            min_size=1,
            max_size=5,
            command_timeout=30,
            ssl="require",
        )
        async with db_pool.acquire() as connection:
            await connection.execute("SELECT 1")
        logger.info("Neon PostgreSQL connection established.")
    except Exception:
        logger.exception("Could not connect to PostgreSQL.")
        db_pool = None


async def run() -> None:
    global db_pool
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing. Add it to your hosting environment.")

    await init_database()

    application = Application.builder().token(BOT_TOKEN).build()
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CommandHandler("connect", connect_command))
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, text_message)
    )

    web_app = web.Application()
    web_app.router.add_get("/", health)
    web_app.router.add_get("/health", health)
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info("Health server listening on port %s.", PORT)

    try:
        await application.initialize()
        await application.start()
        if application.updater is None:
            raise RuntimeError("Telegram polling updater is unavailable.")
        await application.updater.start_polling(drop_pending_updates=False)
        logger.info("Telegram assistant is running.")
        await asyncio.Event().wait()
    finally:
        if application.updater and application.updater.running:
            await application.updater.stop()
        if application.running:
            await application.stop()
        await application.shutdown()
        await runner.cleanup()
        if db_pool is not None:
            await db_pool.close()


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        logger.info("Shutdown requested.")
