"""Выборка старых пользователей на единый момент перехода, без изменения доступа."""

from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.repositories.course_loyalty import CourseLoyaltyRepository

ACTIVE_WINDOW = timedelta(days=14)


def _utc(now: datetime) -> datetime:
    if now.utcoffset() is None:
        raise ValueError("Момент перехода должен содержать часовой пояс")
    return now.astimezone(UTC)


async def active_legacy_user_ids(session: AsyncSession, *, now: datetime) -> list[int]:
    """Хотя бы одна тренировка за последние 14 суток, обе границы включены."""
    until = _utc(now)
    return await CourseLoyaltyRepository(session).trained_user_ids(
        since=until - ACTIVE_WINDOW, until=until
    )


async def ever_trained_legacy_user_ids(session: AsyncSession, *, now: datetime) -> list[int]:
    """Включая тех, кто тренировался только до начала льготного окна."""
    return await CourseLoyaltyRepository(session).trained_user_ids(since=None, until=_utc(now))
