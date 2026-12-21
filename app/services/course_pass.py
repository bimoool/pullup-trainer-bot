"""One-off course passes. The first baseline may move the reserved period earlier."""

from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import SubscriptionSource, User
from app.db.repositories.baselines import BaselineRepository
from app.db.repositories.subscriptions import SubscriptionRepository
from app.db.repositories.users import UserRepository
from app.domain.constants import SUBSCRIPTION_DAYS
from app.services.program_access import SubscriptionRequiredError
from app.services.subscription import SubscriptionService, entitled

ACTIVATION_WINDOW_DAYS = 14


class CoursePassService:
    def __init__(self, session: AsyncSession) -> None:
        self._users = UserRepository(session)
        self._baselines = BaselineRepository(session)
        self._history = SubscriptionRepository(session)
        self._subscriptions = SubscriptionService(session)

    @staticmethod
    def has_access_or_reserved(user: User, *, now: datetime) -> bool:
        """A reserved pass permits onboarding. Training still requires activation."""
        return user.course_cohort == "retained" or entitled(
            user.subscription_status, user.subscription_expires_at, now=now
        )

    async def _measurement_deadline(self, user: User, *, now: datetime) -> datetime | None:
        if user.onboarding_completed_at or await self._baselines.get_latest_for_user(user.id):
            return None
        # An expired, unmeasured pass still counts as a first pass. Require the
        # missing measurement, but start the new period at the time of payment.
        if user.subscription_expires_at is not None or await self._history.get_latest_for_user(user.id):
            return now
        return now + timedelta(days=ACTIVATION_WINDOW_DAYS)

    async def is_first_pass(self, user: User, *, now: datetime) -> bool:
        """Show the activation window only if the purchase will actually reserve it."""
        if self.has_access_or_reserved(user, now=now):
            return False
        deadline = await self._measurement_deadline(user, now=now)
        return deadline is not None and deadline > now

    async def grant(
        self,
        user_id: int,
        *,
        now: datetime,
        source: SubscriptionSource,
        payment_reference: str | None = None,
    ) -> User:
        """Reserve 30 days for a first purchase or grant. Renewals retain all remaining days."""
        if source == SubscriptionSource.STARS and not payment_reference:
            raise ValueError("Missing Stars payment reference")
        user = await self._users.get_by_id_for_update(user_id)
        if payment_reference is not None and await self._subscriptions.is_processed(
            user_id, payment_reference, source=source
        ):
            return user

        deadline = None
        pending_days = 0
        if self.has_access_or_reserved(user, now=now):
            deadline = user.activation_deadline_at
            pending_days = user.pending_days
        else:
            deadline = await self._measurement_deadline(user, now=now)

        user = await self._subscriptions.extend(
            user_id,
            now=now,
            days=SUBSCRIPTION_DAYS,
            source=source,
            payment_reference=payment_reference,
            not_before=deadline,
        )
        # Only a new course pass converts a returning member. An old recurring
        # payment must keep new offers blocked until that entitlement expires.
        user.return_offer_at = None
        if deadline is not None:
            await self._history.reserve(user, deadline=deadline, days=pending_days + SUBSCRIPTION_DAYS)
        return user

    async def activate(self, user_id: int, *, now: datetime) -> User:
        """Run in the transaction recording the baseline, before any onboarding writes."""
        user = await self._users.get_by_id_for_update(user_id)
        deadline = user.activation_deadline_at
        if not user.paid_course and deadline is None:
            return user
        if not self.has_access_or_reserved(user, now=now):
            raise SubscriptionRequiredError
        if deadline is not None:
            await self._history.activate_at_baseline(user, deadline=deadline, start=min(now, deadline))
        return user
