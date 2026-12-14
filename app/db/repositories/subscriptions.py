from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Subscription, SubscriptionSource, SubscriptionStatus, User


class SubscriptionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def payment_owner_for_update(
        self, source: SubscriptionSource, payment_reference: str
    ) -> int | None:
        """Serialize charge delivery even when there is no subscription row yet."""
        key = f"subscription:{source.value}:{payment_reference}"
        await self._session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))
        # Older installations may already have duplicates. Counting the first
        # receipt prevents an additional grant and preserves the full history.
        return await self._session.scalar(
            select(Subscription.user_id)
            .where(Subscription.source == source, Subscription.payment_reference == payment_reference)
            .order_by(Subscription.id)
            .limit(1)
        )

    async def create(
        self,
        *,
        user_id: int,
        status: SubscriptionStatus,
        source: SubscriptionSource,
        started_at: datetime,
        ends_at: datetime,
        payment_reference: str | None = None,
    ) -> Subscription:
        subscription = Subscription(
            user_id=user_id,
            status=status,
            source=source,
            started_at=started_at,
            ends_at=ends_at,
            payment_reference=payment_reference,
        )
        self._session.add(subscription)
        await self._session.flush()
        return subscription

    async def get_latest_for_user(self, user_id: int) -> Subscription | None:
        # created_at (server_default now()) может совпасть у двух строк,
        # вставленных в одном тесте/транзакции — id как надёжный tie-break.
        result = await self._session.execute(
            select(Subscription)
            .where(Subscription.user_id == user_id)
            .order_by(Subscription.created_at.desc(), Subscription.id.desc())
            .limit(1),
        )
        return result.scalar_one_or_none()

    async def list_for_user(self, user_id: int) -> list[Subscription]:
        result = await self._session.execute(
            select(Subscription).where(Subscription.user_id == user_id).order_by(Subscription.started_at),
        )
        return list(result.scalars().all())

    async def list_since(self, after_id: int, *, limit: int) -> list[Subscription]:
        """Подписки ЛЮБОГО пользователя с id > after_id — вход для
        app.workers.sheets_sync.py (лист "subscriptions")."""
        result = await self._session.execute(
            select(Subscription).where(Subscription.id > after_id).order_by(Subscription.id).limit(limit),
        )
        return list(result.scalars().all())

    async def reserve(self, user: User, *, deadline: datetime, days: int) -> None:
        user.activation_deadline_at = deadline
        user.pending_days = days
        await self._session.flush()

    async def activate_at_baseline(self, user: User, *, deadline: datetime, start: datetime) -> None:
        """Move the entire reserved chain, including early renewals, under the user lock."""
        unused = deadline - start
        if unused:
            periods = await self._session.scalars(
                select(Subscription).where(Subscription.user_id == user.id, Subscription.started_at >= deadline)
            )
            for period in periods:
                period.started_at -= unused
                period.ends_at -= unused
            user.subscription_expires_at -= unused
        user.activation_deadline_at = None
        user.pending_days = 0
        await self._session.flush()
