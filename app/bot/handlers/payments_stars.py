import logging
from datetime import UTC, datetime
from html import escape

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import texts
from app.bot.keyboards import cancel_keyboard, payment_link_keyboard
from app.bot.states import FeedbackStates
from app.config import settings
from app.db.models import User
from app.db.repositories.events import EventRepository
from app.db.repositories.users import UserRepository
from app.domain.constants import COURSE_PRICE_XTR, SUBSCRIPTION_DAYS
from app.services.course_pass import CoursePassService
from app.services.sales import access_details, payment_pending, purchase_start
from app.services.stars import (
    COURSE_PAYLOAD_PREFIX,
    STARS_PRICE,
    SUBSCRIPTION_PAYLOAD_PREFIX,
    InvalidStarsReceipt,
    StarsService,
)

router = Router()
logger = logging.getLogger(__name__)
STARS_SUBSCRIPTION_PERIOD_SECONDS = 30 * 24 * 60 * 60


async def create_course_invoice(bot: Bot, user: User, session: AsyncSession) -> str:
    """One-off Stars invoice. Persist its owner and price before sharing the link."""
    now = datetime.now(UTC)
    if (
        not settings.course_sales_allowed(user.telegram_id)
        or not user.paid_course
        or not StarsService.can_purchase(user, now=now)
    ):
        raise ValueError("Course sales unavailable")
    payload = await StarsService(session).issue(user)
    if await CoursePassService(session).is_first_pass(user, now=now):
        description = (
            "Разовая оплата. На первый замер даётся 14 дней. Доступ на 30 дней "
            "начнётся с замера или автоматически через 14 дней."
        )
    else:
        description = (
            "Разовое продление на 30 дней. Если доступ ещё действует, добавим дни к остатку. "
            "Если срок истёк, доступ начнётся сразу после оплаты."
        )
    return await bot.create_invoice_link(
        title="Турникмэн · 30 дней",
        description=description,
        payload=payload,
        currency="XTR",
        prices=[LabeledPrice(label="Подтягивания · 30 дней", amount=COURSE_PRICE_XTR)],
    )


@router.callback_query(F.data == "course_methods", F.message.chat.type == "private")
async def course_methods(callback: CallbackQuery, session: AsyncSession) -> None:
    now = datetime.now(UTC)
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if (
        user is None or callback.message.chat.id != user.telegram_id
        or not settings.course_sales_allowed(user.telegram_id) or not user.paid_course
        or not StarsService.can_purchase(user, now=now)
    ):
        await callback.answer("Проверь свой доступ через /start.", show_alert=True)
        return
    if await payment_pending(session, user.id, now=now):
        await callback.answer("Платёж ещё проверяется. Повторно платить не нужно.", show_alert=True)
        return
    timing = (
        "Новые дни добавятся к текущему сроку доступа."
        if CoursePassService.has_access_or_reserved(user, now=now)
        else purchase_start(await CoursePassService(session).is_first_pass(user, now=now))
    )
    button = InlineKeyboardButton(text=f"Оплатить {COURSE_PRICE_XTR} ⭐", callback_data="pay_course")
    await callback.message.answer(
        f"В Telegram можно оплатить 30 дней за {COURSE_PRICE_XTR} Stars. Без автопродления. {timing}\n"
        f"Продавец — {escape(settings.course_seller)}.\n"
        f'<a href="{settings.course_offer_url}">Оферта и возврат</a> · '
        f'<a href="{settings.course_privacy_url}">Обработка данных</a>',
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button]]),
    )
    await EventRepository(session).create(
        user_id=user.id, event_type="course_payment_terms_sent", payload={"channel": "bot"}
    )
    await callback.answer()


@router.callback_query(F.data.in_({"pay_stars", "pay_course"}), F.message.chat.type == "private")
async def handle_pay_stars(callback: CallbackQuery, session: AsyncSession) -> None:
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None or (callback.data == "pay_course" and not user.paid_course):
        await callback.answer("Открой свой тариф через /start.", show_alert=True)
        return
    if not StarsService.can_purchase(user, now=datetime.now(UTC)):
        await callback.answer("Доступ уже есть. Проверь его через /start.", show_alert=True)
        return
    if user.paid_course:
        if not settings.course_sales_allowed(user.telegram_id):
            await callback.answer("Оплата курса временно недоступна.", show_alert=True)
            return
        if await payment_pending(session, user.id, now=datetime.now(UTC)):
            await callback.answer("Платёж ещё проверяется. Повторно платить не нужно.", show_alert=True)
            return
        try:
            link = await create_course_invoice(callback.bot, user, session)
        except (TelegramAPIError, TimeoutError) as error:
            # Do not let a failed invoice suppress reminders or appear as an open checkout.
            await session.rollback()
            logger.warning("Course invoice creation failed: %s", type(error).__name__)
            await callback.answer("Не удалось создать счёт. Попробуй позже.", show_alert=True)
            return
        await session.commit()
    else:
        if settings.paid_course_enabled:
            await callback.answer("Прежний тариф закрыт. Помощь с оплатой — /paysupport.", show_alert=True)
            return
        link = await callback.bot.create_invoice_link(
            title=texts.STARS_INVOICE_TITLE,
            description=texts.STARS_INVOICE_DESCRIPTION.format(days=SUBSCRIPTION_DAYS),
            payload=f"{SUBSCRIPTION_PAYLOAD_PREFIX}{callback.from_user.id}",
            currency="XTR",
            prices=[LabeledPrice(label=texts.STARS_INVOICE_LABEL, amount=STARS_PRICE)],
            subscription_period=STARS_SUBSCRIPTION_PERIOD_SECONDS,
        )
    await callback.message.answer(
        texts.STARS_PAYMENT_LINK_SENT, reply_markup=payment_link_keyboard(link)
    )
    await callback.answer()


@router.pre_checkout_query()
async def handle_pre_checkout(pre_checkout_query: PreCheckoutQuery, session: AsyncSession) -> None:
    approved = await StarsService(session).approve(
        pre_checkout_query.from_user.id,
        payload=pre_checkout_query.invoice_payload,
        currency=pre_checkout_query.currency,
        amount=pre_checkout_query.total_amount,
        course_enabled=settings.course_sales_allowed(pre_checkout_query.from_user.id),
        now=datetime.now(UTC),
    )
    if approved:
        await session.commit()
        await pre_checkout_query.answer(ok=True)
    else:
        await pre_checkout_query.answer(
            ok=False,
            error_message="Счёт недоступен. Проверь подписку через /start. Если звёзды списаны, напиши /paysupport.",
        )


@router.message(F.successful_payment)
async def handle_successful_payment(message: Message, session: AsyncSession) -> None:
    payment = message.successful_payment
    try:
        user = await StarsService(session).confirm(
            message.from_user.id,
            payload=payment.invoice_payload,
            currency=payment.currency,
            amount=payment.total_amount,
            charge_id=payment.telegram_payment_charge_id,
            recurring=bool(
                payment.is_recurring
                or payment.is_first_recurring
                or payment.subscription_expiration_date is not None
            ),
            now=datetime.now(UTC),
        )
    except InvalidStarsReceipt:
        logger.error("Stars receipt requires reconciliation")
        if message.chat.type != "private":
            return
        await message.answer("Нужно проверить платёж. Не оплачивай повторно, напиши /paysupport.")
        return
    if user is None:
        return

    # Telegram may not let us deliver a message to this account. Its access
    # must already be durable before the first outgoing request.
    await session.commit()
    if message.chat.type != "private":
        return
    confirmation = texts.STARS_PAYMENT_CONFIRMED
    markup = None
    if payment.invoice_payload.startswith(COURSE_PAYLOAD_PREFIX):
        confirmation = f"Оплата прошла. {access_details(user, now=datetime.now(UTC))}"
        if user.pending_days:
            markup = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="Начать замер", callback_data="course_measure")]
                ]
            )
        else:
            confirmation += " Открыть курс — /start."
    try:
        await message.answer(confirmation, reply_markup=markup)
    except (TelegramAPIError, TimeoutError) as error:
        logger.warning("Stars confirmation delivery failed: %s", type(error).__name__)


@router.message(Command("paysupport"), F.chat.type == "private")
async def handle_pay_support(message: Message, state: FSMContext, session: AsyncSession) -> None:
    user = await UserRepository(session).get_by_telegram_id(message.from_user.id)
    if user is None:
        await message.answer("Сначала открой бота через /start, затем отправь /paysupport.")
        return
    await state.set_state(FeedbackStates.waiting_for_text)
    await message.answer(
        "Опиши проблему с оплатой одним сообщением. Укажи дату, сумму и способ оплаты. "
        "Не отправляй данные карты, пароли и коды подтверждения. Поддержка ответит здесь.",
        reply_markup=cancel_keyboard(),
    )
