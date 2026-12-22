import asyncio
import logging
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import texts
from app.db.base import async_session_factory
from app.db.models import User
from app.db.repositories.users import UserRepository
from app.diagnostics import safe_exception_trace
from app.domain.constants import DEFAULT_TRAINING_REMINDER_HOUR
from app.services.plan_spacing import MainSpacingService
from app.services.program_access import ProgramAccessService

logger = logging.getLogger(__name__)

JOB_ID = "training_reminder"
# Не CronTrigger на фиксированный UTC-час (как send_weekly_reports/
# send_weekly_digest_reminder) — у каждого пользователя свой часовой пояс и
# свой выбранный час (training_reminder_hour), поэтому единственного момента
# "все сразу" не существует. Вместо этого — периодический опрос всех
# включивших уведомление: интервал короче часа, чтобы не пропустить нужный
# локальный час ни у одного часового пояса.
POLL_INTERVAL_MINUTES = 15


def _scheduled_time(user: User) -> datetime | None:
    if not user.training_reminder_enabled or not user.timezone:
        return None
    try:
        local_now = datetime.now(ZoneInfo(user.timezone))
    except ZoneInfoNotFoundError:
        logger.warning("training_reminder: invalid timezone")
        return None

    hour = user.training_reminder_hour
    if local_now.hour != (hour if hour is not None else DEFAULT_TRAINING_REMINDER_HOUR):
        return None
    return local_now


def _due_local_time(user: User) -> datetime | None:
    local_now = _scheduled_time(user)
    last = user.training_reminder_last_sent_date
    if local_now is None or (last is not None and last >= local_now.date()):
        return None
    return local_now


async def _deliver(session: AsyncSession, bot: Bot, user_id: int, *, owned: bool) -> bool:
    users = UserRepository(session)
    user = await users.lock_training_reminder_recipient(user_id)
    if user is None:
        return False
    local_now = _due_local_time(user)
    if local_now is None:
        return False

    now = local_now.astimezone(UTC)
    if not ProgramAccessService.legacy_pullup_cascade_allowed(user, now=now):
        return False
    # Use the same rest-day rule as the training start gate (#304).
    spacing = await MainSpacingService(session).status(user, now=now)
    if spacing.last_start_at is None or spacing.too_early:
        return False

    # Reserve the user's local date before handing off to Telegram. If the
    # process stops or a reply is lost, the next poll must not send a duplicate.
    previous = user.training_reminder_last_sent_date
    day = local_now.date()
    await users.mark_training_reminder_sent(user_id, day)
    if owned:
        await session.commit()
        user = await users.lock_training_reminder_recipient(user_id)
        if user is None or user.training_reminder_last_sent_date != day:
            return False
        current = _scheduled_time(user)
        if current is None or current.date() != day:
            return False
        if not ProgramAccessService.legacy_pullup_cascade_allowed(user, now=current.astimezone(UTC)):
            return False

    try:
        async with asyncio.timeout(8):
            await bot.send_message(user.telegram_id, texts.TRAINING_REMINDER_TODAY)
    except TelegramBadRequest as exception:
        # A definite rejection can be retried on the next scheduled poll.
        await users.mark_training_reminder_sent(user_id, previous)
        logger.warning("training_reminder: rejected, %s", safe_exception_trace(exception))
        return False
    except (TelegramAPIError, TimeoutError) as exception:
        logger.warning("training_reminder: delivery unconfirmed, %s", safe_exception_trace(exception))
        return False
    return True


async def _send_training_reminders(session: AsyncSession, bot: Bot, *, owned: bool) -> int:
    users = await UserRepository(session).list_onboarded()
    candidates = [user.id for user in users if _due_local_time(user) is not None]
    sent = 0
    for user_id in candidates:
        if await _deliver(session, bot, user_id, owned=owned):
            sent += 1
        if owned:
            # Release the lock for this recipient, including on an early return.
            await session.commit()
    return sent


async def send_training_reminders(bot: Bot, *, session: AsyncSession | None = None) -> None:
    """Проактивное push-уведомление "сегодня по плану тренировка" (issue
    #100) — зеркало resolve_rest_day_notice (app/bot/handlers/workout.py,
    issue #94) для противоположного случая: там статус показывается только
    при открытии бота (TOO_EARLY), здесь — push именно потому, что
    сформулировано в issue как "уведомление", не просто более заметный
    статус при следующем открытии.

    training_reminder_last_sent_date — локальная дата попытки передачи в Telegram.
    При неопределённом исходе повтор в тот же день исключён. Без этой отметки
    опрос каждые POLL_INTERVAL_MINUTES отправил бы одно и то же уведомление
    несколько раз подряд, пока текущий локальный час совпадает с
    training_reminder_hour.

    session — тем же принципом, что send_weekly_digest_reminder
    (app/workers/weekly_digest.py): тесты передают свою сессию (тестовую
    БД), в бою здесь же открывается своя через async_session_factory —
    без инъекции воркер соединялся бы напрямую с DATABASE_URL из .env в
    обход тестовой БД."""
    if session is not None:
        sent = await _send_training_reminders(session, bot, owned=False)
    else:
        async with async_session_factory() as db_session:
            sent = await _send_training_reminders(db_session, bot, owned=True)

    if sent:
        logger.info("training_reminder: sent %s reminder(s)", sent)


def register(scheduler: AsyncIOScheduler, bot: Bot) -> None:
    scheduler.add_job(
        send_training_reminders,
        IntervalTrigger(minutes=POLL_INTERVAL_MINUTES),
        id=JOB_ID,
        kwargs={"bot": bot},
    )
