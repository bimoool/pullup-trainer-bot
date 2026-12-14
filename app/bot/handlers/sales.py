from datetime import UTC, datetime

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import SubscriptionStatus, User
from app.db.models_grant import GrantStatus
from app.db.repositories.grants import GrantRepository
from app.db.repositories.sales import SalesRepository
from app.db.repositories.users import UserRepository
from app.domain.constants import COURSE_PRICE_XTR
from app.services.sales import Action, grant_available, local_date

router = Router()

OFFER = (
    "💪 <b>Месяц подтягиваний с Турникмэном</b>\n\n"
    f"Стартовая цена — <b>{COURSE_PRICE_XTR} ⭐ за 30 дней</b>. "
    "Один платёж без автопродления. Планируемая цена после запуска — 1 500 ⭐.\n\n"
    "Две основные тренировки в неделю. Турникмэн подберёт подходы под твой уровень, "
    "отмерит отдых и пересчитает нагрузку по результатам. "
    "В зависимости от уровня понадобится резина или дополнительный вес.\n\n"
    "Купи сейчас, а первый замер сделай в удобный день. "
    "30 дней начнутся с замера или через 14 дней после покупки, что наступит раньше."
)


def keyboard(actions: list[Action], *, enabled: bool) -> InlineKeyboardMarkup:
    labels = {
        Action.BUY: f"Купить 30 дней · {COURSE_PRICE_XTR} ⭐",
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


async def _show(message: Message, user: User, text: str, actions: list[Action]) -> None:
    enabled = user.sales_consent_at is not None
    if not enabled:
        text += (
            "\n\nПо желанию могу присылать предложения, напоминания о замере и продлении. "
            "До трёх сообщений в неделю. Отключить можно в /offers."
        )
    await message.answer(text, reply_markup=keyboard(actions, enabled=enabled))


async def send_offer(message: Message, user: User, *, show_grant: bool = True) -> None:
    actions = [Action.BUY]
    text = OFFER
    if show_grant and grant_available(user, datetime.now(UTC)):
        actions.append(Action.GRANT)
        text += "\n\nЕсли оплатить пока сложно, можно подать заявку на грант."
    await _show(message, user, text, actions)


async def show_offers(message: Message, user: User, session: AsyncSession) -> None:
    if message.chat.type != "private" or message.chat.id != user.telegram_id:
        return
    if not settings.paid_course_enabled or not user.paid_course:
        await message.answer("Текущие условия доступа можно посмотреть в профиле.")
        return
    now = datetime.now(UTC)
    expires = user.subscription_expires_at
    if user.subscription_status == SubscriptionStatus.ACTIVE and (expires is None or expires > now):
        if expires is None:
            await _show(message, user, "Доступ уже открыт бессрочно.", [])
        elif user.pending_days and user.activation_deadline_at:
            deadline = user.activation_deadline_at
            if deadline > now:
                status = (
                    "Доступ открыт. 30 дней начнутся с замера или автоматически "
                    f"{local_date(user, deadline)}, что наступит раньше."
                )
            else:
                status = f"Срок уже идёт. Доступ до {local_date(user, expires)}."
            await _show(message, user, status, [Action.MEASURE])
        else:
            await _show(message, user, f"Доступ до {local_date(user, expires)}.", [Action.BUY])
        return
    grant = await GrantRepository(session).for_user(user.id)
    if grant and grant.status == GrantStatus.PENDING:
        await _show(
            message,
            user,
            "Заявка на грант на рассмотрении. Мы сообщим о решении. "
            "Если решишь купить доступ самостоятельно, заявка закроется после оплаты.",
            [Action.BUY],
        )
    elif expires is not None:
        await _show(
            message,
            user,
            f"Доступ закончился. Ещё 30 дней за {COURSE_PRICE_XTR} ⭐ без автопродления.",
            [Action.BUY],
        )
    else:
        await send_offer(message, user, show_grant=grant is None)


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
    if enable and (not settings.paid_course_enabled or not locked.paid_course):
        await callback.answer("Предложения недоступны.")
        return
    await SalesRepository(session).set_consent(locked, enable=enable, now=datetime.now(UTC))
    # A failed Telegram acknowledgement must not undo an opt-out.
    await session.commit()
    await callback.answer(
        "Предложения и напоминания о доступе включены. Отключить — /offers."
        if enable
        else "Предложения и напоминания о доступе отключены."
    )
    if isinstance(callback.message, Message) and callback.message.reply_markup:
        actions = [
            Action(button.callback_data)
            for row in callback.message.reply_markup.inline_keyboard
            for button in row
            if button.callback_data in Action
        ]
        try:
            await callback.message.edit_reply_markup(reply_markup=keyboard(actions, enabled=enable))
        except TelegramBadRequest as error:
            if "message is not modified" not in error.message:
                raise
