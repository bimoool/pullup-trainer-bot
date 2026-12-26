from datetime import datetime, timedelta

from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.db.models import Event, PendingPayment, PendingPaymentStatus, User
from app.db.models_grant import CourseGrant, GrantStatus
from app.db.repositories.events import EventRepository


class SalesRepository:
    def __init__(self, session: AsyncSession):
        self._session = session

    async def rate_limited(self, now: datetime) -> bool:
        # RetryAfter applies across recipients, scheduler ticks and restarts.
        paused = exists().where(
            Event.event_type == "course_message_rate_limited",
            Event.payload["retry_until"].as_float() > now.timestamp(),
        )
        return bool(await self._session.scalar(select(paused)))

    async def sent_offer(
        self, user_id: int, *, keys: tuple[str, ...], since: datetime, now: datetime
    ) -> bool:
        sent = exists().where(
            Event.user_id == user_id,
            Event.event_type == "course_message_sent",
            Event.payload["key"].astext.in_(keys),
            Event.created_at.between(since, now),
        )
        return bool(await self._session.scalar(select(sent)))

    async def candidates(self, now: datetime) -> list[int]:
        ids = await self._session.scalars(
            select(User.id)
            .where(
                User.paid_course,
                User.course_cohort.is_distinct_from("retained"),
                User.sales_consent_at.is_not(None),
                or_(
                    User.sales_last_sent_at.is_(None),
                    User.sales_last_sent_at <= now - timedelta(days=1),
                ),
            )
            .order_by(User.id)
        )
        return list(ids)

    @staticmethod
    def _pending_order(user_id: int, *, stars_since: datetime):
        # A previously issued Stars invoice may be opened days later. A receipt
        # only resolves the matching approval, even with other orders under way.
        receipt = aliased(Event)
        settled = exists().where(
            receipt.user_id == user_id,
            receipt.event_type == "course_invoice_paid",
            receipt.payload["invoice_id"].astext == Event.payload["invoice_id"].astext,
        ).correlate(Event)
        stars = exists().where(
            Event.user_id == user_id,
            Event.event_type == "course_checkout_approved",
            Event.created_at >= stars_since,
            ~settled,
        )
        pending = exists().where(
            PendingPayment.user_id == user_id,
            PendingPayment.status == PendingPaymentStatus.PENDING,
        )
        return or_(pending, stars)

    async def payment_pending(self, user_id: int, *, stars_since: datetime) -> bool:
        return bool(await self._session.scalar(select(self._pending_order(user_id, stars_since=stars_since))))

    async def blocked(self, user: User, now: datetime, *, stars_since: datetime) -> bool:
        user_id = user.id
        recent_invoice = exists().where(
            Event.user_id == user_id,
            Event.event_type.in_(("course_invoice_issued", "course_rub_invoice_issued")),
            Event.created_at > now - timedelta(days=1),
        )
        pending = self._pending_order(user_id, stars_since=stars_since)
        blocked_statuses = [GrantStatus.PENDING]
        if user.return_offer_at is not None:
            # A win-back offer, including its grant, is a single sequence.
            blocked_statuses = list(GrantStatus)
        elif user.subscription_expires_at is None:
            blocked_statuses.append(GrantStatus.DECLINED)
        grant = exists().where(
            CourseGrant.user_id == user_id,
            CourseGrant.status.in_(blocked_statuses),
        )
        return bool(await self._session.scalar(select(or_(recent_invoice, pending, grant))))

    async def reserve(self, user: User, *, key: str, stage: int, now: datetime) -> bool:
        """Caller holds the user lock. Count uncertain deliveries against the limit too."""
        if key == user.sales_last_key or (stage and stage <= user.sales_stage):
            return False
        if user.sales_last_sent_at and now - user.sales_last_sent_at < timedelta(days=1):
            return False
        count = await self._session.scalar(
            select(func.count(Event.id)).where(
                Event.user_id == user.id,
                Event.event_type == "course_message_reserved",
                Event.created_at > now - timedelta(days=7),
            )
        )
        if count >= 3:
            return False
        user.sales_last_sent_at = now
        user.sales_last_key = key
        user.sales_stage = max(user.sales_stage, stage)
        self._session.add(
            Event(
                user_id=user.id,
                event_type="course_message_reserved",
                payload={"key": key},
                created_at=now,
            )
        )
        await self._session.flush()
        return True

    async def set_consent(self, user: User, *, enable: bool, now: datetime) -> None:
        if enable == (user.sales_consent_at is not None):
            return
        user.sales_consent_at = now if enable else None
        await EventRepository(self._session).create(
            user_id=user.id, event_type="course_messages_on" if enable else "course_messages_off"
        )
