import asyncio
from datetime import UTC, datetime, timedelta
from importlib import import_module

from aiogram import F, Router
from aiogram.types import BufferedInputFile, CallbackQuery
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import texts
from app.bot.formatting import (
    format_all_cycles_analytics,
    format_progress_report,
    format_recommendations,
)
from app.bot.handlers.subscription import send_premium_feature_paywall
from app.bot.keyboards import progress_section_keyboard
from app.db.repositories.baselines import BaselineRepository
from app.db.repositories.users import UserRepository
from app.db.repositories.workout_sets import WorkoutSetRepository
from app.db.repositories.workouts import WorkoutRepository
from app.domain.reports import (
    all_cycles_analytics,
    current_equipment_progress,
    epley_progress,
    weekly_summary,
)
from app.services.program_access import ProgramAccessService

router = Router()


@router.callback_query(F.data == "show_progress_report")
async def handle_show_progress_report(callback: CallbackQuery, session: AsyncSession) -> None:
    """"По запросу — раздел «Прогресс»" (Часть 5 респека) — те же данные,
    что в еженедельной рассылке (app/workers/weekly_report.py), плюс
    динамика на текущем снаряде, доступные в любой момент по кнопке."""
    users = UserRepository(session)
    user = await users.get_by_telegram_id(callback.from_user.id)

    workouts = WorkoutRepository(session)
    records = await workouts.list_records_for_user(user.id)
    if not records:
        await callback.message.answer(texts.HISTORY_EMPTY, reply_markup=progress_section_keyboard())
        await callback.answer()
        return

    # Недельная сводка скоупится по текущему (или только что закрытому)
    # циклу — та же логика, что и в app/workers/weekly_report.py (Часть 8
    # респека). current_equipment_progress намеренно остаётся на полной
    # истории — это динамика "на одном и том же снаряде", а не "за цикл".
    all_sets = await WorkoutSetRepository(session).list_for_user(user.id)
    current_set_records = await workouts.list_records_for_set(all_sets[-1].id)

    now = datetime.now(UTC)
    week_ago = now - timedelta(days=7)
    two_weeks_ago = now - timedelta(days=14)
    this_week = [r for r in current_set_records if r.performed_at >= week_ago]
    previous_week = [r for r in current_set_records if two_weeks_ago <= r.performed_at < week_ago]
    previous_week_volume = sum(r.block_a.log.volume + r.block_b.log.volume for r in previous_week)

    summary = weekly_summary(this_week, previous_week_volume)
    progress_a = current_equipment_progress(records, "a")
    progress_b = current_equipment_progress(records, "b")
    epley = epley_progress(records, user.weight_kg)

    report = format_progress_report(summary, progress_a, progress_b, epley)
    report += format_recommendations(records, now.date())

    await callback.message.answer(report, reply_markup=progress_section_keyboard())
    await callback.answer()


@router.callback_query(F.data == "show_all_cycles_analytics")
async def handle_show_all_cycles_analytics(callback: CallbackQuery, session: AsyncSession) -> None:
    users = UserRepository(session)
    user = await users.get_by_telegram_id(callback.from_user.id)

    workouts = WorkoutRepository(session)
    records = await workouts.list_records_for_user(user.id)
    if not records:
        await callback.message.answer(texts.ALL_CYCLES_EMPTY, reply_markup=progress_section_keyboard())
        await callback.answer()
        return

    analytics = all_cycles_analytics(records)
    await callback.message.answer(format_all_cycles_analytics(analytics), reply_markup=progress_section_keyboard())
    await callback.answer()


@router.callback_query(F.data == "export_xlsx")
async def handle_export_xlsx(callback: CallbackQuery, session: AsyncSession) -> None:
    users = UserRepository(session)
    user = await users.get_by_telegram_id(callback.from_user.id)
    # Решение владельца 2026-10-17 (уточнение): экспорт истории — по подписке (кнопка видна; просмотр — бесплатно).
    if not ProgramAccessService.premium_feature_allowed(user, now=datetime.now(UTC)):
        await send_premium_feature_paywall(callback.message, texts.PREMIUM_FEATURE_EXPORT, user, session)
        await callback.answer()
        return

    workouts = WorkoutRepository(session)
    records = await workouts.list_records_for_user(user.id)
    baselines = await BaselineRepository(session).list_for_user(user.id)
    all_sets = await WorkoutSetRepository(session).list_for_user(user.id)
    set_numbers = {workout_set.id: workout_set.set_number for workout_set in all_sets}

    # Keep the first import off the event loop, and the ORM records on it.
    export = await asyncio.to_thread(import_module, "app.services.export")
    buffer = export.build_export_workbook(records, baselines, set_numbers)
    filename = f"pullup-trainer-{datetime.now(UTC):%Y-%m-%d}.xlsx"
    await callback.message.answer_document(
        BufferedInputFile(buffer.read(), filename=filename), caption=texts.EXPORT_READY,
    )
    await callback.answer()
