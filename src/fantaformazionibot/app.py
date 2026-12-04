import logging
from datetime import time, timedelta

from telegram.ext import (
    AIORateLimiter,
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    filters,
)

from fantaformazionibot.apptypes import BotApp
from fantaformazionibot.calendar.base import create_provider
from fantaformazionibot.config import TIMEZONE, Settings
from fantaformazionibot.models import Subscription
from fantaformazionibot.reminders.jobs import refresh_calendar, refresh_calendar_job
from fantaformazionibot.storage.repository import Repository
from fantaformazionibot.telegram import callbacks, chatmember, inline, migration
from fantaformazionibot.telegram.commands import (
    help_command,
    lineup_confirmed_command,
    next_deadline_command,
    roster_command,
    set_offsets_command,
    start_command,
    subscribe_command,
    subscription_status_command,
    unknown_command,
    unsubscribe_command,
)
from fantaformazionibot.telegram.errors import (
    PollingNetworkMonitor,
    error_handler,
    polling_noise_digest_job,
    polling_outage_check_job,
)
from fantaformazionibot.telegram.events import record_process_event

logger = logging.getLogger(__name__)


def setup_logging() -> None:
    logging.basicConfig(
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        level=logging.INFO,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    # Library warnings go through the `warnings` module, which bypasses the format
    # above and emits unparsable lines. Route them into logging so they follow the
    # same contract (ADR 0028). Warnings raised at import time, before this runs,
    # still escape — see the known limit in that ADR.
    logging.captureWarnings(True)


async def _post_init(application: BotApp) -> None:
    """Seed the channel subscription, fetch the calendar, schedule reminders."""
    settings: Settings = application.bot_data["settings"]
    repository: Repository = application.bot_data["repository"]

    repository.upsert_subscription(
        Subscription(
            chat_id=settings.channel_chat_id,
            chat_type="channel",
            reminder_offsets=tuple(
                int(offset.total_seconds()) for offset in settings.reminder_offsets
            ),
            origin="env",
        )
    )
    repository.prune_channel_subscriptions(settings.channel_chat_id)
    record_process_event(repository, "startup", "ok")
    await refresh_calendar(application)


def run() -> None:
    setup_logging()
    settings = Settings()

    # A reminder round fires one send per chat in a single burst; the rate limiter keeps it
    # under Telegram's limits and, with max_retries > 0, retries a 429 (RetryAfter) instead
    # of losing the reminder (ADR 0036). The default max_retries is 0 (throttle, no retry).
    application = (
        ApplicationBuilder()
        .token(settings.token)
        .rate_limiter(AIORateLimiter(max_retries=3))
        .post_init(_post_init)
        .build()
    )
    application.bot_data["settings"] = settings
    application.bot_data["repository"] = Repository(settings.database_path)
    application.bot_data["provider"] = create_provider(settings)
    application.bot_data["polling_monitor"] = PollingNetworkMonitor()

    # With ALLOWED_CHAT_IDS set (dev environment), other chats get silence.
    gate = filters.Chat(chat_id=settings.allowed_chat_ids) if settings.allowed_chat_ids else None
    unknown_filter = filters.COMMAND if gate is None else filters.COMMAND & gate
    application.add_handler(CommandHandler("start", start_command, filters=gate))
    application.add_handler(CommandHandler("help", help_command, filters=gate))
    application.add_handler(
        CommandHandler("prossima_scadenza", next_deadline_command, filters=gate)
    )
    application.add_handler(CommandHandler("promemoria_on", subscribe_command, filters=gate))
    application.add_handler(CommandHandler("promemoria_off", unsubscribe_command, filters=gate))
    application.add_handler(CommandHandler("promemoria", subscription_status_command, filters=gate))
    application.add_handler(CommandHandler("personalizza_orari", set_offsets_command, filters=gate))
    application.add_handler(CommandHandler("ho_schierato", lineup_confirmed_command, filters=gate))
    application.add_handler(CommandHandler("iscrizioni", roster_command, filters=gate))
    callbacks.register(application)
    inline.register(application)
    chatmember.register(application)
    migration.register(application)
    application.add_handler(MessageHandler(unknown_filter, unknown_command))
    application.add_error_handler(error_handler)

    job_queue = application.job_queue
    assert job_queue is not None
    job_queue.run_daily(
        refresh_calendar_job,
        time=settings.calendar_refresh_time.replace(tzinfo=TIMEZONE),
        name="calendar_refresh",
    )
    # Polling network errors are counted, not reported one by one (ADR 0038).
    job_queue.run_repeating(
        polling_outage_check_job, interval=timedelta(minutes=1), name="polling_outage_check"
    )
    job_queue.run_daily(
        polling_noise_digest_job, time=time(9, 0, tzinfo=TIMEZONE), name="polling_noise_digest"
    )

    logger.info("Starting long polling")
    application.run_polling()
