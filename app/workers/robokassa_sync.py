import logging
from datetime import UTC, datetime

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.bot import texts
from app.config import settings
from app.db.base import async_session_factory
from app.db.models import PendingPayment
from app.db.repositories.users import UserRepository
from app.diagnostics import safe_exception_trace
from app.services.robokassa import COURSE_ORDER_PREFIX, RobokassaClient, RobokassaService

logger = logging.getLogger(__name__)

SYNC_INTERVAL_MINUTES = 5
JOB_ID = "robokassa_sync"


async def sync_robokassa_payments(bot: Bot) -> None:
    """Каждый заказ сохраняется отдельной транзакцией до уведомления.

    Без merchant_login/password_1/password_2 в конфиге список pending-заказов
    для этого провайдера всегда пуст (кнопка оплаты Робокассой скрыта, пока
    их нет — см. paywall_keyboard), так что воркер безопасно бездействует
    до появления реальных ключей."""
    async with async_session_factory() as session:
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
    if confirmed:
        logger.info("robokassa_sync: confirmed %s payment(s)", confirmed)


def register(scheduler: AsyncIOScheduler, bot: Bot) -> None:
    scheduler.add_job(
        sync_robokassa_payments, "interval", minutes=SYNC_INTERVAL_MINUTES, id=JOB_ID, kwargs={"bot": bot},
    )
