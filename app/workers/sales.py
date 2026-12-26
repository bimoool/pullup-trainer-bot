import asyncio
import logging
from datetime import UTC, datetime

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.handlers.sales import keyboard
from app.config import settings
from app.db.base import async_session_factory
from app.db.repositories.events import EventRepository
from app.db.repositories.sales import SalesRepository
from app.db.repositories.users import UserRepository
from app.services.sales import Action, return_start, scheduled_notice
from app.services.stars import CHECKOUT_RESERVATION

logger = logging.getLogger(__name__)


async def _deliver(session: AsyncSession, bot: Bot, user_id: int, at: datetime | None) -> bool:
    """Return True to stop the batch when Telegram has imposed a pause."""
    now = at or datetime.now(UTC)
    users = UserRepository(session)
    sales = SalesRepository(session)
    user = await users.get_by_id_for_update(user_id)
    if not settings.course_sales_allowed(user.telegram_id):
        return False
    notice = scheduled_notice(user, now)
    stars_since = now - CHECKOUT_RESERVATION
    if not notice or await sales.blocked(user, now, stars_since=stars_since):
        return False
    if notice.action == Action.GRANT:
        # Manual grant applications remain independent of messaging consent.
        since = user.sales_consent_at
        keys = ("strength", "schedule")
        if user.return_offer_at is not None:
            since = max(since, return_start(user))
            keys = tuple(f"winback_{user.course_cohort}_{stage}" for stage in (1, 2))
        if not await sales.sent_offer(user_id, keys=keys, since=since, now=now):
            return False
    if not await sales.reserve(user, key=notice.key, stage=notice.stage, now=now):
        return False
    # Persist the claim before contacting Telegram. An interrupted or uncertain
    # delivery must not cause another send after restart.
    await session.commit()
    user = await users.get_by_id_for_update(user_id)
    events = EventRepository(session)
    now = at or datetime.now(UTC)
    paused = await sales.rate_limited(now)
    if (
        paused
        or scheduled_notice(user, now) != notice
        or await sales.blocked(user, now, stars_since=now - CHECKOUT_RESERVATION)
    ):
        await events.create(
            user_id=user_id, event_type="course_message_skipped", payload={"key": notice.key}
        )
        return paused
    retry_after = None
    try:
        # Keep the user lock through handoff, serializing with payment and opt-out.
        async with asyncio.timeout(8):
            await bot.send_message(
                user.telegram_id, notice.text, reply_markup=keyboard([notice.action], enabled=True)
            )
        outcome = "sent"
    except TelegramForbiddenError:
        await sales.set_consent(user, enable=False, now=now)
        outcome = "blocked"
    except TelegramRetryAfter as error:
        outcome = "rate_limited"
        retry_after = error.retry_after
    except (TimeoutError, TelegramAPIError) as error:
        outcome = "unconfirmed"
        logger.warning("Course message delivery unconfirmed (%s)", type(error).__name__)
    finished = at or datetime.now(UTC)
    payload = {"key": notice.key}
    if retry_after is not None:
        payload["retry_until"] = finished.timestamp() + retry_after
    event = await events.create(
        user_id=user_id, event_type=f"course_message_{outcome}", payload=payload
    )
    event.created_at = finished
    if retry_after is not None:
        logger.warning("Course messages paused by Telegram for %d s", retry_after)
    return retry_after is not None


async def _run(session: AsyncSession, bot: Bot, now: datetime | None) -> None:
    sales = SalesRepository(session)
    started = now or datetime.now(UTC)
    if await sales.rate_limited(started):
        return
    for user_id in await sales.candidates(started):
        paused = await _deliver(session, bot, user_id, now)
        await session.commit()
        if paused:
            break


async def send_sales_messages(
    bot: Bot, *, session: AsyncSession | None = None, now: datetime | None = None
) -> None:
    if not settings.paid_course_enabled:
        return
    if session is not None:
        await _run(session, bot, now)
    else:
        async with async_session_factory() as owned:
            await _run(owned, bot, now)


def register(scheduler: AsyncIOScheduler, bot: Bot) -> None:
    scheduler.add_job(
        send_sales_messages,
        IntervalTrigger(minutes=15),
        id="course_sales",
        kwargs={"bot": bot},
        max_instances=1,
        coalesce=True,
    )
