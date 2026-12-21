from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import SubscriptionSource, User
from app.db.models_grant import CourseGrant, GrantStatus
from app.db.repositories.events import EventRepository
from app.db.repositories.grants import GrantRepository
from app.db.repositories.pending_payments import PendingPaymentRepository
from app.db.repositories.users import UserRepository
from app.services.course_pass import CoursePassService
from app.services.sales import grant_available
from app.services.stars import CHECKOUT_RESERVATION


class CheckoutInProgress(Exception):
    """Keep the request pending while Telegram is processing a purchase."""


class GrantService:
    def __init__(self, session: AsyncSession) -> None:
        self.grants = GrantRepository(session)
        self._events = EventRepository(session)
        self._pending = PendingPaymentRepository(session)
        self._users = UserRepository(session)
        self._passes = CoursePassService(session)

    @staticmethod
    def eligible(user: User, *, now: datetime) -> bool:
        return settings.course_registration_enabled(user.telegram_id) and grant_available(user, now)

    async def submit(self, user_id: int, reason: str, *, now: datetime) -> CourseGrant | None:
        user = await self._users.get_by_id_for_update(user_id)
        if not self.eligible(user, now=now) or await self.grants.for_user(user_id):
            return None
        return await self.grants.submit(user_id, reason)

    async def decide(
        self, grant_id: int, *, admin_id: int, approve: bool, now: datetime
    ) -> tuple[User, CourseGrant] | None:
        if not settings.paid_course_enabled or not settings.is_admin(admin_id):
            return None
        user_id = await self.grants.applicant_id(grant_id)
        if user_id is None:
            return None
        # Lock in the same order as a payment, then re-read the decision and access.
        user = await self._users.get_by_id_for_update(user_id)
        grant = await self.grants.for_user(user_id)
        if (
            grant is None
            or grant.id != grant_id
            or grant.status != GrantStatus.PENDING
            or user.telegram_id == admin_id
            or not settings.course_registration_enabled(user.telegram_id)
        ):
            return None

        if not grant_available(user, now):
            status = GrantStatus.PAID
        elif approve:
            if await self._pending.open_robokassa_order(user_id):
                raise CheckoutInProgress
            if await self._events.course_checkout_in_progress(
                user_id, since=now - CHECKOUT_RESERVATION
            ):
                raise CheckoutInProgress
            await self._passes.grant(user_id, now=now, source=SubscriptionSource.ADMIN_GRANT)
            status = GrantStatus.APPROVED
        else:
            status = GrantStatus.DECLINED
        await self.grants.close(grant, status, now=now)
        return user, grant
