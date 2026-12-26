"""One-off RUB orders on the independent website. No Mini App routes or redirects."""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.repositories.events import EventRepository
from app.db.repositories.pending_payments import PendingPaymentRepository
from app.db.repositories.subscriptions import SubscriptionRepository
from app.db.repositories.users import UserRepository
from app.domain.constants import SUBSCRIPTION_DAYS, SUBSCRIPTION_PRICE_RUB
from app.services.course_pass import CoursePassService
from app.services.robokassa import COURSE_ORDER_PREFIX, RobokassaClientProtocol, RobokassaService
from app.services.stars import CHECKOUT_RESERVATION, StarsService


@dataclass(frozen=True)
class Quote:
    terms: str
    action: str | None = None
    url: str | None = None


async def checkout(
    session: AsyncSession,
    client: RobokassaClientProtocol,
    *,
    telegram_id: int,
    authenticated_at: datetime,
    now: datetime,
    action: str | None = None,
    source: str | None = None,
) -> Quote:
    """Quote first. Under the same account lock, recheck terms before opening an order."""
    users = UserRepository(session)
    account = await users.get_or_register(telegram_id)
    user = await users.get_by_id_for_update(account.id)
    if user.course_cohort == "retained":
        return Quote("У тебя бессрочный бесплатный доступ. Оплата не нужна.")
    if not user.paid_course or not StarsService.can_purchase(user, now=now):
        return Quote("Проверь свой действующий доступ в профиле. Повторно платить не нужно.")
    latest = await SubscriptionRepository(session).get_latest_for_user(user.id)
    if latest and latest.created_at >= authenticated_at:
        return Quote("Доступ изменился. Проверь подписку перед новой покупкой.")
    if await EventRepository(session).course_checkout_in_progress(
        user.id, since=now - CHECKOUT_RESERVATION,
    ):
        return Quote("Платёж уже проверяется. Повторно платить не нужно.")
    pending = await PendingPaymentRepository(session).open_robokassa_order(user.id)
    if pending and (
        pending.external_order_id != f"{COURSE_ORDER_PREFIX}{pending.id}"
        or pending.amount_rub != SUBSCRIPTION_PRICE_RUB
        or pending.days != SUBSCRIPTION_DAYS
    ):
        return Quote("У тебя уже есть другой заказ. Проверь его статус перед оплатой.")

    if await CoursePassService(session).is_first_pass(user, now=now):
        kind = "first"
        terms = "30 дней начнутся с первого замера или через 14 суток после оплаты, что наступит раньше."
    elif CoursePassService.has_access_or_reserved(user, now=now):
        kind = "renew"
        terms = "Добавим 30 дней к действующему сроку. Оставшиеся дни сохранятся."
    else:
        kind = "start"
        terms = "30 дней начнутся сразу после оплаты. Твоя история сохранится."
    if pending:
        kind = "resume-" + kind
        terms = "Есть открытый счёт. Если уже оплатил, повторно платить не нужно. " + terms
    if action is None:
        await EventRepository(session).create(
            user_id=user.id,
            event_type="course_shop_quote",
            payload={"kind": kind, "source": source if source in ("video", "profile") else "direct"},
        )
    if action != kind:
        return Quote(terms, kind)
    url = await RobokassaService(session, client).course_link(user.id, pending)
    return Quote(terms, kind, url)
