from datetime import UTC, datetime

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import SubscriptionStatus, User
from app.db.models_grant import GrantStatus
from app.db.repositories.baselines import BaselineRepository
from app.db.repositories.events import EventRepository
from app.db.repositories.grants import GrantRepository
from app.db.repositories.sales import SalesRepository
from app.db.repositories.users import UserRepository
from app.services.sales import (
    Action,
    grant_available,
    local_date,
    payment_pending,
    return_offer,
    return_start,
)
from app.services.subscription import entitled

router = Router()

OFFER = (
    "💪 <b>Месяц подтягиваний с Турникмэном</b>\n\n"
    "30 дней тренировок. Один платёж без автопродления.\n\n"
    "Две основные тренировки в неделю. Турникмэн подберёт подходы под твой уровень, "
    "отмерит отдых и пересчитает нагрузку по результатам. "
    "В зависимости от уровня понадобится резина или дополнительный вес.\n\n"
    "Купи сейчас, а первый замер сделай в удобный день. "
    "30 дней начнутся с замера или через 14 дней после покупки, что наступит раньше."
)


def keyboard(actions: list[Action], *, enabled: bool) -> InlineKeyboardMarkup:
    labels = {
        Action.BUY: "Условия оплаты",
        Action.MEASURE: "Сделать замер",
        Action.GRANT: "Подать заявку на грант",
    }
    rows = [
        [InlineKeyboardButton(text=labels[action], callback_data=action.value)]
        for action in actions
    ]
    if enabled:
        rows.append(
            [InlineKeyboardButton(text="Не присылать предложения", callback_data="sales_off")]
        )
    else:
        rows.append(
            [InlineKeyboardButton(text="Хочу предложения и напоминания", callback_data="sales_on")]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _show(
    message: Message, user: User, session: AsyncSession, text: str, actions: list[Action]
) -> None:
    enabled = user.sales_consent_at is not None
    if not enabled:
        text += (
            "\n\nПо желанию могу присылать предложения, напоминания о замере и продлении. "
            "До трёх сообщений в неделю. Отключить можно в /offers."
        )
    await message.answer(text, reply_markup=keyboard(actions, enabled=enabled))
    if Action.BUY in actions:
        # Telegram accepted the message. This does not prove that it was read.
        if user.return_offer_at is not None:
            segment = "unstarted" if user.course_cohort == "unstarted" else "returning"
        else:
            segment = "renewal" if user.subscription_expires_at is not None else "new"
        await EventRepository(session).create(
            user_id=user.id, event_type="course_bot_offer_sent", payload={"segment": segment}
        )


async def show_offers(message: Message, user: User, session: AsyncSession) -> None:
    if message.chat.type != "private" or message.chat.id != user.telegram_id:
        return
    if user.paid_course and user.course_cohort == "retained":
        await message.answer(
            "Спасибо, что тренируешься с Турникмэном! Для тебя доступ бесплатный навсегда."
        )
        return
    opt_out = keyboard([], enabled=True) if user.sales_consent_at else None
    if not settings.course_sales_allowed(user.telegram_id) or not user.paid_course:
        await message.answer("Текущие условия доступа можно посмотреть в профиле.", reply_markup=opt_out)
        return
    now = datetime.now(UTC)
    if await payment_pending(session, user.id, now=now):
        await message.answer(
            "Есть незавершённый заказ. Если деньги списаны, не плати повторно. "
            "Через 10 минут проверь доступ командой /start. Если доступ не появился, напиши /paysupport.",
            reply_markup=opt_out,
        )
        return
    expires = user.subscription_expires_at
    returning = user.return_offer_at is not None
    if entitled(user.subscription_status, expires, now=now):
        if expires is None:
            await message.answer("Доступ уже открыт бессрочно.", reply_markup=opt_out)
        elif user.pending_days and user.activation_deadline_at:
            deadline = user.activation_deadline_at
            if deadline > now:
                status = (
                    "Доступ открыт. 30 дней начнутся с замера или автоматически "
                    f"{local_date(user, deadline)}, что наступит раньше."
                )
            else:
                status = f"Срок уже идёт. Доступ до {local_date(user, expires)}."
            await _show(message, user, session, status, [Action.MEASURE])
        else:
            actions = (
                []
                if returning or user.subscription_status == SubscriptionStatus.TRIAL
                else [Action.BUY]
            )
            await _show(message, user, session, f"Доступ до {local_date(user, expires)}.", actions)
        return
    if returning and now < return_start(user):
        await message.answer("Текущие условия доступа можно посмотреть в профиле.", reply_markup=opt_out)
        return
    grant = await GrantRepository(session).for_user(user.id)
    if grant and grant.status == GrantStatus.PENDING:
        await _show(
            message,
            user,
            session,
            "Заявка на грант на рассмотрении. Мы сообщим о решении. "
            "Если решишь купить доступ самостоятельно, заявка закроется после оплаты.",
            [Action.BUY],
        )
    elif not returning and expires is not None:
        await _show(
            message,
            user,
            session,
            "Доступ закончился. Можно продлить ещё на 30 дней без автопродления.",
            [Action.BUY],
        )
    else:
        text = OFFER
        if returning:
            measured = (
                user.onboarding_completed_at is not None
                or (await BaselineRepository(session).get_latest_for_user(user.id)) is not None
            )
            text = return_offer(user, measured=measured)
        actions = [Action.BUY]
        if grant is None and grant_available(user, now):
            actions.append(Action.GRANT)
            text += "\n\nЕсли оплатить пока сложно, можно подать заявку на грант."
        await _show(message, user, session, text, actions)


@router.message(Command("offers"), F.chat.type == "private")
async def offers(message: Message, session: AsyncSession) -> None:
    user = await UserRepository(session).get_by_telegram_id(message.from_user.id)
    if user is None:
        await message.answer("Начни с /start.")
        return
    await show_offers(message, user, session)


@router.callback_query(F.data.in_({"sales_on", "sales_off"}))
async def change_consent(callback: CallbackQuery, session: AsyncSession) -> None:
    users = UserRepository(session)
    user = await users.get_by_telegram_id(callback.from_user.id)
    enable = callback.data == "sales_on"
    if (
        user is None
        or callback.message is None
        or callback.message.chat.id != callback.from_user.id
    ):
        await callback.answer("Открой личный чат с ботом и выбери /offers.")
        return
    locked = await users.get_by_id_for_update(user.id)
    available = (
        settings.course_sales_allowed(locked.telegram_id) and locked.paid_course and locked.course_cohort != "retained"
    )
    now = datetime.now(UTC)
    if not enable or available:
        await SalesRepository(session).set_consent(locked, enable=enable, now=now)
    # A failed Telegram acknowledgement must not undo an opt-out.
    await session.commit()
    if enable and not available:
        await callback.answer("Предложения недоступны.")
    elif enable:
        await callback.answer("Предложения и напоминания о доступе включены. Отключить — /offers.")
    else:
        await callback.answer("Предложения и напоминания о доступе отключены.")
    if isinstance(callback.message, Message) and callback.message.reply_markup:
        actions = [
            Action(button.callback_data)
            for row in callback.message.reply_markup.inline_keyboard
            for button in row
            if button.callback_data in Action
        ]
        # A stale keyboard must not reintroduce a purchase or a second grant.
        if await payment_pending(session, locked.id, now=now):
            actions.clear()
        has_access = entitled(locked.subscription_status, locked.subscription_expires_at, now=now)
        if Action.GRANT in actions and (
            not grant_available(locked, now) or await GrantRepository(session).for_user(locked.id)
        ):
            actions.remove(Action.GRANT)
        renewal = (
            locked.return_offer_at is None
            and locked.subscription_status == SubscriptionStatus.ACTIVE
            and locked.subscription_expires_at is not None
            and not locked.pending_days
        )
        if Action.BUY in actions and (
            (has_access and not renewal)
            or (locked.return_offer_at is not None and now < return_start(locked))
        ):
            actions.remove(Action.BUY)
        if Action.MEASURE in actions and not (has_access and locked.pending_days):
            actions.remove(Action.MEASURE)
        try:
            await callback.message.edit_reply_markup(
                reply_markup=keyboard(actions, enabled=enable) if available else None
            )
        except TelegramBadRequest as error:
            if "message is not modified" not in error.message:
                raise
