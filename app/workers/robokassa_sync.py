import logging
from datetime import UTC, datetime, timedelta

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.bot import texts
from app.config import settings
from app.db.base import async_session_factory
from app.db.models import PendingPayment
from app.db.repositories.pending_payments import PendingPaymentRepository
from app.db.repositories.users import UserRepository
from app.diagnostics import safe_exception_trace
from app.services.robokassa import COURSE_ORDER_PREFIX, RobokassaClient, RobokassaService

logger = logging.getLogger(__name__)

SYNC_INTERVAL_MINUTES = 5
RECONCILE_AFTER_MINUTES = 2 * SYNC_INTERVAL_MINUTES
JOB_ID = "robokassa_sync"


async def sync_robokassa_payments(bot: Bot) -> None:
    """Каждый заказ сохраняется отдельной транзакцией до уведомления.

    Ранее выставленные счета нужно проверять и после остановки продаж.
    Для проверки нужны логин и пароль №2. Возраст счёта не меняет его статус."""
    async with async_session_factory() as session:
        payments = PendingPaymentRepository(session)
        if not settings.robokassa_merchant_login or not settings.robokassa_password_2:
            pending = await payments.count_pending_robokassa()
            if pending:
                logger.error("robokassa_sync: polling unavailable pending=%d", pending)
            return
        client = RobokassaClient(
            merchant_login=settings.robokassa_merchant_login,
            password_1=settings.robokassa_password_1,
            password_2=settings.robokassa_password_2,
        )
        service = RobokassaService(session, client)
        users = UserRepository(session)

        async def _notify(payment: PendingPayment) -> None:
            user = await users.get_by_id(payment.user_id)
            if user is None:
                return
            try:
                message = texts.CARD_PAYMENT_CONFIRMED
                if payment.external_order_id.startswith(COURSE_ORDER_PREFIX):
                    message = (
                        "Оплата подтверждена. На первый замер есть 14 дней. Срок в 30 дней начнётся "
                        "с замера или автоматически через 14 дней после оплаты. Открыть курс — /start."
                        if user.activation_deadline_at and user.activation_deadline_at > datetime.now(UTC)
                        else "Оплата подтверждена. Добавили 30 дней тренировок. Открыть курс — /start."
                    )
                await bot.send_message(user.telegram_id, message)
            except (TelegramAPIError, TimeoutError) as exception:
                logger.warning("robokassa_sync: notification failed; %s", safe_exception_trace(exception))
            else:
                logger.info("robokassa_sync: confirmation delivered")

        confirmed = await service.sync_pending_payments(now=datetime.now(UTC), on_confirmed=_notify)
        overdue = await payments.count_pending_robokassa(
            created_through=datetime.now(UTC) - timedelta(minutes=RECONCILE_AFTER_MINUTES)
        )
        if overdue:
            logger.warning(
                "robokassa_sync: overdue_pending=%d threshold_minutes=%d",
                overdue, RECONCILE_AFTER_MINUTES,
            )
    if confirmed:
        logger.info("robokassa_sync: confirmed %s payment(s)", confirmed)


def register(scheduler: AsyncIOScheduler, bot: Bot) -> None:
    scheduler.add_job(
        sync_robokassa_payments, "interval", minutes=SYNC_INTERVAL_MINUTES, id=JOB_ID, kwargs={"bot": bot},
    )
