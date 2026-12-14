import logging
from datetime import UTC, datetime

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import texts
from app.bot.keyboards import cancel_keyboard
from app.config import settings
from app.db.models import User
from app.db.models_grant import GrantStatus
from app.db.repositories.grants import GrantRepository
from app.db.repositories.users import UserRepository
from app.services.course_pass import CoursePassService
from app.services.grants import CheckoutInProgress, GrantService
from app.services.sales import local_date

logger = logging.getLogger(__name__)
router = Router()
router.callback_query.filter(F.message.chat.type == "private")
router.message.filter(F.chat.type == "private")


class GrantForm(StatesGroup):
    reason = State()


_STATUS = {
    GrantStatus.PENDING: "Заявка на грант на рассмотрении. Я напишу, когда будет решение.",
    GrantStatus.APPROVED: "Грант одобрен! Тебе подарили 30 дней тренировок.",
    GrantStatus.DECLINED: "Спасибо, что рассказал о себе. В этот раз выдать грант не получилось.",
    GrantStatus.PAID: "Заявка закрыта, так как доступ уже был выдан.",
}


def _button(text: str, data: str) -> InlineKeyboardMarkup:
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text=text, callback_data=data)
    return keyboard.as_markup()


async def _notify(bot: Bot, recipient: int, text: str, markup: InlineKeyboardMarkup | None) -> None:
    try:
        await bot.send_message(recipient, text, reply_markup=markup)
    except TelegramAPIError as error:
        # A failed Telegram response can contain private text. Keep only the error class.
        logger.warning("Grant notification failed (%s)", type(error).__name__)


async def open_grant(
    message: Message, state: FSMContext, session: AsyncSession, user: User
) -> None:
    if message.chat.type != "private" or message.chat.id != user.telegram_id:
        return
    await state.clear()
    grant = await GrantRepository(session).for_user(user.id)
    if grant is not None:
        await message.answer(_STATUS[grant.status])
        return
    if not GrantService.eligible(user, now=datetime.now(UTC)):
        await message.answer(
            "Сейчас заявка на грант недоступна. Проверить доступ можно через /start."
        )
        return
    window = await CoursePassService(session).is_first_pass(user, now=datetime.now(UTC))
    terms = (
        "После одобрения будет 14 дней на первый замер. Если отложишь его дольше, 30 дней начнутся автоматически."
        if window else "Срок начнётся с одобрения. Твоя история сохранится."
    )
    await state.set_state(GrantForm.reason)
    await message.answer(
        "Хочешь тренироваться, но сейчас сложно оплатить программу? Мы можем подарить "
        f"30 дней тренировок. {terms}\n\n"
        "Напиши одним сообщением короткий абзац до 500 символов о том, почему сложно оплатить. "
        "Не присылай документы, контакты, суммы дохода и данные карты. "
        "Текст увидят администраторы при рассмотрении заявки. "
        "Заявку можно подать один раз. Чтобы отменить, нажми кнопку ниже.",
        reply_markup=cancel_keyboard(),
    )


@router.callback_query(F.data == "grant_apply")
async def apply(callback: CallbackQuery, state: FSMContext, session: AsyncSession) -> None:
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None:
        await callback.answer("Сначала открой /start.", show_alert=True)
        return
    await callback.answer()
    await open_grant(callback.message, state, session, user)


@router.message(GrantForm.reason)
async def submit(message: Message, state: FSMContext, session: AsyncSession) -> None:
    reason = (message.text or "").strip()
    if not reason or reason.startswith("/") or len(reason) > 500 or len(reason.splitlines()) != 1:
        await message.answer("Пришли один абзац обычным текстом до 500 символов или нажми /cancel.")
        return
    user = await UserRepository(session).get_by_telegram_id(message.from_user.id)
    if user is None:
        await state.clear()
        await message.answer("Сначала открой /start.")
        return
    grant = await GrantService(session).submit(user.id, reason, now=datetime.now(UTC))
    if grant is None:
        await open_grant(message, state, session, user)
        return
    await session.commit()
    await state.clear()
    for admin in settings.admin_id_list:
        await _notify(
            message.bot, admin, "Новая заявка на грант.", _button("К заявкам", "admin_grants")
        )
    await message.answer(
        _STATUS[GrantStatus.PENDING], reply_markup=_button("Статус заявки", "grant_apply")
    )


@router.callback_query(F.data.regexp(r"^admin_grants(:[0-9]{1,18})?$"))
async def review(callback: CallbackQuery, session: AsyncSession) -> None:
    if not settings.paid_course_enabled or not settings.is_admin(callback.from_user.id):
        await callback.answer(texts.ADMIN_ACCESS_DENIED, show_alert=True)
        return
    after_id = int(callback.data.partition(":")[2] or 0)
    grant = await GrantRepository(session).next_pending(after_id)
    await callback.answer()
    if grant is None:
        await callback.message.answer(
            "Больше заявок нет.", reply_markup=_button("В админку", "admin_menu")
        )
        return
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="Одобрить", callback_data=f"grant_approve:{grant.id}")
    keyboard.button(text="Отклонить", callback_data=f"grant_decline:{grant.id}")
    keyboard.button(text="Следующая", callback_data=f"admin_grants:{grant.id}")
    keyboard.button(text="В админку", callback_data="admin_menu")
    keyboard.adjust(2, 1)
    await callback.message.answer(
        f"Заявка на грант №{grant.id}\n\n{grant.reason}",
        reply_markup=keyboard.as_markup(),
        parse_mode=None,
        disable_web_page_preview=True,
        protect_content=True,
    )


@router.callback_query(F.data.regexp(r"^grant_(approve|decline):[0-9]{1,18}$"))
async def decide(callback: CallbackQuery, session: AsyncSession) -> None:
    if not settings.paid_course_enabled or not settings.is_admin(callback.from_user.id):
        await callback.answer(texts.ADMIN_ACCESS_DENIED, show_alert=True)
        return
    action, grant_id = callback.data.split(":")
    try:
        result = await GrantService(session).decide(
            int(grant_id),
            admin_id=callback.from_user.id,
            approve=action == "grant_approve",
            now=datetime.now(UTC),
        )
    except CheckoutInProgress:
        await callback.answer("Идёт оплата. Проверь заявку через несколько минут.", show_alert=True)
        return
    if result is None:
        await callback.answer("Эта заявка уже закрыта или недоступна.", show_alert=True)
        return
    user, grant = result
    await session.commit()
    text = _STATUS[grant.status]
    markup = None
    if grant.status == GrantStatus.APPROVED and user.activation_deadline_at is not None:
        deadline = local_date(user, user.activation_deadline_at)
        text += (
            f" Сделай замер до {deadline}. Если отложишь его дольше, срок начнётся автоматически."
            if user.activation_deadline_at > datetime.now(UTC) else " Срок уже идёт. Сделай первый замер."
        )
        markup = _button("Начать замер", "course_measure")
    await _notify(callback.bot, user.telegram_id, text, markup)
    await callback.answer("Решение сохранено.")
    await callback.message.edit_text(
        f"Заявка №{grant.id} закрыта.", reply_markup=_button("К заявкам", "admin_grants")
    )
