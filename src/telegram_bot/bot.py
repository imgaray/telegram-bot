"""
Telegram bot backed by OpenCode ACP.

Commands:
  /start   — greeting
  /reset   — kill and restart your ACP session
  /chatid  — print the current chat ID (handy for building the allowlist)

In groups/supergroups: responds only when @mentioned. The mention is stripped
before the text is forwarded to the ACP backend.
In private chats: responds to every message.
"""

import asyncio
import logging

from telegram import Update
from telegram.constants import ChatAction, ChatType
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from telegram_bot.config import settings
from telegram_bot.pool import SessionPool, TriageSession

logging.basicConfig(
    level=logging.DEBUG if settings.debug_acp else logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

pool = SessionPool(
    cmd=settings.acp_server_argv,
    session_mode=settings.acp_session_mode,
    idle_timeout=settings.session_idle_timeout,
    max_age=settings.session_max_age,
    history_size=settings.session_history_size,
    debug=settings.debug_acp,
)

ALLOWED = settings.allowed_chat_ids  # empty = open to all chats
TRIGGERS = settings.triggers
TRIAGE_ENABLED = settings.triage_enabled

# Track the last seen message ID per chat for reply-vs-send decisions
_last_seen_msg: dict[int, int] = {}

triage: TriageSession | None = None
if TRIAGE_ENABLED:
    triage = TriageSession(
        cmd=settings.triage_acp_server_argv,
        session_mode=settings.triage_session_mode,
        reset_interval=settings.triage_reset_interval,
        debug=settings.debug_acp,
    )

GROUP_MEMBERS = settings.group_members
if GROUP_MEMBERS:
    _members_context = "[Group members:\n" + "\n".join(
        m.model_dump_json(exclude_none=True) for m in GROUP_MEMBERS
    ) + "\n]\n"
else:
    _members_context = ""


def allowed(chat_id: int) -> bool:
    return not ALLOWED or chat_id in ALLOWED


def strip_mention(text: str, bot_username: str) -> str:
    """Remove @botname mention(s) from text and return the remainder."""
    mention = f"@{bot_username}"
    return text.replace(mention, "").strip()


# ------------------------------------------------------------------ #
# Handlers                                                             #
# ------------------------------------------------------------------ #


async def cmd_start(update: Update, _ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update.effective_chat.id):
        return
    await update.message.reply_text(
        f"Hey {update.effective_user.first_name}. Mention me with a question."
    )


async def cmd_reset(update: Update, _ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update.effective_chat.id):
        return
    await pool.reset(update.effective_chat.id)
    await update.message.reply_text("Session reset.")


async def cmd_chatid(update: Update, _ctx: ContextTypes.DEFAULT_TYPE):
    cid = update.effective_chat.id
    await update.message.reply_text(f"Chat ID: `{cid}`", parse_mode="Markdown")


async def handle_triggers(update: Update, _ctx: ContextTypes.DEFAULT_TYPE):
    # Always track latest message ID per chat (runs on every message via group=-1)
    _last_seen_msg[update.effective_chat.id] = update.message.message_id

    if not TRIGGERS or not allowed(update.effective_chat.id):
        return
    text = update.message.text or ""
    for trigger in TRIGGERS:
        if trigger.matches(text):
            await update.message.reply_photo(open(trigger.pick_image(), "rb"))
            return


async def _respond(update: Update, ctx: ContextTypes.DEFAULT_TYPE, text: str):
    """Core response logic: send text to ACP and reply with the result."""
    await ctx.bot.send_chat_action(update.effective_chat.id, ChatAction.TYPING)

    user = update.effective_user
    display_name = user.full_name or user.username or str(user.id)

    # Build reply context if this message is a reply
    reply_context = ""
    reply_msg = update.message.reply_to_message
    if reply_msg and reply_msg.text:
        reply_author = reply_msg.from_user
        if reply_author and reply_author.id == ctx.bot.id:
            reply_name = "the assistant"
        elif reply_author:
            reply_name = reply_author.full_name or reply_author.username or str(reply_author.id)
        else:
            reply_name = "unknown"
        reply_context = f"[Replying to {reply_name}: {reply_msg.text}]\n"

    chat_id = update.effective_chat.id

    try:
        client = await pool.get(chat_id)

        # Inject members + summary + recent history only on the first message of a session
        preamble = ""
        if pool.is_new_session(chat_id):
            preamble = _members_context
            summary = pool.get_summary(chat_id)
            if summary:
                preamble += f"[Summary of previous conversation:\n{summary}\n]\n"
            history = pool.get_history(chat_id)
            if history:
                preamble += "[Recent messages:\n" + "\n".join(history) + "\n]\n"
            pool.mark_started(chat_id)

        prompt = f"{preamble}{reply_context}[{display_name}]: {text}"

        pool.record_message(chat_id, display_name, text)

        full = ""
        async for chunk in client.prompt(prompt):
            full += chunk

        if not full.strip():
            return

        pool.record_response(chat_id, full.strip())

        parts = [full[i : i + 4096] for i in range(0, len(full), 4096)]

        # Reply with threading only if other messages arrived since the trigger
        is_latest = _last_seen_msg.get(chat_id) == update.message.message_id
        if is_latest:
            await ctx.bot.send_message(chat_id, parts[0])
            for part in parts[1:]:
                await ctx.bot.send_message(chat_id, part)
        else:
            await update.message.reply_text(parts[0])
            for part in parts[1:]:
                await update.message.reply_text(part)

    except Exception:
        logger.exception("Error handling message from chat %d", chat_id)
        await update.message.reply_text("Something went wrong. Try /reset and send again.")
        await pool.reset(chat_id)


async def handle_triage(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """See every group message. Record it, and ask triage if the bot should respond."""
    if not triage or not allowed(update.effective_chat.id):
        return

    text = update.message.text or ""
    chat_type = update.effective_chat.type

    if chat_type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return

    # Don't triage messages that will already be handled directly
    bot_username = ctx.bot.username
    mentioned = f"@{bot_username}".lower() in text.lower()
    replied_to_bot = (
        update.message.reply_to_message is not None
        and update.message.reply_to_message.from_user is not None
        and update.message.reply_to_message.from_user.id == ctx.bot.id
    )
    if mentioned or replied_to_bot:
        return

    # Record the message in history (so triage and future sessions see it)
    user = update.effective_user
    display_name = user.full_name or user.username or str(user.id)
    chat_id = update.effective_chat.id
    pool.record_message(chat_id, display_name, text)

    recent = pool.get_history(chat_id)
    if not recent:
        return

    bot_recency = pool.get_bot_recency(chat_id)
    should = await triage.should_respond(recent, _members_context, bot_recency)
    if should:
        logger.info("Triage: deciding to respond in chat %d", chat_id)
        await _respond(update, ctx, text)


async def handle_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    logger.debug("incoming message chat=%s type=%s text=%r",
                 update.effective_chat.id, update.effective_chat.type,
                 (update.message.text or "")[:120])

    if not allowed(update.effective_chat.id):
        logger.debug("chat %s not in allowlist %s", update.effective_chat.id, ALLOWED)
        return

    text = update.message.text or ""
    chat_type = update.effective_chat.type

    # In groups: respond when @mentioned OR when replying to the bot's own message
    if chat_type in (ChatType.GROUP, ChatType.SUPERGROUP):
        bot_username = ctx.bot.username
        mentioned = f"@{bot_username}".lower() in text.lower()
        replied_to_bot = (
            update.message.reply_to_message is not None
            and update.message.reply_to_message.from_user is not None
            and update.message.reply_to_message.from_user.id == ctx.bot.id
        )
        if not mentioned and not replied_to_bot:
            return
        text = strip_mention(text, bot_username)
        if not text:
            return

    await _respond(update, ctx, text)


# ------------------------------------------------------------------ #
# Lifecycle                                                            #
# ------------------------------------------------------------------ #


async def _reaper(interval: int = 300):
    while True:
        await asyncio.sleep(interval)
        await pool.reap_idle()


async def post_init(app: Application):
    asyncio.create_task(_reaper())
    logger.info(
        "Bot started. Allowed chats: %s",
        sorted(ALLOWED) if ALLOWED else "open (no allowlist)",
    )


async def post_shutdown(app: Application):
    await pool.shutdown()
    if triage:
        await triage.shutdown()


def main():
    app = (
        Application.builder()
        .token(settings.telegram_token)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("reset", cmd_reset))
    app.add_handler(CommandHandler("chatid", cmd_chatid))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_triggers), group=-1)
    if triage:
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_triage), group=1)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
