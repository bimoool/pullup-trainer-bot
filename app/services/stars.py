"""Telegram Stars receipts for existing subscriptions and one-off course access."""

from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import Event, SubscriptionSource, User
from app.db.repositories.events import EventRepository
from app.db.repositories.grants import GrantRepository
from app.db.repositories.pending_payments import PendingPaymentRepository
from app.db.repositories.subscriptions import SubscriptionRepository
from app.db.repositories.users import UserRepository
from app.domain.constants import COURSE_PRICE_XTR, SUBSCRIPTION_DAYS
from app.services.course_pass import CoursePassService
from app.services.subscription import SubscriptionService

STARS_PRICE = 900
SUBSCRIPTION_PAYLOAD_PREFIX = "subscription:"
COURSE_PAYLOAD_PREFIX = "course:"
CHECKOUT_RESERVATION = timedelta(minutes=5)


class StarsService:
    def __init__(self, session: AsyncSession) -> None:
        self._events = EventRepository(session)
        self._users = UserRepository(session)
        self._subscriptions = SubscriptionService(session)
        self._history = SubscriptionRepository(session)
        self._pending = PendingPaymentRepository(session)
        self._courses = CoursePassService(session)
        self._grants = GrantRepository(session)

    @staticmethod
    def can_purchase(user: User, *, now: datetime) -> bool:
        if user.course_cohort == "retained":
            return False
        if not CoursePassService.has_access_or_reserved(user, now=now):
            return True
        return user.return_offer_at is None and user.subscription_expires_at is not None and not user.pending_days

    async def _current_period_id(self, user: User) -> int | None:
        period = await self._history.get_latest_for_user(user.id)
        return period.id if period is not None else None

    async def issue(self, user: User) -> str:
        invoice = await self._events.create(
            user_id=user.id,
            event_type="course_invoice_issued",
            payload={
                "currency": "XTR",
                "amount": COURSE_PRICE_XTR,
                "previous_period": await self._current_period_id(user),
            },
        )
        return f"{COURSE_PAYLOAD_PREFIX}{invoice.id}"

    @staticmethod
    def _legacy(user: User, payload: str, amount: int) -> bool:
        return (
            payload == f"{SUBSCRIPTION_PAYLOAD_PREFIX}{user.telegram_id}" and amount == STARS_PRICE
        )

    async def _course_invoice(self, user: User, payload: str, amount: int) -> Event | None:
        if not user.paid_course or not payload.startswith(COURSE_PAYLOAD_PREFIX):
            return None
        number = payload.removeprefix(COURSE_PAYLOAD_PREFIX)
        if (
            not number.isascii()
            or not number.isdigit()
            or len(number) > 19
            or number.startswith("0")
        ):
            return None
        if int(number) > 2**63 - 1:
            return None
        invoice = await self._events.course_invoice(user.id, int(number))
        if (
            invoice is None
            or invoice.payload.get("currency") != "XTR"
            or invoice.payload.get("amount") != amount
        ):
            return None
        return invoice

    async def approve(
        self,
        telegram_id: int,
        *,
        payload: str,
        currency: str,
        amount: int,
        course_enabled: bool,
        now: datetime,
    ) -> bool:
        user = await self._users.get_by_telegram_id(telegram_id)
        if user is None or currency != "XTR":
            return False
        user = await self._users.get_by_id_for_update(user.id)
        if not self.can_purchase(user, now=now):
            return False
        if self._legacy(user, payload, amount):
            return not settings.paid_course_enabled and not user.paid_course
        if not course_enabled or amount != COURSE_PRICE_XTR:
            return False
        invoice = await self._course_invoice(user, payload, amount)
        if invoice is None or invoice.payload.get(
            "previous_period"
        ) != await self._current_period_id(user):
            return False
        if await self._pending.open_robokassa_order(user.id):
            return False
        if await self._events.course_checkout_in_progress(
            user.id, since=now - CHECKOUT_RESERVATION
        ):
            return False
        await self._events.create(
            user_id=user.id,
            event_type="course_checkout_approved",
            payload={"invoice_id": invoice.id},
        )
        return True

    async def confirm(
        self,
        telegram_id: int,
        *,
        payload: str,
        currency: str,
        amount: int,
        charge_id: str,
        recurring: bool,
        now: datetime,
    ) -> User | None:
        """Credit an actual charge, even if sales stopped or the price changed after checkout."""
        user = await self._users.get_by_telegram_id(telegram_id)
        if user is None or currency != "XTR" or not charge_id.strip():
            raise InvalidStarsReceipt
        try:
            duplicate = await self._subscriptions.is_processed(user.id, charge_id)
        except ValueError as error:
            raise InvalidStarsReceipt from error
        if duplicate:
            return None
        # Existing recurring subscriptions can settle after the switch. New
        # checkouts still cannot open a legacy subscription for a converted account.
        if (not user.paid_course or user.course_cohort is not None) and self._legacy(user, payload, amount):
            await self._grants.mark_paid(user.id, now=now)
            return await self._subscriptions.activate_via_stars(
                user.id, now=now, days=SUBSCRIPTION_DAYS, payment_reference=charge_id
            )
        invoice = await self._course_invoice(user, payload, amount)
        if invoice is None or recurring:
            raise InvalidStarsReceipt
        user = await self._courses.grant(
            user.id, now=now, source=SubscriptionSource.STARS, payment_reference=charge_id
        )
        await self._grants.mark_paid(user.id, now=now)
        await self._events.create(
            user_id=user.id,
            event_type="course_invoice_paid",
            payload={"invoice_id": invoice.id},
        )
        return user


class InvalidStarsReceipt(ValueError):
    """The confirmed payment needs manual reconciliation."""
