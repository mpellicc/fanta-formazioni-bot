"""Group → supergroup migration (ADR 0039).

Telegram gives a migrated group a new chat id and refuses every call on the old
one with ChatMigrated. It announces the move with a service message in both chats
(migrate_to_chat_id in the old one, migrate_from_chat_id in the new one); either
is enough, and handling both is harmless because the move is idempotent.
"""

from telegram import Update
from telegram.ext import ContextTypes, MessageHandler, filters

from fantaformazionibot.apptypes import BotApp
from fantaformazionibot.reminders.jobs import apply_chat_migration


async def chat_migrated(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None:
        return
    if message.migrate_to_chat_id is not None:
        old_chat_id, new_chat_id = message.chat.id, message.migrate_to_chat_id
    elif message.migrate_from_chat_id is not None:
        old_chat_id, new_chat_id = message.migrate_from_chat_id, message.chat.id
    else:
        return
    apply_chat_migration(context.application, old_chat_id, new_chat_id)


def register(application: BotApp) -> None:
    # No ALLOWED_CHAT_IDS gate: moving rows that already exist reaches no one.
    application.add_handler(MessageHandler(filters.StatusUpdate.MIGRATE, chat_migrated))
