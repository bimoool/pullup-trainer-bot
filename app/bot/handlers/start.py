from datetime import UTC, datetime

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import texts
from app.bot.handlers.grants import open_grant
from app.bot.handlers.payments_stars import handle_pay_support
from app.bot.handlers.sales import show_offers
from app.bot.keyboards import (
    baseline_start_keyboard,
    bottom_menu_keyboard,
    gender_keyboard,
    onboarding_mini_app_keyboard,
)
from app.bot.states import OnboardingStates
from app.config import settings
from app.db.models import User
from app.db.repositories.baselines import BaselineRepository
from app.db.repositories.users import UserRepository
from app.services.course_pass import CoursePassService

# ВАЖНО: этот router подключается ПЕРВЫМ в app/bot/handlers/__init__.py —
# /start и /cancel обязаны перехватывать апдейт раньше любых хендлеров,
# завязанных на FSM-состояние (иначе, например, "/start" посреди ввода
# результата тренировки уйдёт в parse_reps и вернёт ошибку разбора
# вместо перезапуска — реальный баг, который эта очерёдность и чинит).
router = Router()


async def _go_home(message: Message, state: FSMContext, user: User, session: AsyncSession, *, cancelled: bool = False) -> None:
    """Общий "выход в начало" — используется и /start, и /cancel, и кнопкой
    отмены: если анкета не завершена, возвращает туда, где пользователь
    остановился в онбординге (а не в несуществующее для него главное меню),
    иначе — в главное меню.

    cancelled=True (Часть 10, пакет #2, п.18) — CANCELLED и WELCOME_BACK
    оба заканчивались на "Что делаем?", и /cancel/кнопка отмены слали ОБА
    подряд одним и тем же смыслом. Один текст вместо двух — "Отменено" для
    явной отмены, "С возвращением" для /start."""
    await state.clear()
    if user.onboarding_completed_at is None:
        if user.paid_course:
            if not CoursePassService.has_access_or_reserved(user, now=datetime.now(UTC)):
                await show_offers(message, user, session)
                return
            if await BaselineRepository(session).get_latest_for_user(user.id) is not None:
                await state.set_state(OnboardingStates.waiting_for_gender)
                await message.answer(
                    texts.QUESTIONNAIRE_OPTIONAL_GENDER_PROMPT, reply_markup=gender_keyboard(skip_callback="qnr_skip:gender")
                )
                return
            await state.set_state(OnboardingStates.waiting_for_baseline_reps)
            await message.answer(texts.BASELINE_GUIDE, reply_markup=baseline_start_keyboard())
            if settings.mini_app_url:
                await message.answer(texts.ONBOARDING_OPEN_MINI_APP, reply_markup=onboarding_mini_app_keyboard())
            return
        await state.set_state(OnboardingStates.waiting_for_baseline_reps)
        await message.answer(texts.ONBOARDING_INTRO)
        # issue #141: замер+анкета полностью работают в Mini App
        # (OnboardingScreen.tsx, issue #124) — ведём туда сразу, а не в
        # текстовый ввод. Текстовый путь (waiting_for_baseline_reps выше уже
        # выставлен) остаётся рабочим как запасной — на случай, если человек
        # проигнорирует кнопку и всё равно напишет число в чат (см.
        # onboarding.py::handle_baseline_reps, не тронут этим issue), и как
        # единственный путь целиком, если Mini App ещё не настроена на этом
        # окружении (settings.mini_app_url пуст).
        if settings.mini_app_url:
            await message.answer(
                texts.ONBOARDING_OPEN_MINI_APP, reply_markup=onboarding_mini_app_keyboard(),
            )
        else:
            await message.answer(texts.ONBOARDING_WHAT_NEXT)
            await message.answer(texts.BASELINE_GUIDE, reply_markup=baseline_start_keyboard())
        return
    if (
        not cancelled
        and user.return_offer_at is not None
        and settings.paid_course_enabled
        and not CoursePassService.has_access_or_reserved(user, now=datetime.now(UTC))
    ):
        await show_offers(message, user, session)
        return
    text = texts.CANCELLED if cancelled else texts.WELCOME_BACK
    await message.answer(text, reply_markup=bottom_menu_keyboard(is_admin=settings.is_admin(user.telegram_id)))


@router.message(CommandStart(), F.chat.type == "private")
async def handle_start(message: Message, state: FSMContext, session: AsyncSession) -> None:
    user = await UserRepository(session).get_or_register(message.from_user.id)
    command = (message.text or "").partition(" ")[2].strip()
    if command == "grant":
        await open_grant(message, state, session, user)
        return
    if command == "offers":
        await state.clear()
        await show_offers(message, user, session)
        return
    if command == "support":
        await handle_pay_support(message, state, session)
        return
    await _go_home(message, state, user, session)


@router.callback_query(F.data == "course_measure", F.message.chat.type == "private")
async def start_course_measure(callback: CallbackQuery, state: FSMContext, session: AsyncSession) -> None:
    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    await callback.answer()
    if user and user.paid_course:
        await _go_home(callback.message, state, user, session)


@router.message(Command("cancel"), F.chat.type == "private")
async def handle_cancel_command(message: Message, state: FSMContext, session: AsyncSession) -> None:
    users = UserRepository(session)
    user = await users.get_by_telegram_id(message.from_user.id)
    if user is None:
        await state.clear()
        await message.answer(texts.CANCELLED)
        return
    await _go_home(message, state, user, session, cancelled=True)


@router.callback_query(F.data == "cancel_flow", F.message.chat.type == "private")
async def handle_cancel_callback(callback: CallbackQuery, state: FSMContext, session: AsyncSession) -> None:
    users = UserRepository(session)
    user = await users.get_by_telegram_id(callback.from_user.id)
    if user is not None:
        await _go_home(callback.message, state, user, session, cancelled=True)
    else:
        await state.clear()
        await callback.message.answer(texts.CANCELLED)
    await callback.answer()


@router.message(Command("help"))
async def handle_help_command(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(texts.HELP_TEXT)
