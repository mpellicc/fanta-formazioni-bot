"""JobQueue wiring: calendar refresh and exact-time reminder jobs. See ADR 0005."""

import logging
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from telegram import InlineKeyboardMarkup
from telegram.constants import ChatType, ParseMode
from telegram.error import ChatMigrated
from telegram.ext import ContextTypes

from fantaformazionibot.apptypes import BotApp
from fantaformazionibot.calendar.base import CalendarProvider
from fantaformazionibot.config import Settings
from fantaformazionibot.models import Matchday, PlannedReminder, Subscription
from fantaformazionibot.reminders import planner
from fantaformazionibot.storage.repository import MigrationOutcome, Repository
from fantaformazionibot.telegram import keyboards, messages
from fantaformazionibot.telegram.errors import is_dead_chat_error
from fantaformazionibot.telegram.events import log_event, record_process_event

logger = logging.getLogger(__name__)

REMINDER_JOB_PREFIX = "reminder:"
STALE_KICKOFF_THRESHOLD = timedelta(days=3)
# How late a reminder job may fire and still be described by its planned instant.
SCHEDULING_TOLERANCE = timedelta(seconds=5)
# A reminder round fires one job per chat at the same instant, dispatched serially on the
# event loop; APScheduler drops any job whose callback starts later than this past its planned
# time (default 1s), which would silently lose the tail of a large burst. 30s absorbs the
# dispatch spread of far more chats than we will ever have while still discarding a stale job
# (ADR 0036). Scoped to reminder jobs, so the daily refresh keeps the stricter default.
REMINDER_MISFIRE_GRACE = timedelta(seconds=30)


async def refresh_calendar_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    await refresh_calendar(context.application)


async def refresh_calendar(application: BotApp) -> None:
    """Fetch the season calendar, upsert it, and rebuild the reminder schedule."""
    provider: CalendarProvider = application.bot_data["provider"]
    repository: Repository = application.bot_data["repository"]

    try:
        matchdays = await provider.fetch_matchdays()
    except Exception:
        # Keep whatever is already in the DB; reminders reschedule from it below.
        logger.exception("Calendar fetch failed, keeping existing matchdays")
        record_process_event(repository, "calendar_refresh", "failed")
    else:
        repository.upsert_matchdays(matchdays)
        logger.info("Calendar refreshed: %d matchdays", len(matchdays))
        record_process_event(repository, "calendar_refresh", "ok", matchdays=len(matchdays))

    await _alert_if_stale(application, repository.get_matchdays())
    reschedule_reminders(application)


async def _alert_if_stale(application: BotApp, matchdays: Sequence[Matchday]) -> None:
    """Warn the debug chat if the next matchday's kickoff still looks like a placeholder.

    See ADR 0014. No dedup: re-runs on every refresh and re-alerts while the
    condition holds, since this only reaches a private debug chat once a day.
    """
    settings: Settings = application.bot_data["settings"]
    repository: Repository = application.bot_data["repository"]
    stale = planner.stale_matchday(
        matchdays, settings.deadline_margin, datetime.now(UTC), STALE_KICKOFF_THRESHOLD
    )
    if stale is None:
        return

    logger.warning("Matchday %d still has a placeholder kickoff close to its deadline", stale.round)
    record_process_event(repository, "calendar_stale", "detected", round=stale.round)
    try:
        await application.bot.send_message(
            chat_id=settings.debug_chat_id,
            text=(
                f"⚠️ Matchday {stale.round} still has a placeholder kickoff (00:00 UTC) "
                f"with its deadline less than {STALE_KICKOFF_THRESHOLD.days} days away. "
                "fixturedownload may not have updated yet; consider switching CALENDAR_PROVIDER."
            ),
        )
    except Exception:
        logger.exception("Failed to send staleness alert to the debug chat")


def reschedule_reminders(application: BotApp) -> None:
    """Drop every scheduled reminder job and rebuild the plan from the DB."""
    job_queue = application.job_queue
    assert job_queue is not None

    for job in job_queue.jobs():
        if job.name and job.name.startswith(REMINDER_JOB_PREFIX):
            job.schedule_removal()

    settings: Settings = application.bot_data["settings"]
    repository: Repository = application.bot_data["repository"]

    plan = planner.plan_reminders(
        repository.get_matchdays(),
        repository.get_subscriptions(),
        settings.deadline_margin,
        datetime.now(UTC),
    )

    scheduled = 0
    for reminder in plan:
        if repository.was_reminder_sent(reminder.chat_id, reminder.round, reminder.offset_seconds):
            continue
        if repository.is_lineup_confirmed(reminder.chat_id, reminder.round):
            continue
        job_queue.run_once(
            send_reminder_job,
            when=reminder.when,
            name=f"{REMINDER_JOB_PREFIX}{reminder.chat_id}:{reminder.round}:{reminder.offset_seconds}",
            data=reminder,
            job_kwargs={"misfire_grace_time": int(REMINDER_MISFIRE_GRACE.total_seconds())},
        )
        scheduled += 1

    logger.info("Scheduled %d reminders", scheduled)


def _lineup_keyboard(
    subscription: Subscription | None, round_: int, repository: Repository
) -> InlineKeyboardMarkup | None:
    """The "Ho schierato" control for a reminder, per chat type.

    Groups get the per-manager variant with the roster counter (ADR 0027); the channel
    gets none, as decided in ADR 0021 — it has many subscribers and no meaningful roster.
    """
    if subscription is None:
        return None
    if subscription.chat_type == ChatType.PRIVATE:
        return keyboards.build_lineup_confirm_keyboard(round_)
    if subscription.chat_type in (ChatType.GROUP, ChatType.SUPERGROUP):
        return keyboards.build_group_lineup_keyboard(
            round_,
            repository.count_group_lineup_confirmations(subscription.chat_id, round_),
            repository.count_group_participants(subscription.chat_id),
        )
    return None


async def send_reminder_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    job = context.job
    assert job is not None
    reminder = job.data
    assert isinstance(reminder, PlannedReminder)

    settings: Settings = context.bot_data["settings"]
    repository: Repository = context.bot_data["repository"]

    if repository.was_reminder_sent(reminder.chat_id, reminder.round, reminder.offset_seconds):
        return
    if repository.is_lineup_confirmed(reminder.chat_id, reminder.round):
        return

    matchday = repository.get_matchday(reminder.round)
    if matchday is None:
        logger.warning("Matchday %d no longer in DB, skipping reminder", reminder.round)
        return

    now = datetime.now(UTC)
    deadline = planner.deadline_for(matchday, settings.deadline_margin)
    scheduled_for = deadline - timedelta(seconds=reminder.offset_seconds)
    # The job fires a few milliseconds after the instant it was planned for, and
    # format_remaining truncates: measuring the remaining time against the clock turns
    # "1 ora" into "59 minuti" on every single send. A job that ran on time therefore
    # states the nominal remaining time, which is exactly the subscription's offset. Past
    # the tolerance the lateness is real (or the deadline moved after the job was
    # scheduled) and the clock wins: an unpleasant "2 minuti" beats a false "5 minuti".
    on_time = timedelta(0) <= now - scheduled_for <= SCHEDULING_TOLERANCE
    reference = scheduled_for if on_time else now
    logger.info(
        "Reminder round=%d chat_id=%d offset=%ds drift=%.3fs",
        reminder.round,
        reminder.chat_id,
        reminder.offset_seconds,
        (now - scheduled_for).total_seconds(),
    )
    subscription = repository.get_subscription(reminder.chat_id)
    reply_markup = _lineup_keyboard(subscription, reminder.round, repository)
    try:
        await context.bot.send_message(
            chat_id=reminder.chat_id,
            text=messages.reminder(
                matchday.round,
                deadline,
                reference,
                reminder.offset_seconds,
                settings.urgent_reminder_threshold,
            ),
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
            message_thread_id=subscription.message_thread_id if subscription else None,
        )
    except Exception as exc:
        # Recorded before the raise: an unhandled error still leaves a trace of the
        # delivery that did not happen, which is what a delivery rate needs (ADR 0029).
        dead = is_dead_chat_error(exc)
        migrated = isinstance(exc, ChatMigrated)
        log_event(
            "reminder_send",
            reminder.chat_id,
            "failed",
            repository=repository,
            chat_type=subscription.chat_type if subscription else None,
            round=reminder.round,
            offset_seconds=reminder.offset_seconds,
            error_kind="dead_chat" if dead else "migrated" if migrated else "other",
        )
        if isinstance(exc, ChatMigrated):
            # Unlike a dead chat, a migrated one is still there under a new id.
            _redeliver_after_migration(context, reminder, exc.new_chat_id)
            return
        if not dead:
            raise
        await _prune_dead_chat(context, reminder.chat_id, subscription)
        return

    repository.mark_reminder_sent(reminder.chat_id, reminder.round, reminder.offset_seconds)
    log_event(
        "reminder_send",
        reminder.chat_id,
        "sent",
        repository=repository,
        chat_type=subscription.chat_type if subscription else None,
        round=reminder.round,
        offset_seconds=reminder.offset_seconds,
    )


def apply_chat_migration(
    application: BotApp, old_chat_id: int, new_chat_id: int
) -> MigrationOutcome:
    """Move a group's subscription and state to its supergroup id, then rebuild the
    schedule: pending jobs still carry the old id (ADR 0039)."""
    repository: Repository = application.bot_data["repository"]
    outcome = repository.migrate_chat(old_chat_id, new_chat_id)
    log_event("chat_migrated", old_chat_id, outcome, repository=repository, new_chat_id=new_chat_id)
    if outcome != "absent":
        reschedule_reminders(application)
    return outcome


def _redeliver_after_migration(
    context: ContextTypes.DEFAULT_TYPE, reminder: PlannedReminder, new_chat_id: int
) -> None:
    """Fallback for a migration the bot never saw announced: move the subscription
    now and send this reminder to the new id right away, since the rebuilt schedule
    only covers reminders still in the future.

    Only a moved subscription gets the resend: after a merge the supergroup has its
    own subscription and its own jobs, and a second send could race with them.
    """
    if apply_chat_migration(context.application, reminder.chat_id, new_chat_id) != "moved":
        return
    job_queue = context.job_queue
    assert job_queue is not None
    redelivery = replace(reminder, chat_id=new_chat_id)
    job_queue.run_once(
        send_reminder_job,
        when=0,
        name=f"{REMINDER_JOB_PREFIX}{new_chat_id}:{reminder.round}:{reminder.offset_seconds}",
        data=redelivery,
    )


async def _prune_dead_chat(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, subscription: Subscription | None
) -> None:
    """Stop reminding a chat that can no longer receive them (ADR 0023).

    A user-owned subscription is dropped, silently as far as the debug chat is
    concerned: being blocked is churn, and /promemoria_on brings the chat back.
    The env-owned channel row is kept — _post_init re-seeds it on every restart,
    so deleting it would only postpone the same failure — and reported instead,
    since losing access to the configured channel needs a human.
    """
    settings: Settings = context.bot_data["settings"]
    repository: Repository = context.bot_data["repository"]

    if subscription is not None and subscription.origin == "env":
        logger.error("Cannot deliver reminders to the configured channel %d", chat_id)
        try:
            await context.bot.send_message(
                chat_id=settings.debug_chat_id,
                text=(
                    f"⚠️ Telegram is refusing reminders to the configured channel {chat_id}: "
                    "the bot was likely removed or its rights revoked. The subscription is "
                    "kept — restore the bot's access to resume delivery."
                ),
            )
        except Exception:
            logger.exception("Failed to report the dead channel to the debug chat")
        return

    repository.prune_dead_subscription(chat_id)
    _cancel_reminders_for(context, chat_id)
    logger.warning("Subscription %d pruned: the chat no longer accepts our messages", chat_id)


def _cancel_reminders_for(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
    """Drop the still-pending reminder jobs of a chat, by the name prefix
    reschedule_reminders builds them with."""
    job_queue = context.job_queue
    if job_queue is None:
        return
    prefix = f"{REMINDER_JOB_PREFIX}{chat_id}:"
    for job in job_queue.jobs():
        if job.name and job.name.startswith(prefix):
            job.schedule_removal()
