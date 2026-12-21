from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models_grant import CourseGrant, GrantStatus


class GrantRepository:
    """Write operations run under the applicant's user lock, shared with payments."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def for_user(self, user_id: int) -> CourseGrant | None:
        return await self._session.scalar(
            select(CourseGrant)
            .where(CourseGrant.user_id == user_id)
            .execution_options(populate_existing=True)
        )

    async def applicant_id(self, grant_id: int) -> int | None:
        return await self._session.scalar(
            select(CourseGrant.user_id).where(CourseGrant.id == grant_id)
        )

    async def next_pending(self, after_id: int) -> CourseGrant | None:
        return await self._session.scalar(
            select(CourseGrant)
            .where(CourseGrant.status == GrantStatus.PENDING, CourseGrant.id > after_id)
            .order_by(CourseGrant.id)
            .limit(1)
        )

    async def submit(self, user_id: int, reason: str) -> CourseGrant:
        grant = CourseGrant(user_id=user_id, reason=reason)
        self._session.add(grant)
        await self._session.flush()
        return grant

    async def close(self, grant: CourseGrant, status: GrantStatus, *, now: datetime) -> None:
        grant.status = status
        grant.decided_at = now
        grant.reason = None
        await self._session.flush()

    async def mark_paid(self, user_id: int, *, now: datetime) -> None:
        grant = await self.for_user(user_id)
        if grant is not None and grant.status == GrantStatus.PENDING:
            await self.close(grant, GrantStatus.PAID, now=now)
