import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InputMediaPhoto, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import texts
from app.bot.formatting import format_subscription_status
from app.bot.handlers.subscription import _robokassa_available
from app.bot.keyboards import (
    BOTTOM_MENU_ADMIN,
    admin_broadcast_collect_keyboard,
    admin_broadcast_confirm_keyboard,
    admin_dm_prompt_keyboard,
    admin_menu_keyboard,
    admin_reset_confirm_keyboard,
    admin_user_card_keyboard,
    admin_user_list_keyboard,
    cancel_keyboard,
    payment_link_keyboard,
    profile_keyboard,
    qa_fresh_reset_confirm_keyboard,
)
from app.bot.middlewares import MediaGroupMiddleware
from app.bot.states import AdminStates
from app.config import settings
from app.db.models import User
from app.db.repositories.users import UserRepository
from app.db.repositories.weekly_digests import WeeklyDigestRepository
from app.diagnostics import safe_exception_trace
from app.domain.constants import ADMIN_TEST_PAYMENT_AMOUNT_RUB, WEEKLY_DIGEST_REPLY_DEADLINE_HOURS
from app.services.admin import FUNNEL_STEPS, AdminService, UserCard
from app.services.admin_reset import reset_user_progress
from app.services.gamification import GamificationService
from app.services.qa_fresh_reset import ResetReport, run_fresh_reset
from app.services.qa_staging_guard import (
    NotStagingError,
    StagingEnvironment,
    identify_running_staging,
)
from app.services.robokassa import RobokassaClient, RobokassaService
from app.services.subscription import SubscriptionService
from app.workers.weekly_digest import send_weekly_digest_reminder

logger = logging.getLogger(__name__)

router = Router()
# Только альбомы (media_group_id), долетевшие до этого роутера — рассылка
# всем (handle_admin_broadcast_text), еженедельный дайджест
# (handle_weekly_digest_reply) и личное сообщение из карточки пользователя
# (handle_admin_dm_text) читают несколько фото через data["album"] (issue
# #72), остальные хендлеры не завязаны на photo и не замечают буферизацию.
router.message.outer_middleware(MediaGroupMiddleware())


def _is_admin(telegram_id: int) -> bool:
    return settings.is_admin(telegram_id)


def _user_label(user: User) -> str:
    return f"@{user.username}" if user.username else f"id {user.telegram_id}"


@router.message(Command("admin"))
@router.message(F.text == BOTTOM_MENU_ADMIN)
async def handle_admin_command(message: Message, state: FSMContext) -> None:
    """Тот же обработчик и для команды /admin, и для кнопки "🛠 Админка" в
    постоянном нижнем меню (видна только админам, см. bottom_menu_keyboard)
    — кнопка не более чем ярлык для той же команды, не отдельный сценарий."""
    if not _is_admin(message.from_user.id):
        await message.answer(texts.ADMIN_ACCESS_DENIED)
        return
    await state.clear()
    await message.answer(texts.ADMIN_MENU_HEADER, reply_markup=admin_menu_keyboard(settings.admin_sheet_url))


@router.callback_query(F.data == "admin_menu")
async def handle_admin_menu(callback: CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(callback.from_user.id):
        await callback.answer(texts.ADMIN_ACCESS_DENIED, show_alert=True)
        return
    await state.clear()
    await callback.message.answer(texts.ADMIN_MENU_HEADER, reply_markup=admin_menu_keyboard(settings.admin_sheet_url))
    await callback.answer()


@router.callback_query(F.data == "admin_funnel")
async def handle_admin_funnel(callback: CallbackQuery, session: AsyncSession) -> None:
    if not _is_admin(callback.from_user.id):
        await callback.answer(texts.ADMIN_ACCESS_DENIED, show_alert=True)
        return

    funnel = await AdminService(session).compute_funnel()
    text = texts.ADMIN_FUNNEL_HEADER
    for step in FUNNEL_STEPS:
        users = funnel.steps[step]
        if not users:
            text += texts.ADMIN_FUNNEL_STEP_EMPTY.format(step=step)
            continue
        lines = "\n".join(
            texts.ADMIN_FUNNEL_USER_LINE.format(username=u.username or "—", telegram_id=u.telegram_id) for u in users
        )
        text += texts.ADMIN_FUNNEL_STEP.format(step=step, count=len(users), users=lines)

    await callback.message.answer(text, reply_markup=admin_menu_keyboard(settings.admin_sheet_url))
    await callback.answer()


@router.callback_query(F.data.regexp(r"^admin_users(:\d+)?$"))
async def handle_admin_users(callback: CallbackQuery, session: AsyncSession) -> None:
    if not _is_admin(callback.from_user.id):
        await callback.answer(texts.ADMIN_ACCESS_DENIED, show_alert=True)
        return

    page = int(callback.data.partition(":")[2] or 0)
    users = await UserRepository(session).list_all()
    await callback.message.answer(texts.ADMIN_USERS_HEADER, reply_markup=admin_user_list_keyboard(users, page))
    await callback.answer()


def _format_user_card(card: UserCard) -> str:
    user = card.user
    subscription = format_subscription_status(user, show_expired_date=True)
    return texts.ADMIN_USER_CARD.format(
        name=_user_label(user), telegram_id=user.telegram_id,
        baseline_count=card.baseline_count, workout_count=card.workout_count,
        target_a=card.target_a.target, target_b=card.target_b.target,
        subscription=subscription, coins=user.coins_balance,
    )


@router.callback_query(F.data.startswith("admin_user:"))
async def handle_admin_user_card(callback: CallbackQuery, session: AsyncSession) -> None:
    if not _is_admin(callback.from_user.id):
        await callback.answer(texts.ADMIN_ACCESS_DENIED, show_alert=True)
        return

    user_id = int(callback.data.removeprefix("admin_user:"))
    user = await UserRepository(session).get_by_id(user_id)
    card = await AdminService(session).build_user_card(user)

    await callback.message.answer(_format_user_card(card), reply_markup=admin_user_card_keyboard(user_id))
    await callback.answer()


#: Telegram copyMessages принимает 1–100 id за вызов — больше в одну рассылку не берём.
BROADCAST_MAX_MESSAGES = 100
#: Пауза между получателями: лимит Telegram ~30 сообщений/с на бота.
BROADCAST_SEND_INTERVAL_SECONDS = 0.05

# Один процесс бота (long polling), апдейты обрабатываются конкурентными
# задачами: части пересланной статьи приходят почти одновременно, а кнопку
# «Отправить всем» можно нажать дважды. Чтение-изменение-запись FSM-данных
# (Redis) и переход preview → sending делаются только под этой блокировкой —
# иначе id сообщений терялись бы, а второе нажатие запустило бы вторую рассылку.
_broadcast_lock = asyncio.Lock()


@router.callback_query(F.data == "admin_broadcast")
async def handle_admin_broadcast_start(callback: CallbackQuery, state: FSMContext) -> None:
    """Шаг 1 "📢 Рассылка всем": приём статьи. Ничего никому не отправляется,
    пока админ не посмотрит копию и отдельно не подтвердит отправку."""
    if not _is_admin(callback.from_user.id):
        await callback.answer(texts.ADMIN_ACCESS_DENIED, show_alert=True)
        return
    async with _broadcast_lock:
        await state.set_state(AdminStates.waiting_for_broadcast_text)
        await state.set_data({"broadcast_chat_id": callback.from_user.id, "broadcast_message_ids": []})
    await callback.message.answer(texts.ADMIN_BROADCAST_PROMPT, reply_markup=admin_broadcast_collect_keyboard())
    await callback.answer()


def _broadcast_source_text(message: Message) -> str | None:
    """Источник рассылаемого текста: у обычного текстового сообщения это
    message.text, но у сообщения с картинкой Telegram кладёт подпись в
    message.caption, а message.text остаётся None. Раньше оба
    вызывающих места (_broadcast_to_onboarded_users, WeeklyDigestRepository.
    record) брали message.text напрямую — рассылка с картинкой падала на
    `SendMessage.text=None` (aiogram/pydantic не пускает None в text),
    прод-инцидент issue #69."""
    return message.text or message.caption


def _album_photo_file_ids(album: list[Message]) -> list[str]:
    return [m.photo[-1].file_id for m in album if m.photo]


def _album_caption(album: list[Message]) -> str | None:
    """Telegram кладёт подпись альбома только в ОДНО из его сообщений (не
    обязательно первое по порядку получения) — ищем её по всем частям, а не
    только у той, что дошла до буфера первой (см. MediaGroupMiddleware)."""
    return next((m.caption for m in album if m.caption), None)


async def _broadcast(bot: Bot, message: Message, users: list[User], album: list[Message] | None = None) -> tuple[int, int]:
    """Механизм отправки еженедельного дайджеста (handle_weekly_digest_reply,
    весь список пользователей — issue #84). Ручная "📢 Рассылка всем" сюда
    больше не ходит: она копирует исходные сообщения (_copy_to_users) после
    предпросмотра и подтверждения. Список адресатов выбирает вызывающий
    (_broadcast_to_all_users), эта функция
    только знает, КАК отправить, не КОМУ. parse_mode=None: текст набирает
    человек (админ), не наш HTML-шаблон — случайные "<"/"&" не должны
    ронять рассылку ошибкой парсинга сущностей.

    Сообщение с картинкой (message.photo) пересылается через send_photo с
    той же подписью, не send_message — иначе картинка терялась бы молча,
    а caption ушёл бы как обычный текст без неё.

    Несколько фото в одной рассылке (album, буферизован MediaGroupMiddleware
    по media_group_id, issue #72) — send_media_group с caption на первом
    элементе массива, Telegram показывает её как общую подпись альбома;
    caption на остальных элементах Telegram молча игнорирует, если бы он
    там был — не только на первом фото по отдельности (был бы старый баг:
    альбом уходил как одно фото с подписью, остальные без текста)."""
    photos = _album_photo_file_ids(album) if album else ([message.photo[-1].file_id] if message.photo else [])
    text = _album_caption(album) if album else _broadcast_source_text(message)
    sent = 0
    for user in users:
        try:
            if len(photos) > 1:
                media = [InputMediaPhoto(media=photos[0], caption=text, parse_mode=None)] + [
                    InputMediaPhoto(media=file_id) for file_id in photos[1:]
                ]
                await bot.send_media_group(user.telegram_id, media)
            elif photos:
                await bot.send_photo(user.telegram_id, photos[0], caption=text, parse_mode=None)
            else:
                await bot.send_message(user.telegram_id, text, parse_mode=None)
            sent += 1
        except TelegramAPIError as exception:
            logger.warning("broadcast: failed to notify user %s; %s", user.telegram_id, safe_exception_trace(exception))
    return sent, len(users)


async def _broadcast_to_all_users(
    bot: Bot, session: AsyncSession, message: Message, album: list[Message] | None = None,
) -> tuple[int, int]:
    """Еженедельный дайджест — охват шире ручной рассылки: включает и не
    прошедших онбординг (issue #84), цель — вернуть тех, кто начал, но не
    закончил анкету."""
    users = await UserRepository(session).list_all()
    return await _broadcast(bot, message, users, album=album)


@router.message(AdminStates.waiting_for_broadcast_text)
async def handle_admin_broadcast_text(
    message: Message, state: FSMContext, album: list[Message] | None = None,
) -> None:
    """Сохраняет только id исходных сообщений (текст/медиа/альбом, в т.ч.
    пересланные) — содержимое не пересобирается, а копируется как есть
    (copyMessages), поэтому оформление, ссылки и медиа сохраняются."""
    if not _is_admin(message.from_user.id):
        return
    incoming = [m.message_id for m in album] if album else [message.message_id]
    async with _broadcast_lock:
        if await state.get_state() != AdminStates.waiting_for_broadcast_text.state:
            return
        data = await state.get_data()
        ids: list[int] = list(data.get("broadcast_message_ids", []))
        if len(ids) + len(incoming) > BROADCAST_MAX_MESSAGES:
            await message.answer(texts.ADMIN_BROADCAST_TOO_MANY.format(limit=BROADCAST_MAX_MESSAGES))
            return
        ids = sorted(set(ids) | set(incoming))
        await state.update_data(broadcast_chat_id=message.chat.id, broadcast_message_ids=ids)
    await message.answer(
        texts.ADMIN_BROADCAST_COLLECTED.format(count=len(ids)), reply_markup=admin_broadcast_collect_keyboard(),
    )


async def _broadcast_recipients(session: AsyncSession, admin_telegram_id: int) -> list[User]:
    """Все зарегистрированные пользователи, кроме администратора, который
    запускает рассылку (он уже получил копию на предпросмотре)."""
    users = await UserRepository(session).list_all()
    return [u for u in users if u.telegram_id != admin_telegram_id]


@router.callback_query(F.data == "admin_broadcast_preview")
async def handle_admin_broadcast_preview(callback: CallbackQuery, state: FSMContext, session: AsyncSession) -> None:
    """Шаг 2: копия статьи — ТОЛЬКО нажавшему админу, затем отдельный вопрос
    «Отправить всем / Отмена». Больше никому на этом шаге не уходит ничего."""
    admin_id = callback.from_user.id
    if not _is_admin(admin_id):
        await callback.answer(texts.ADMIN_ACCESS_DENIED, show_alert=True)
        return
    async with _broadcast_lock:
        if await state.get_state() != AdminStates.waiting_for_broadcast_text.state:
            await callback.answer(texts.ADMIN_BROADCAST_STALE, show_alert=True)
            return
        data = await state.get_data()
        ids = data.get("broadcast_message_ids") or []
        if not ids:
            await callback.answer(texts.ADMIN_BROADCAST_EMPTY, show_alert=True)
            return
        await state.set_state(AdminStates.broadcast_preview)
    await callback.answer()
    try:
        await callback.bot.copy_messages(chat_id=admin_id, from_chat_id=data["broadcast_chat_id"], message_ids=ids)
    except TelegramAPIError as exception:
        logger.warning("broadcast: preview copy failed; %s", safe_exception_trace(exception))
        await state.clear()
        await callback.message.answer(texts.ADMIN_BROADCAST_PREVIEW_FAILED)
        return
    recipients = await _broadcast_recipients(session, admin_id)
    await callback.message.answer(
        texts.ADMIN_BROADCAST_CONFIRM.format(recipients=len(recipients)),
        reply_markup=admin_broadcast_confirm_keyboard(len(recipients)),
    )


@router.callback_query(F.data == "admin_broadcast_cancel")
async def handle_admin_broadcast_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(callback.from_user.id):
        await callback.answer(texts.ADMIN_ACCESS_DENIED, show_alert=True)
        return
    async with _broadcast_lock:
        current = await state.get_state()
        if current not in (AdminStates.waiting_for_broadcast_text.state, AdminStates.broadcast_preview.state):
            await callback.answer(texts.ADMIN_BROADCAST_STALE, show_alert=True)
            return
        await state.clear()
    await callback.answer()
    await callback.message.answer(texts.ADMIN_BROADCAST_CANCELLED)
    await callback.message.answer(texts.ADMIN_MENU_HEADER, reply_markup=admin_menu_keyboard(settings.admin_sheet_url))


@dataclass
class BroadcastReport:
    total: int
    sent: int = 0
    blocked: int = 0
    failed: int = 0


async def _copy_to_users(bot: Bot, from_chat_id: int, message_ids: list[int], users: list[User]) -> BroadcastReport:
    """Копирует сохранённые сообщения каждому получателю (copyMessages: без
    шапки «переслано из», альбомы остаются альбомами). Ошибка одного
    получателя не останавливает рассылку — она попадает в счётчики."""
    report = BroadcastReport(total=len(users))
    for user in users:
        for attempt in range(2):
            try:
                await bot.copy_messages(chat_id=user.telegram_id, from_chat_id=from_chat_id, message_ids=message_ids)
                report.sent += 1
            except TelegramRetryAfter as exc:
                if attempt == 0:
                    await asyncio.sleep(exc.retry_after)
                    continue
                report.failed += 1
            except TelegramForbiddenError:
                report.blocked += 1
            except TelegramAPIError as exception:
                logger.warning("broadcast: failed to copy to user %s; %s", user.telegram_id, safe_exception_trace(exception))
                report.failed += 1
            break
        await asyncio.sleep(BROADCAST_SEND_INTERVAL_SECONDS)
    return report


@router.callback_query(F.data == "admin_broadcast_send")
async def handle_admin_broadcast_send(callback: CallbackQuery, state: FSMContext, session: AsyncSession) -> None:
    """Шаг 3: массовая отправка — только из состояния предпросмотра.
    Переход в broadcast_sending под блокировкой: второе нажатие (или старая
    кнопка после отмены/рестарта) видит другое состояние и ничего не шлёт."""
    admin_id = callback.from_user.id
    if not _is_admin(admin_id):
        await callback.answer(texts.ADMIN_ACCESS_DENIED, show_alert=True)
        return
    async with _broadcast_lock:
        if await state.get_state() != AdminStates.broadcast_preview.state:
            await callback.answer(texts.ADMIN_BROADCAST_STALE, show_alert=True)
            return
        data = await state.get_data()
        await state.set_state(AdminStates.broadcast_sending)

    recipients = await _broadcast_recipients(session, admin_id)
    await callback.answer()
    await callback.message.answer(texts.ADMIN_BROADCAST_STARTED.format(recipients=len(recipients)))
    logger.info("broadcast: started by %s, %s recipients, messages %s", admin_id, len(recipients), data["broadcast_message_ids"])
    report = await _copy_to_users(callback.bot, data["broadcast_chat_id"], data["broadcast_message_ids"], recipients)
    logger.info("broadcast: finished %s", report)

    # Админ мог за время отправки начать новый черновик — его не стираем.
    async with _broadcast_lock:
        if await state.get_state() == AdminStates.broadcast_sending.state:
            await state.clear()
    await callback.message.answer(
        texts.ADMIN_BROADCAST_REPORT.format(
            sent=report.sent, total=report.total, blocked=report.blocked, failed=report.failed,
        ),
    )
    await callback.message.answer(texts.ADMIN_MENU_HEADER, reply_markup=admin_menu_keyboard(settings.admin_sheet_url))


@router.callback_query(F.data == "admin_weekly_digest_now")
async def handle_admin_weekly_digest_now(callback: CallbackQuery, dispatcher: Dispatcher, session: AsyncSession) -> None:
    """"🗞 Разослать дайджест сейчас" (issue #86) — ручной запуск ТОГО ЖЕ
    процесса, что и воскресный крон (app/workers/weekly_digest.py::register),
    без дублирования сбора коммитов/issues или логики рассылки:
    send_weekly_digest_reminder сама шлёт напоминание всем settings.
    admin_id_list и выставляет FSM-состояние waiting_for_weekly_digest_text
    — дальнейший ответ ловит тот же handle_weekly_digest_reply, что и у
    расписания. dispatcher инжектится aiogram'ом автоматически (Dispatcher.
    feed_update кладёт self в data как "dispatcher"), тем же способом, что
    и bot/session — не нужно прокидывать его отдельным параметром роутера."""
    if not _is_admin(callback.from_user.id):
        await callback.answer(texts.ADMIN_ACCESS_DENIED, show_alert=True)
        return
    await send_weekly_digest_reminder(callback.bot, dispatcher, session=session)
    await callback.answer(texts.ADMIN_WEEKLY_DIGEST_TRIGGERED_TOAST)


@router.callback_query(F.data.startswith("admin_dm:"))
async def handle_admin_dm_start(callback: CallbackQuery, state: FSMContext, session: AsyncSession) -> None:
    if not _is_admin(callback.from_user.id):
        await callback.answer(texts.ADMIN_ACCESS_DENIED, show_alert=True)
        return

    user_id = int(callback.data.removeprefix("admin_dm:"))
    user = await UserRepository(session).get_by_id(user_id)
    await state.update_data(admin_target_user_id=user_id)
    await state.set_state(AdminStates.waiting_for_dm_text)
    await callback.message.answer(
        texts.ADMIN_DM_PROMPT.format(name=_user_label(user)), reply_markup=admin_dm_prompt_keyboard(user_id),
    )
    await callback.answer()


@router.callback_query(AdminStates.waiting_for_dm_text, F.data.startswith("admin_dm_template:"))
async def handle_admin_dm_template(callback: CallbackQuery) -> None:
    """Telegram не даёт боту подставить текст в чужое поле ввода (см.
    admin_dm_prompt_keyboard) — присылаем заготовку отдельным сообщением
    без разметки, чтобы долгим нажатием скопировалась один в один. Ничего
    не отправляет получателю и не меняет состояние — следующий текст от
    админа по-прежнему уходит через handle_admin_dm_text как обычно."""
    await callback.message.answer(texts.ADMIN_DM_INCIDENT_TEMPLATE, parse_mode=None)
    await callback.answer(texts.ADMIN_DM_TEMPLATE_SENT_TOAST, show_alert=True)


@router.message(AdminStates.waiting_for_dm_text)
async def handle_admin_dm_text(
    message: Message, state: FSMContext, session: AsyncSession, album: list[Message] | None = None,
) -> None:
    data = await state.get_data()
    user = await UserRepository(session).get_by_id(data["admin_target_user_id"])

    # Та же буферизация альбома по media_group_id (issue #72), что и у
    # рассылки — без неё несколько фото в личном сообщении ушли бы
    # получателю отдельными сообщениями, не альбомом с общей подписью.
    photos = _album_photo_file_ids(album) if album else ([message.photo[-1].file_id] if message.photo else [])
    caption = _album_caption(album) if album else message.caption

    try:
        if len(photos) > 1:
            media = [InputMediaPhoto(media=photos[0], caption=caption, parse_mode=None)] + [
                InputMediaPhoto(media=file_id) for file_id in photos[1:]
            ]
            await message.bot.send_media_group(user.telegram_id, media)
        elif photos:
            await message.bot.send_photo(user.telegram_id, photos[0], caption=caption, parse_mode=None)
        else:
            await message.bot.send_message(user.telegram_id, message.text, parse_mode=None)
        await message.answer(texts.ADMIN_DM_DONE)
    except TelegramAPIError:
        await message.answer(texts.ADMIN_DM_FAILED)

    await state.clear()
    await message.answer(texts.ADMIN_MENU_HEADER, reply_markup=admin_menu_keyboard(settings.admin_sheet_url))


@router.callback_query(F.data.startswith("admin_grant_days:"))
async def handle_admin_grant_days_start(callback: CallbackQuery, state: FSMContext, session: AsyncSession) -> None:
    if not _is_admin(callback.from_user.id):
        await callback.answer(texts.ADMIN_ACCESS_DENIED, show_alert=True)
        return

    user_id = int(callback.data.removeprefix("admin_grant_days:"))
    user = await UserRepository(session).get_by_id(user_id)
    if user is None or (user.paid_course and user.onboarding_completed_at is None):
        await callback.answer("До завершения регистрации используй раздел «Заявки на грант».", show_alert=True)
        return
    await state.update_data(admin_target_user_id=user_id)
    await state.set_state(AdminStates.waiting_for_grant_days)
    await callback.message.answer(
        texts.ADMIN_GRANT_DAYS_PROMPT.format(name=_user_label(user)), reply_markup=cancel_keyboard(),
    )
    await callback.answer()


@router.message(AdminStates.waiting_for_grant_days)
async def handle_admin_grant_days_value(message: Message, state: FSMContext, session: AsyncSession) -> None:
    try:
        days = int((message.text or "").strip())
    except ValueError:
        await message.answer(texts.ADMIN_GRANT_INVALID_NUMBER)
        return
    if days <= 0:
        await message.answer(texts.ADMIN_GRANT_INVALID_NUMBER)
        return

    data = await state.get_data()
    if not _is_admin(message.from_user.id):
        await state.clear()
        await message.answer(texts.ADMIN_ACCESS_DENIED)
        return
    user = await UserRepository(session).get_by_id_for_update(data["admin_target_user_id"])
    if user.paid_course and user.onboarding_completed_at is None:
        await state.clear()
        await message.answer("До завершения регистрации используй раздел «Заявки на грант».")
        return
    updated = await SubscriptionService(session).grant_by_admin(user.id, now=datetime.now(UTC), days=days)

    await state.clear()
    await message.answer(texts.ADMIN_GRANT_DAYS_DONE.format(days=days, name=_user_label(user)))
    await message.answer(texts.ADMIN_MENU_HEADER, reply_markup=admin_menu_keyboard(settings.admin_sheet_url))

    # Продление уже записано выше — сбой пуша (юзер заблокировал бота и
    # т.п.) не должен выглядеть как неудачная выдача подписки для админа.
    try:
        await message.bot.send_message(
            user.telegram_id,
            texts.ADMIN_SUBSCRIPTION_EXTENDED_PUSH.format(
                days=days, expires_at=updated.subscription_expires_at.strftime("%d.%m.%Y"),
            ),
        )
    except TelegramAPIError as exception:
        logger.warning("admin grant_days: failed to notify user %s about extension; %s", user.telegram_id, safe_exception_trace(exception))


@router.callback_query(F.data.startswith("admin_grant_coins:"))
async def handle_admin_grant_coins_start(callback: CallbackQuery, state: FSMContext, session: AsyncSession) -> None:
    if not _is_admin(callback.from_user.id):
        await callback.answer(texts.ADMIN_ACCESS_DENIED, show_alert=True)
        return

    user_id = int(callback.data.removeprefix("admin_grant_coins:"))
    user = await UserRepository(session).get_by_id(user_id)
    await state.update_data(admin_target_user_id=user_id)
    await state.set_state(AdminStates.waiting_for_grant_coins)
    await callback.message.answer(
        texts.ADMIN_GRANT_COINS_PROMPT.format(name=_user_label(user)), reply_markup=cancel_keyboard(),
    )
    await callback.answer()


@router.message(AdminStates.waiting_for_grant_coins)
async def handle_admin_grant_coins_value(message: Message, state: FSMContext, session: AsyncSession) -> None:
    try:
        amount = int((message.text or "").strip())
    except ValueError:
        await message.answer(texts.ADMIN_GRANT_INVALID_NUMBER)
        return

    data = await state.get_data()
    user = await UserRepository(session).get_by_id(data["admin_target_user_id"])
    await GamificationService(session).grant_coins_by_admin(user.id, amount)

    await state.clear()
    await message.answer(texts.ADMIN_GRANT_COINS_DONE.format(amount=amount, name=_user_label(user)))
    await message.answer(texts.ADMIN_MENU_HEADER, reply_markup=admin_menu_keyboard(settings.admin_sheet_url))


# --- Полный сброс СВОЕГО (админа) аккаунта — инструмент для ручного
# тестирования (Часть 9), кнопка в Профиле, а не в списке пользователей:
# в отличие от остальной админки выше, здесь нет admin_target_user_id —
# действие всегда над собственным аккаунтом вызвавшего.


@router.callback_query(F.data == "admin_reset_prompt")
async def handle_admin_reset_prompt(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await callback.answer(texts.ADMIN_ACCESS_DENIED, show_alert=True)
        return
    await callback.message.answer(texts.ADMIN_RESET_WARNING, reply_markup=admin_reset_confirm_keyboard())
    await callback.answer()


@router.callback_query(F.data == "admin_reset_cancel")
async def handle_admin_reset_cancel(callback: CallbackQuery) -> None:
    await callback.answer(texts.CANCELLED)


@router.callback_query(F.data == "admin_reset_confirm")
async def handle_admin_reset_confirm(callback: CallbackQuery, state: FSMContext, session: AsyncSession) -> None:
    if not _is_admin(callback.from_user.id):
        await callback.answer(texts.ADMIN_ACCESS_DENIED, show_alert=True)
        return

    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    await reset_user_progress(session, user.id)

    await state.clear()
    await callback.message.answer(texts.ADMIN_RESET_DONE, reply_markup=profile_keyboard(is_admin=True))


# --- 🧪 Fresh reset (staging) — QA-only (app/services/qa_fresh_reset.py). Только ADMIN_IDS, только на
# positively-identified staging (fail closed: в проде кнопки нет, а команда/колбэк отвечают «недоступно»),
# только СВОЙ аккаунт — telegram_id берётся из callback.from_user/message.from_user, параметра нет.


def _qa_staging() -> tuple[StagingEnvironment | None, str | None]:
    try:
        return identify_running_staging(), None
    except NotStagingError as exc:
        return None, str(exc)


def _format_qa_dry_run(report: ResetReport, staging: StagingEnvironment) -> str:
    rows = "\n".join(f"• {category}: {n}" for category, n in report.rows_by_category.items())
    expires = report.entitlement_expires_at.date().isoformat() if report.entitlement_expires_at else "без срока"
    guards = (
        texts.QA_FRESH_RESET_GUARDS_OK if report.ok
        else texts.QA_FRESH_RESET_GUARDS_FAILED.format(failures="\n".join(f"• {f}" for f in report.guard_failures))
    )
    history = "\n".join(
        f"• #{row.id} {row.status}/{row.source}: {row.started_at:%Y-%m-%d} → {row.ends_at:%Y-%m-%d} "
        f"(записано {row.created_at:%Y-%m-%d %H:%M} UTC)"
        for row in report.subscription_history
    ) or texts.QA_FRESH_RESET_HISTORY_EMPTY
    return texts.QA_FRESH_RESET_DRY_RUN.format(
        db=staging.db_name, host=staging.mini_app_host, rows=rows, total=sum(report.rows_by_table.values()),
        entitlement=f"{report.entitlement_status} до {expires}",
        access="есть" if report.entitlement_active else "НЕТ", history=history, guards=guards,
    )


async def _qa_fresh_reset_dry_run(answer, telegram_id: int, session: AsyncSession) -> None:
    staging, reason = _qa_staging()
    if staging is None:
        await answer(texts.QA_FRESH_RESET_UNAVAILABLE.format(reason=reason))
        return
    report = await run_fresh_reset(session, telegram_id=telegram_id, staging=staging, apply=False)
    await answer(
        _format_qa_dry_run(report, staging), reply_markup=qa_fresh_reset_confirm_keyboard() if report.ok else None,
    )


@router.message(Command("qa_fresh_reset"))
async def handle_qa_fresh_reset_command(message: Message, session: AsyncSession) -> None:
    if not _is_admin(message.from_user.id):
        await message.answer(texts.ADMIN_ACCESS_DENIED)
        return
    await _qa_fresh_reset_dry_run(message.answer, message.from_user.id, session)


@router.callback_query(F.data == "qa_fresh_reset_prompt")
async def handle_qa_fresh_reset_prompt(callback: CallbackQuery, session: AsyncSession) -> None:
    if not _is_admin(callback.from_user.id):
        await callback.answer(texts.ADMIN_ACCESS_DENIED, show_alert=True)
        return
    await _qa_fresh_reset_dry_run(callback.message.answer, callback.from_user.id, session)
    await callback.answer()


@router.callback_query(F.data == "qa_fresh_reset_cancel")
async def handle_qa_fresh_reset_cancel(callback: CallbackQuery) -> None:
    await callback.answer(texts.CANCELLED)


@router.callback_query(F.data == "qa_fresh_reset_confirm")
async def handle_qa_fresh_reset_confirm(callback: CallbackQuery, state: FSMContext, session: AsyncSession) -> None:
    if not _is_admin(callback.from_user.id):
        await callback.answer(texts.ADMIN_ACCESS_DENIED, show_alert=True)
        return
    staging, reason = _qa_staging()
    if staging is None:
        await callback.answer(texts.QA_FRESH_RESET_UNAVAILABLE.format(reason=reason), show_alert=True)
        return
    await callback.message.edit_reply_markup()
    try:
        report = await run_fresh_reset(session, telegram_id=callback.from_user.id, staging=staging, apply=True)
    except Exception as exc:  # сервис уже сделал ROLLBACK; QA-сессии нужен явный ответ, а не тишина
        diagnostic = safe_exception_trace(exc)
        logger.exception("qa_fresh_reset: unexpected error, rolled back; %s", diagnostic, exc_info=False)
        await callback.message.answer(texts.QA_FRESH_RESET_FAILED.format(failures=f"• {type(exc).__name__}"))
        await callback.answer()
        return
    if not report.applied:
        await callback.message.answer(
            texts.QA_FRESH_RESET_FAILED.format(failures="\n".join(f"• {f}" for f in report.guard_failures)),
        )
        await callback.answer()
        return
    await state.clear()
    post = report.post_state
    await callback.message.answer(texts.QA_FRESH_RESET_DONE.format(
        onboarding=str(post["onboarding"]).lower(), plans=post["plans"], sessions=post["sessions"],
        coins=post["coins"], entitlement=post["entitlement"],
    ))
    await callback.answer()


# --- Диагностический платёж Robokassa на 1₽ (Часть 11) --------------------------
# Та же ссылка на оплату и тот же путь подтверждения (RobokassaService.
# sync_pending_payments — воркер, опрос OpStateExt), что и у обычной
# подписки (см. subscription.py::handle_pay_robokassa), только на 1₽
# вместо SUBSCRIPTION_PRICE_RUB — проверить весь путь вживую (создание
# ссылки → реальная оплата → подтверждение → продление подписки), не
# тратя 990₽ на каждую проверку. Всегда над собственным аккаунтом
# вызвавшего, как и "🧪 Полный сброс" выше — не отдельный целевой
# пользователь.


@router.callback_query(F.data == "admin_test_payment")
async def handle_admin_test_payment(callback: CallbackQuery, session: AsyncSession) -> None:
    if not _is_admin(callback.from_user.id):
        await callback.answer(texts.ADMIN_ACCESS_DENIED, show_alert=True)
        return
    # This legacy diagnostic creates a real order and grants a subscription.
    # An old inline keyboard must not bypass the pilot or a sales pause.
    if settings.paid_course_enabled:
        await callback.answer(texts.LEGACY_SALES_PAUSED, show_alert=True)
        return
    if not _robokassa_available():
        await callback.answer(texts.ADMIN_TEST_PAYMENT_UNAVAILABLE, show_alert=True)
        return

    user = await UserRepository(session).get_by_telegram_id(callback.from_user.id)
    if user is None or user.paid_course:
        await callback.answer(texts.LEGACY_SALES_PAUSED, show_alert=True)
        return
    client = RobokassaClient(
        merchant_login=settings.robokassa_merchant_login,
        password_1=settings.robokassa_password_1,
        password_2=settings.robokassa_password_2,
    )
    robokassa = RobokassaService(session, client)
    link = await robokassa.create_payment_link(
        user.id, amount_rub=ADMIN_TEST_PAYMENT_AMOUNT_RUB, description=texts.ADMIN_TEST_PAYMENT_DESCRIPTION,
    )

    await callback.message.answer(texts.PAYMENT_LINK_SENT, reply_markup=payment_link_keyboard(link))
    await callback.answer()


# --- Еженедельный дайджест новостей продукта (Часть 12) --------------------------
# waiting_for_weekly_digest_text выставляется не отсюда, а программно из
# app/workers/weekly_digest.py в момент отправки напоминания — этот
# хендлер только принимает ОТВЕТ на него. Дедлайн (WEEKLY_DIGEST_REPLY_
# DEADLINE_HOURS) хранится в domain, не в воркере, именно чтобы можно было
# читать его отсюда без обратной зависимости bot -> workers.


@router.message(AdminStates.waiting_for_weekly_digest_text)
async def handle_weekly_digest_reply(
    message: Message, state: FSMContext, session: AsyncSession, album: list[Message] | None = None,
) -> None:
    data = await state.get_data()
    sent_at = datetime.fromisoformat(data["weekly_digest_reminder_sent_at"])
    deadline = sent_at + timedelta(hours=WEEKLY_DIGEST_REPLY_DEADLINE_HOURS)
    now = datetime.now(UTC)

    await state.clear()

    if now > deadline:
        await message.answer(texts.ADMIN_WEEKLY_DIGEST_EXPIRED.format(expires_at=deadline.strftime("%d.%m %H:%M")))
        return

    # _broadcast_to_all_users — дайджест охватывает и не прошедших онбординг
    # (issue #84), цель — вернуть тех, кто начал, но не закончил анкету.
    # Ручная "📢 Рассылка всем" устроена иначе (предпросмотр + подтверждение,
    # копирование исходных сообщений), см. handle_admin_broadcast_send.
    sent, total = await _broadcast_to_all_users(message.bot, session, message, album=album)
    # Только при реальной рассылке — просроченный ответ (ветка above) сюда
    # не доходит, иначе last_digest_sent_at сдвигался бы неделя за неделей
    # без единой настоящей отправки пользователям. text — из того же
    # источника, что и сама рассылка (_broadcast_source_text/_album_caption):
    # у дайджеста с картинкой message.text был бы None, а колонка text NOT NULL.
    text = (_album_caption(album) if album else _broadcast_source_text(message)) or ""
    await WeeklyDigestRepository(session).record(sent_at=now, text=text, recipients_count=sent)
    await message.answer(texts.ADMIN_BROADCAST_DONE.format(sent=sent, total=total))
    await message.answer(texts.ADMIN_MENU_HEADER, reply_markup=admin_menu_keyboard(settings.admin_sheet_url))
