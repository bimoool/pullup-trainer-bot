import asyncio
import math
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse
from init_data_py import InitData
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets import OFERTA_PDF_PATH
from app.bot import texts
from app.bot.formatting import (
    GENDER_LABELS,
    calculate_age,
    format_block_result,
    format_elective_result,
    format_equipment_label,
    format_subscription_status,
)
from app.bot.timezones import TIMEZONE_DISPLAY_LABELS, format_timezone_label, resolve_timezone
from app.config import settings
from app.db.models import ActiveTimerType, BlockType, BodyMetric, Gender, SubscriptionStatus, User
from app.db.repositories.achievements import AchievementRepository
from app.db.repositories.active_timers import ActiveTimerRepository
from app.db.repositories.baselines import BaselineRepository
from app.db.repositories.body_metrics import BodyMetricRepository, LastBodyMetricError
from app.db.repositories.elective_workouts import ElectiveWorkoutRepository
from app.db.repositories.equipment_items import EquipmentItemRepository
from app.db.repositories.grants import GrantRepository
from app.db.repositories.leaderboard import LeaderboardRepository
from app.db.repositories.training_sessions import TrainingSessionRepository
from app.db.repositories.users import UserRepository
from app.db.repositories.workout_drafts import WorkoutDraftRepository
from app.db.repositories.workout_sets import WorkoutSetRepository
from app.db.repositories.workouts import NextBlockState, WorkoutRepository
from app.domain.achievements import ACHIEVEMENT_LABELS, AchievementCode, consecutive_streak_length
from app.domain.anomalies import AnomalyFlags, detect_anomalies
from app.domain.constants import (
    COURSE_PRICE_XTR,
    DEFAULT_BIG_BREAK_SECONDS,
    DEFAULT_REST_SECONDS_BLOCK_A,
    DEFAULT_REST_SECONDS_BLOCK_B,
    DEFAULT_TIMER_SOUND_VOLUME_PERCENT,
    STRENGTH_BLOCK,
    SUBSCRIPTION_DAYS,
    SUBSCRIPTION_PRICE_RUB,
    TRIAL_DAYS,
    VOLUME_BLOCK,
    EquipmentType,
    VolumeGrowthReason,
    to_signed_load,
)
from app.domain.electives import (
    ELECTIVE_MAX_PER_WEEK,
    ELECTIVE_WEEK_WINDOW_DAYS,
    MAX_REPS_LADDER_SETS,
    THREE_MINUTES_MAX_INTERVALS,
    W_LADDER,
    ElectiveType,
    available_elective_types,
    is_elective_allowed,
    volume_target_goal,
)
from app.domain.gto import calculate_gto_status
from app.domain.leaderboard import AGE_BUCKETS, LEADERBOARD_TOP_LIMIT, LeaderboardMetric
from app.domain.progression import (
    initial_volume_target,
    rollback_target,
    suggest_starting_equipment,
)
from app.domain.reports import (
    EpleyProgress,
    EquipmentProgress,
    all_cycles_analytics,
    current_equipment_progress,
    epley_progress,
    weekly_summary,
)
from app.domain.rules import TrainingReadiness, check_training_readiness
from app.domain.session import BlockAssignment, BlockLog
from app.domain.training_session_v2 import SessionOrigin
from app.domain.wsf import WsfRankThreshold, calculate_wsf_status
from app.services.course_continuity import has_active_v56_plan
from app.services.course_pass import CoursePassService
from app.services.elective_log import ElectiveLogService, ElectiveUnavailable
from app.services.grants import GrantService
from app.services.onboarding import OnboardingService
from app.services.plan_spacing import MainSpacingService, gap_readiness
from app.services.program_access import ProgramAccessService, SubscriptionRequiredError
from app.services.robokassa import RobokassaClient, RobokassaService
from app.services.sales import payment_pending, purchase_start
from app.services.stars import StarsService
from app.services.subscription import SubscriptionService
from app.services.workout_deletion import delete_cascade_workout, delete_noncascade_workout
from app.services.workout_log import (
    WorkoutLogService,
    ensure_active_workout_set,
    is_history_editable,
)
from app.web.auth import get_validated_init_data
from app.web.db import get_session
from app.web.routes_v2 import _require_premium_feature, _subscription_required
from app.web.schemas import (
    AchievementItem,
    AnalyticsResponse,
    AnomalyFlagsResponse,
    BackdateSubmitRequest,
    BandHelpResponse,
    BandItemCreateRequest,
    BandItemInfo,
    BandItemListResponse,
    BandItemUpdateRequest,
    BodyMetricCreateRequest,
    BodyMetricEntry,
    BodyMetricHistoryResponse,
    BodyMetricUpdateRequest,
    CycleVolumeResponse,
    DashboardResponse,
    DisplayPreferencesResponse,
    DisplayPreferencesUpdateRequest,
    ElectivePlanResponse,
    ElectiveSubmitRequest,
    ElectiveSubmitResponse,
    ElectiveTypeInfo,
    EpleyProgressResponse,
    EquipmentInfo,
    EquipmentProgressResponse,
    FreeWorkoutPlanResponse,
    FreeWorkoutSubmitRequest,
    FreeWorkoutSubmitResponse,
    GtoResponse,
    HelloResponse,
    HistoryBlockDetail,
    HistoryDeleteResponse,
    HistoryEditDetailResponse,
    HistoryEditRequest,
    HistoryEntryResponse,
    HistoryResponse,
    LeaderboardDisplayNameResponse,
    LeaderboardDisplayNameUpdateRequest,
    LeaderboardEntryResponse,
    LeaderboardResponse,
    OnboardingBaselineRequest,
    OnboardingBaselineResponse,
    OnboardingQuestionnaireRequest,
    OnboardingQuestionnaireResponse,
    PaymentLinkResponse,
    ProfileResponse,
    ProfileUpdateRequest,
    ProgressPointResponse,
    ProgressResponse,
    SubscriptionResponse,
    TimerPreferencesResponse,
    TimerPreferencesUpdateRequest,
    TimerStartRequest,
    TimerStatusResponse,
    TimezoneOption,
    TimezoneOptionsResponse,
    WarmupResponse,
    WeeklySummaryResponse,
    WorkoutDraftRequest,
    WorkoutDraftResponse,
    WorkoutPlanResponse,
    WorkoutSubmitRequest,
    WorkoutSubmitResponse,
    WsfResponse,
    WsfThresholdItem,
)

router = APIRouter(prefix="/api")


def _course_fields(user: User | None, telegram_id: int) -> dict:
    paid_course = user.paid_course if user else settings.course_registration_enabled(telegram_id)
    if not paid_course:
        return {}
    deadline = user.activation_deadline_at if user else None
    username = settings.bot_username.strip().lstrip("@")
    return {
        "paid_course": True,
        "price_stars": (
            None if user and (user.course_cohort == "retained" or (
                user.return_offer_at and CoursePassService.has_access_or_reserved(user, now=datetime.now(UTC))
            )) else COURSE_PRICE_XTR
        ),
        "activation_deadline_at": deadline if deadline and deadline > datetime.now(UTC) else None,
        "bot_url": f"https://t.me/{username}" if username else None,
    }


@router.get("/hello", response_model=HelloResponse, response_model_exclude_unset=True)
async def hello(
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> HelloResponse:
    """Единственный эндпойнт Этапа 0 — не содержательная фича, а
    доказательство, что вся цепочка работает целиком: initData (Telegram)
    → HTTPS → FastAPI → validate (app/web/auth.py) → те же
    repositories/domain, что использует бот (app/bot/handlers/workout.py:
    handle_start_workout — тот же check_training_readiness на тех же
    данных, не дублированная копия правила).

    name — из initData.user (Telegram уже подтвердил личность подписью),
    не из БД: у ещё не онбордившегося пользователя в users вообще нет
    строки, а поздороваться нужно в любом случае.

    onboarding_step (issue #124, PR 2) — четыре состояния вместо булева
    is_onboarded (тот молча приравнивал "есть строка User" к "онбординг
    пройден", хотя анкета могла быть не завершена): "not_registered" —
    строки User ещё нет вообще (POST /api/onboarding/baseline создаёт её
    сама при необходимости — Mini App не полагается на /start бота);
    "baseline" — User есть, замера ещё не было; "questionnaire" — замер
    есть, анкета не завершена (onboarding_completed_at ещё None); "done" —
    обычный путь ниже, как раньше is_onboarded=True."""
    telegram_id = init_data.user.id
    name = init_data.user.first_name
    is_admin = settings.is_admin(telegram_id)

    user = await UserRepository(session).get_by_telegram_id(telegram_id)
    course = _course_fields(user, init_data.user.id)
    if course:
        now = datetime.now(UTC)
        course["course_access"] = (
            user is not None and user.onboarding_completed_at is not None
            and SubscriptionService.is_entitled(user, now=now)
        )
        course["purchase_required"] = user is None or (
            user.onboarding_completed_at is None and not CoursePassService.has_access_or_reserved(user, now=now)
        )
    elif settings.paid_course_enabled:
        course["legacy_sales_paused"] = True
    if user is None:
        return HelloResponse(
            name=name, onboarding_step="not_registered", readiness_status=None, days_since_last_workout=None,
            is_admin=is_admin, **course,
        )

    if user.onboarding_completed_at is None:
        baseline = await BaselineRepository(session).get_latest_for_user(user.id)
        step = "questionnaire" if baseline is not None else "baseline"
        return HelloResponse(
            name=name, onboarding_step=step, readiness_status=None, days_since_last_workout=None,
            is_admin=is_admin, **course,
        )

    spacing = await MainSpacingService(session).status(user, now=datetime.now(UTC))
    readiness = gap_readiness(spacing)
    if readiness is None:
        return HelloResponse(
            name=name, onboarding_step="done", readiness_status=None, days_since_last_workout=None,
            is_admin=is_admin, **course,
        )

    return HelloResponse(
        name=name, onboarding_step="done",
        readiness_status=readiness.status.value,
        days_since_last_workout=readiness.days_since_last_workout,
        is_admin=is_admin, **course,
    )


@router.get("/dashboard", response_model=DashboardResponse)
async def get_dashboard(
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> DashboardResponse:
    """Стартовый экран Mini App (issue #175) — App.tsx открывает этот
    экран первым вместо WorkoutScreen (см. docs/architecture-multicourse.md
    §3 "Dashboard", .claude/skills/product-reference/SKILL.md, референс —
    Crimpd: домашний экран не открытая тренировка).

    status переиспользует ровно _resolve_plan_context, тот же путь, что
    GET /api/workout/plan — один источник правды о готовности к тренировке,
    не вторая копия правил. onboarding_incomplete здесь тоже недостижим в
    норме (App.tsx рендерит OnboardingScreen раньше, см. onboarding_step),
    защита на сервере — по той же причине, что и в _resolve_plan_context."""
    telegram_id = init_data.user.id
    now = datetime.now(UTC)
    context = await _resolve_plan_context(session, telegram_id, now=now)

    user = await UserRepository(session).get_by_telegram_id(telegram_id)
    if user is None:
        return DashboardResponse(status=context.status)

    history = await TrainingSessionRepository(session).dashboard_workout_times(user.id)
    timezone = resolve_timezone(user.timezone)
    streak = consecutive_streak_length([moment.astimezone(timezone).date() for moment in history])
    # Та же точка отсчёта, что у перерыва/отдыха (legacy + нативные сессии), не только legacy-таблица.
    spacing = await MainSpacingService(session).status(user, now=now)
    days_since_last_workout = (
        (spacing.today - spacing.last_start_date).days if spacing.last_start_date is not None else None
    )

    return DashboardResponse(
        status=context.status,
        available_from=context.available_from,
        workouts_count=len(history),
        streak=streak,
        days_since_last_workout=days_since_last_workout,
        is_first_workout=context.is_first_workout,
    )


@router.post("/onboarding/baseline", response_model=OnboardingBaselineResponse)
async def submit_onboarding_baseline(
    body: OnboardingBaselineRequest,
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> OnboardingBaselineResponse:
    """Замер (issue #124, PR 2) — тот же OnboardingService.record_baseline_and_start,
    что handle_baseline_confirm бота вызывает по нажатию "Да" (app/bot/handlers/
    onboarding.py): один сет + первая ачивка "Первый замер", без дублирования
    логики. Подтверждение "точно ли N" (waiting_for_baseline_confirm бота) —
    сделано чисто на фронтенде (ввёл → показали число → "Да"/"Ввести заново"):
    в БД ничего не попадает, пока фронтенд не вызовет этот эндпойнт, тот же
    эффект, что и у pending_baseline_reps, который в боте живёт только в FSM.

    Создаёт User сам, если строки ещё нет (onboarding_step="not_registered")
    — в отличие от бота, где User заводит /start (app/bot/handlers/start.py),
    Mini App может быть открыта через Menu Button без единого сообщения боту
    вообще, так что рассчитывать на то, что строка уже существует, нельзя.
    Повторное подтверждение начального замера платного курса возвращает
    уже сохранённое число и сохраняет исходный срок подписки."""
    telegram_id = init_data.user.id
    users = UserRepository(session)
    user = await users.get_or_register(telegram_id)

    try:
        baseline, _, _ = await OnboardingService(session).record_baseline_and_start(
            user_id=user.id, performed_at=datetime.now(UTC), reps=body.reps,
        )
    except SubscriptionRequiredError:
        raise _subscription_required(user) from None

    if baseline.reps == 0:
        motivation_message = texts.MOTIVATION_AFTER_BASELINE_ZERO
    elif baseline.reps <= 11:
        motivation_message = texts.MOTIVATION_AFTER_BASELINE_LOW
    else:
        motivation_message = texts.MOTIVATION_AFTER_BASELINE_HIGH.format(reps=baseline.reps)

    return OnboardingBaselineResponse(reps=baseline.reps, motivation_message=motivation_message)


@router.post("/onboarding/questionnaire", response_model=OnboardingQuestionnaireResponse)
async def submit_onboarding_questionnaire(
    body: OnboardingQuestionnaireRequest,
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> OnboardingQuestionnaireResponse:
    """Complete minimal onboarding through the same service as the bot.

    Timezone is explicit; gender and birth date are voluntary. Old weight/height
    fields are not persisted even when an older client submits them. Omitting
    optional fields preserves existing profile/history. The paid cohort receives no automatic trial.
    """
    users = UserRepository(session)
    user = await users.get_by_telegram_id(init_data.user.id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Baseline not recorded yet")

    now = datetime.now(UTC)
    try:
        await OnboardingService(session).complete_questionnaire_and_start_trial(
            user_id=user.id,
            gender=Gender(body.gender) if body.gender is not None else None,
            birth_date=body.birth_date,
            timezone=body.timezone,
            now=now,
        )
    except SubscriptionRequiredError:
        raise _subscription_required(user) from None
    return OnboardingQuestionnaireResponse(trial_days=0 if user.paid_course else TRIAL_DAYS)


# --- Резины (issue #124, PR 3) -----------------------------------------------------


@router.get("/equipment/band-items", response_model=BandItemListResponse)
async def list_band_items(
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> BandItemListResponse:
    """Личный список резин вне контекста конкретного плана тренировки —
    GET /api/workout/plan/GET /api/workout/backdate/plan/GET /api/free-workout/plan
    уже отдают band_items как часть своего ответа (тот же
    EquipmentItemRepository.list_for_user), но экрану заведения/выбора
    резины на первой тренировке (WorkoutScreen.tsx, issue #124, PR 3) нужен
    отдельный явный эндпойнт, не завязанный на план."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not onboarded")
    items = await EquipmentItemRepository(session).list_for_user(user.id)
    return BandItemListResponse(
        items=[BandItemInfo(id=item.id, name=item.name, resistance_kg=item.resistance_kg) for item in items],
    )


@router.post("/equipment/band-items", response_model=BandItemInfo)
async def create_band_item(
    body: BandItemCreateRequest,
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> BandItemInfo:
    """Заведение новой резины (issue #124, PR 3) — тот же
    EquipmentItemRepository.create, что _create_band_item_and_advance/
    _create_standalone_band_item бота (app/bot/handlers/equipment.py) уже
    вызывают, не дублированная логика. Единственный кусок, которого не
    хватало, чтобы первая тренировка на резине проходила в Mini App целиком
    без захода в бота (issue #124, PR 2 уже довело снаряд/цель до
    status="ready", но не умело создать саму резину). PATCH/DELETE — issue
    #148, см. update_band_item/delete_band_item ниже."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not onboarded")
    item = await EquipmentItemRepository(session).create(
        user_id=user.id, name=body.name, resistance_kg=body.resistance_kg,
    )
    return BandItemInfo(id=item.id, name=item.name, resistance_kg=item.resistance_kg)


@router.patch("/equipment/band-items/{item_id}", response_model=BandItemInfo)
async def update_band_item(
    item_id: int,
    body: BandItemUpdateRequest,
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> BandItemInfo:
    """Переименование резины (issue #148) — правит только name на самой
    EquipmentItem. Уже записанные тренировки/факультативы не меняются
    задним числом: они хранят собственный снапшот названия
    (Block.equipment_item_name/ElectiveWorkout.equipment_item_name),
    зафиксированный на момент записи, а не текущее item.name."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not onboarded")
    item = await EquipmentItemRepository(session).rename(
        item_id=item_id, user_id=user.id, name=body.name,
    )
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Band item not found")
    return BandItemInfo(id=item.id, name=item.name, resistance_kg=item.resistance_kg)


@router.delete("/equipment/band-items/{item_id}", response_model=BandItemInfo)
async def delete_band_item(
    item_id: int,
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> BandItemInfo:
    """Удаление резины (issue #148) — настоящий DELETE, не архивация (это
    личный справочник, не история тренировок). Разрешено безусловно, даже
    если резина сейчас унаследована как активный снаряд блока (последняя
    тренировка на ней) — решение согласовано в issue #148 (см. описание
    вариантов и итоговый выбор в PR): blocks.equipment_item_id/
    elective_workouts.equipment_item_id — ON DELETE SET NULL, история не
    ломается (equipment_item_name уже хранит название отдельно). Следующая
    тренировка на этом блоке просто увидит "снаряд band, резина не
    выбрана" — WorkoutScreen.tsx требует явный выбор/заведение резины в
    этом случае тем же полем, что и для первой тренировки на резине
    (item_id в equipment_a/b пуст), не отдельная ветка UI.

    Возвращает удалённую запись (не 204) — фронтенду проще убрать
    конкретный элемент из уже отрисованного списка по id, чем делать
    отдельный GET после DELETE."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not onboarded")
    repo = EquipmentItemRepository(session)
    item = await repo.get_by_id(item_id)
    if item is None or item.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Band item not found")
    snapshot = BandItemInfo(id=item.id, name=item.name, resistance_kg=item.resistance_kg)
    await repo.delete(item_id=item_id, user_id=user.id)
    return snapshot


@router.get("/profile", response_model=ProfileResponse)
async def get_profile(
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> ProfileResponse:
    """Вкладка "Профиль" Mini App (issue #45, часть 3) — сознательно узкий
    срез app.bot.handlers.menu.render_profile: тот же format_subscription_status
    (единый источник представления статуса, не веб-копия), без
    роста/веса/таймзоны/списка ачивок текстом — задел под навигацию,
    наполнить остальным можно по одному полю за раз позже (issue #45,
    план части 3), не всё сразу."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        return ProfileResponse(is_onboarded=False)
    # #300 (FD-11): кэш статуса не переводится в EXPIRED сам — пересчёт от subscription_expires_at перед показом.
    user = await SubscriptionService(session).refresh_status(user.id, now=datetime.now(UTC))

    achievements = await AchievementRepository(session).list_for_user(user.id)
    # Сводка Профиля = canonical_sessions (#308, A1) — то же множество, что календарь/список Журнала и
    # Аналитика: legacy Workout отдельно не прибавляются (каждая имеет нативную копию, MIGRATION §4),
    # замещённые (superseded) строки не считаются. Display-only: готовность/прогрессия по-прежнему по legacy.
    sessions_repo = TrainingSessionRepository(session)
    workouts_count = await sessions_repo.count_completed(user.id)
    latest_moment = await sessions_repo.latest_completed_performed_at(user.id)
    days_since_last_workout = (
        (datetime.now(UTC).date() - latest_moment.date()).days if latest_moment is not None else None
    )

    # Список ачивок с датами (issue #66, п.1) — тот же ACHIEVEMENT_LABELS,
    # что render_profile бота, list_for_user уже отдаёт по возрастанию
    # unlocked_at (см. AchievementRepository), тот же порядок, что в тексте
    # бота, здесь не пересортировывается.
    achievement_items = [
        AchievementItem(
            code=a.code,
            label=ACHIEVEMENT_LABELS.get(AchievementCode(a.code), a.code),
            unlocked_at=a.unlocked_at.date().isoformat(),
        )
        for a in achievements
    ]

    age = calculate_age(user.birth_date, datetime.now(UTC).date()) if user.birth_date is not None else None

    return ProfileResponse(
        is_onboarded=True,
        subscription_status_label=format_subscription_status(user),
        coins_balance=user.coins_balance,
        achievements_count=len(achievements),
        achievements=achievement_items,
        workouts_count=workouts_count,
        days_since_last_workout=days_since_last_workout,
        weight_kg=user.weight_kg,
        height_cm=user.height_cm,
        gender=user.gender.value if user.gender is not None else None,
        gender_label=GENDER_LABELS[user.gender] if user.gender is not None else None,
        birth_date=user.birth_date.isoformat() if user.birth_date is not None else None,
        age=age,
        timezone=user.timezone,
        timezone_label=format_timezone_label(user.timezone) if user.timezone else None,
    )


@router.put("/profile", response_model=ProfileResponse)
async def update_profile(
    body: ProfileUpdateRequest,
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> ProfileResponse:
    """Правка уже заполненных полей профиля (issue #125) — тот же
    UserRepository.update_profile, что app.bot.handlers.profile_edit
    вызывает по одному полю за раз и что OnboardingService.
    complete_questionnaire_and_start_trial вызывает при онбординге
    (единственный метод записи этих полей в проекте, не дублируется).
    Mini App шлёт все изменившиеся поля одним запросом (обычная веб-форма,
    не пошаговый FSM, как в боте) — update_profile уже поддерживает
    частичное обновление через None-параметры, ничего дополнительно
    адаптировать не нужно.

    После сохранения отдаёт тот же полный ProfileResponse, что и GET —
    фронтенду не нужен отдельный shape ответа, экран профиля обновляется
    тем же способом, что и при обычной загрузке."""
    users = UserRepository(session)
    user = await users.get_by_telegram_id(init_data.user.id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not onboarded")

    if body.height_cm is not None and body.height_cm != user.height_cm:
        raise HTTPException(status.HTTP_409_CONFLICT, "Новый сбор роста отключён; история сохранена")

    await users.update_profile(
        user.id,
        weight_kg=body.weight_kg,
        gender=Gender(body.gender) if body.gender is not None else None,
        birth_date=body.birth_date,
        timezone=body.timezone,
    )
    return await get_profile(init_data=init_data, session=session)


@router.get("/profile/timezone-options", response_model=TimezoneOptionsResponse)
async def get_timezone_options() -> TimezoneOptionsResponse:
    """Список часовых поясов для выбора в форме правки профиля (issue #125)
    — тот же TIMEZONE_DISPLAY_LABELS, что app.bot.timezones уже использует
    для отображения выбранного пояса в Профиле бота (format_timezone_label),
    здесь отдаётся целиком как список опций. Публичный, без initData: как и
    /api/oferta.pdf/ /api/faq/band-help, это статический справочный список,
    не персональные данные."""
    return TimezoneOptionsResponse(
        options=[TimezoneOption(value=value, label=label) for value, label in TIMEZONE_DISPLAY_LABELS.items()],
    )


@router.get("/gto", response_model=GtoResponse)
async def get_gto(
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> GtoResponse:
    """Разряд ГТО по подтягиванию (issue #71) — отдельная концепция от
    обычных ачивок (app.domain.gto, не AchievementRepository): статус
    пересчитывается на лету при каждом запросе из текущего пола/возраста
    (app.db.models.User) и лучшего max_reps за всю историю, ничего не
    пишется в БД (обратимый статус — снижение результата или смена
    возрастной ступени меняют его в обе стороны, см. докстринг домена).

    best_max_reps — тот же способ агрегации, что
    app.services.achievement_checks.unlock_history_achievements уже
    использует для MAX_REPS_PLUS_TEN: максимум по обоим блокам за всю
    историю, не только блок A."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        return GtoResponse(applicable=False, reason="not_onboarded")

    records = await WorkoutRepository(session).list_records_for_user(user.id)
    best_max_reps = (
        max(max(r.block_a.log.max_reps, r.block_b.log.max_reps) for r in records) if records else None
    )

    status_ = calculate_gto_status(
        gender=user.gender.value if user.gender is not None else None,
        birth_date=user.birth_date,
        best_max_reps=best_max_reps,
        today=datetime.now(UTC).date(),
    )
    return GtoResponse(
        applicable=status_.applicable,
        reason=status_.reason,
        age=status_.age,
        step_number=status_.step_number,
        rank=status_.rank.value if status_.rank is not None else None,
        best_max_reps=status_.best_max_reps,
        bronze_threshold=status_.bronze_threshold,
        silver_threshold=status_.silver_threshold,
        gold_threshold=status_.gold_threshold,
        next_rank=status_.next_rank.value if status_.next_rank is not None else None,
        reps_to_next_rank=status_.reps_to_next_rank,
    )


def _wsf_thresholds_response(thresholds: tuple[WsfRankThreshold, ...]) -> list[WsfThresholdItem]:
    return [WsfThresholdItem(rank=t.rank, reps=t.reps) for t in thresholds]


@router.get("/wsf", response_model=WsfResponse)
async def get_wsf(
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> WsfResponse:
    """Разряд WSF по многоповторным подтягиваниям с отягощением (issue #104)
    — вторая система оценки в профиле, РЯДОМ с ГТО (get_gto выше), не
    заменяющая её: в отличие от ГТО (только мужчины), здесь оценка одинакова
    для обоих полов (app.domain.wsf). Статус пересчитывается на лету при
    каждом запросе из текущего пола/веса/возраста (app.db.models.User) и
    лучшего РАЗРЯДА, достигнутого хоть раз за всю историю блока Б
    (app.domain.wsf.calculate_wsf_status сам проходит по records — в отличие
    от ГТО, здесь нельзя агрегировать одним числом заранее: у разных
    тренировок разная ступень отягощения, сравнивать напрямую можно только
    достигнутые разряды, не сырые повторения)."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        return WsfResponse(applicable=False, reason="not_onboarded")

    records = await WorkoutRepository(session).list_records_for_user(user.id)
    status_ = calculate_wsf_status(
        gender=user.gender.value if user.gender is not None else None,
        weight_kg=user.weight_kg,
        birth_date=user.birth_date,
        records=records,
        today=datetime.now(UTC).date(),
    )
    return WsfResponse(
        applicable=status_.applicable,
        reason=status_.reason,
        gender=status_.gender,
        weight_category=status_.weight_category,
        rank=status_.rank,
        best_reps=status_.best_reps,
        added_weight_step_kg=status_.added_weight_step_kg,
        actual_added_weight_kg=status_.actual_added_weight_kg,
        age_bonus_pct=status_.age_bonus_pct,
        next_rank=status_.next_rank,
        reps_to_next_rank=status_.reps_to_next_rank,
        thresholds=_wsf_thresholds_response(status_.thresholds),
    )


@dataclass
class _PlanContext:
    """Общий результат для GET /api/workout/plan и POST /api/workout/submit
    (issue #36, Этап 1) — оба эндпойнта должны видеть один и тот же статус
    для одного и того же пользователя в один и тот же момент, submit
    пересчитывает его заново, а не доверяет тому, что клиент прислал из
    предыдущего GET (см. docstring submit_workout).

    status="ready" — единственный случай, когда остальные поля заполнены.
    Любой другой статус — точная копия того, что определило бы ветку в
    handle_start_workout (app/bot/handlers/workout.py): too_early,
    gap_retest_required, equipment_setup_required — Mini App их не
    обрабатывает формой (сужение скоупа Этапа 1, см. issue #36), только
    gap_rollback и (issue #105) ежемесячный тест на максимум блока A
    остаются внутри "ready" (см. is_gap_rollback/is_deload_a)."""

    status: str
    user_id: int | None = None
    workout_set_id: int | None = None
    target_a: int | None = None
    target_b: int | None = None
    work_sets_a: int | None = None
    equipment_a_type: EquipmentType | None = None
    equipment_a_value: Decimal | None = None
    equipment_a_item_id: int | None = None
    equipment_b_type: EquipmentType | None = None
    equipment_b_value: Decimal | None = None
    equipment_b_item_id: int | None = None
    is_gap_rollback: bool = False
    work_sets_growth_reason: VolumeGrowthReason | None = None
    # Чётная ("тяжёлая") тренировка блока Б (issue #97) — тот же флаг, что
    # NextBlockState.is_heavy бота (app/bot/handlers/workout.py::_send_plan);
    # equipment_b_value ниже уже подставлен heavy_equipment_value вместо
    # обычного веса, когда is_heavy_b=True (см. _resolve_plan_context).
    is_heavy_b: bool = False
    # Ежемесячный тест на максимум блока на объём (issue #89, перенос формы
    # в Mini App — issue #105) — тот же флаг, что data["is_deload_a"] в FSM
    # бота. target_a остаётся None, когда True — текст теста (issue #105,
    # поправка продукта) больше не называет никакого ориентирующего числа
    # ни в боте, ни здесь.
    is_deload_a: bool = False
    # Первая тренировка после полного онбординга в Mini App (issue #124,
    # PR 2) — снаряд посчитан suggest_starting_equipment, не унаследован от
    # предыдущей тренировки (её ещё не было). equipment_a/b_value/item_id
    # всегда None в этом случае — конкретное значение (кг/резина) выбирается
    # на самой форме тренировки, тем же полем "фактический вес"/выбор резины,
    # что WorkoutSubmitRequest уже поддерживает для правки унаследованного
    # снаряда (issue #45/#48); полноценный UI выбора и заведения резины —
    # отдельно, PR 3.
    is_first_workout: bool = False
    # issue #304 (K1): при status="too_early" — ближайшая дата старта основной тренировки
    # (два полных дня отдыха, дата в поясе пользователя).
    available_from: date | None = None


async def _resolve_plan_context(
    session: AsyncSession, telegram_id: int, *, now: datetime,
) -> _PlanContext:
    """Тонкая обвязка вокруг того же пути, что handle_start_workout
    (app/bot/handlers/workout.py) проходит перед показом плана живой
    тренировки — те же репозитории/домен, тот же порядок проверок, не
    копия правил.

    Единственное реальное отличие от бота: needs_new_equipment (для
    любого блока) здесь тоже останавливает поток — Mini App Этапа 1 не
    переспрашивает снаряд (сужение скоупа, issue #36, согласовано в
    комментарии к issue), этот случай ведёт пользователя обратно в бота.
    Ежемесячный тест на максимум блока A (is_volume_deload_due) — с issue
    #105 больше НЕ останавливает поток, форма перенесена в Mini App тем же
    приёмом, что _begin_equipment_setup бота (app/bot/handlers/workout.py::
    handle_start_workout): блок A принудительно свой вес, needs_new_equipment
    блока A не проверяется вовсе. ensure_active_workout_set (app/services/
    workout_log.py, общая с ботом функция) вызывается только когда мы точно
    дошли до "ready" — не заводим лишний WorkoutSet ради статуса, который
    Mini App всё равно не покажет формой.

    Пустая история (issue #124, PR 2) — раньше всегда означала status=
    "first_workout" (форма недоступна, только бот). Теперь различается:
    анкета не пройдена (onboarding_completed_at is None) — "onboarding_incomplete"
    (в норме недостижимо, App.tsx перехватывает по onboarding_step раньше,
    чем дойти до этого экрана, но защита на сервере нужна на случай гонки —
    проверяется только тут, а не раньше проверки доступа выше, чтобы не
    менять порядок статусов для уже существующих сценариев); анкета
    пройдена — "ready" сразу, тот же расчёт снаряда/цели, что
    _advance_equipment_queue/handle_start_workout бота делают через
    suggest_starting_equipment/initial_volume_target (app/bot/handlers/
    equipment.py, app/bot/handlers/workout.py), просто без промежуточных
    шагов FSM — никакой инерции от предыдущей тренировки нет, needs_new_
    equipment проверять не на чем."""
    user = await UserRepository(session).get_by_telegram_id(telegram_id)
    if user is None:
        return _PlanContext(status="not_onboarded")

    # Прежним аккаунтам «Подтягивания» доступны бесплатно, новым нужен активированный курс.
    user = await SubscriptionService(session).refresh_status(user.id, now=now)
    if not ProgramAccessService.legacy_pullup_cascade_allowed(user, now=now):
        return _PlanContext(status="no_access")

    # issue #304 (K1, OD-2): отдых между стартами MAIN — единый серверный источник для всех путей
    # (два полных дня отдыха: Пн → Чт), по legacy- И v2-истории (основная тренировка, сделанная в
    # Mini App v2, тоже запрещает legacy-старт раньше срока). Админ — обход, как раньше.
    spacing = await MainSpacingService(session).status(user, now=now)
    if spacing.too_early and not settings.is_admin(telegram_id):
        return _PlanContext(status="too_early", available_from=spacing.available_from)

    workouts = WorkoutRepository(session)
    history = await workouts.list_for_user(user.id)
    if not history:
        if user.onboarding_completed_at is None:
            return _PlanContext(status="onboarding_incomplete")

        # Keep the original progression separate. Never create its first WorkoutSet
        # or accept a stale form when the user has already chosen the V5.6 plan.
        if await has_active_v56_plan(session, user.id):
            return _PlanContext(status="continue_in_plan")

        baseline = await BaselineRepository(session).get_latest_for_user(user.id)
        baseline_reps = baseline.reps if baseline is not None else 0
        equipment_a_type, equipment_b_type = suggest_starting_equipment(baseline_reps)

        active_set = await ensure_active_workout_set(session, user.id)
        if active_set is None:
            return _PlanContext(status="no_active_set")

        return _PlanContext(
            status="ready",
            user_id=user.id,
            workout_set_id=active_set.id,
            target_a=initial_volume_target(baseline_reps),
            target_b=STRENGTH_BLOCK.base_target,
            work_sets_a=VOLUME_BLOCK.work_sets,
            equipment_a_type=equipment_a_type,
            equipment_b_type=equipment_b_type,
            is_first_workout=True,
        )

    is_admin = settings.is_admin(telegram_id)
    readiness = gap_readiness(spacing) or check_training_readiness(history[-1].performed_at.date(), now.date())
    if readiness.status == TrainingReadiness.GAP_RETEST_REQUIRED:
        return _PlanContext(status="gap_retest_required")

    is_deload_a = await workouts.is_volume_deload_due(user.id, now=now)

    target_a_state, target_b_state = await workouts.resolve_next_targets(
        user.id, bypass_transition_wait=is_admin,
    )
    # Тест на максимум (issue #89, форма в Mini App — issue #105) — блок A
    # принудительно свой вес, без переспроса (тот же приём, что
    # target_a_state_for_setup в handle_start_workout бота): needs_new_
    # equipment блока A никогда не блокирует поток на день теста, target
    # оставлен равным текущей цели блока A просто чтобы не заводить
    # бессмысленное число в NextBlockState — наружу (target_a ниже) он не
    # попадает вовсе, текст теста не называет никакого числа.
    if is_deload_a:
        target_a_state = NextBlockState(
            target=target_a_state.target, volume=0, equipment_type=EquipmentType.BODYWEIGHT,
            equipment_value=None, equipment_item_id=None, needs_new_equipment=False, work_sets=1,
        )
    if target_a_state.needs_new_equipment or target_b_state.needs_new_equipment:
        return _PlanContext(status="equipment_setup_required")

    active_set = await ensure_active_workout_set(session, user.id)
    if active_set is None:
        return _PlanContext(status="no_active_set")

    # Гэп-откат блока A не применяется на день теста (та же логика, что
    # app/bot/handlers/workout.py::handle_start_workout: target_a_override
    # остаётся None, если is_deload_a) — цель блока A на тест-день всё
    # равно не показывается пользователю.
    is_gap_rollback = readiness.status == TrainingReadiness.GAP_ROLLBACK and not is_deload_a
    target_a = None if is_deload_a else (
        rollback_target(target_a_state.target) if is_gap_rollback else target_a_state.target
    )
    # Тяжёлая (чётная) тренировка блока Б (issue #97) — подсказка веса, не
    # обычный вес силового блока (тот же приём, что app/bot/handlers/
    # equipment.py::_begin_equipment_setup): is_heavy=True здесь гарантирует
    # needs_new_equipment=False (см. WorkoutRepository._resolve_next_state),
    # так что этот путь никогда не пересекается с equipment_setup_required
    # выше.
    equipment_b_value = (
        target_b_state.heavy_equipment_value if target_b_state.is_heavy else target_b_state.equipment_value
    )

    return _PlanContext(
        status="ready",
        user_id=user.id,
        workout_set_id=active_set.id,
        target_a=target_a,
        target_b=target_b_state.target,
        work_sets_a=target_a_state.work_sets,
        equipment_a_type=target_a_state.equipment_type,
        equipment_a_value=target_a_state.equipment_value,
        equipment_a_item_id=target_a_state.equipment_item_id,
        equipment_b_type=target_b_state.equipment_type,
        equipment_b_value=equipment_b_value,
        equipment_b_item_id=target_b_state.equipment_item_id,
        is_gap_rollback=is_gap_rollback,
        work_sets_growth_reason=target_a_state.work_sets_growth_reason,
        is_heavy_b=target_b_state.is_heavy,
        is_deload_a=is_deload_a,
    )


def _equipment_info(
    equipment_type: EquipmentType, equipment_value: Decimal | None, equipment_item_id: int | None,
) -> EquipmentInfo:
    return EquipmentInfo(
        type=equipment_type.value,
        value=equipment_value,
        item_id=equipment_item_id,
        label=format_equipment_label(equipment_type, equipment_value),
    )


@router.get("/workout/plan", response_model=WorkoutPlanResponse)
async def get_workout_plan(
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> WorkoutPlanResponse:
    """Экран плана Mini App (issue #36, Этап 1) — та же цель/снаряд, что
    видно в тексте бота (CURRENT_PLAN/WORKOUT_PLAN), тем же путём. Статус
    "ready" уже гарантирует активный WorkoutSet (см. _resolve_plan_context)
    — POST /api/workout/submit пересчитывает его заново на момент отправки,
    не переиспользует workout_set_id из этого ответа."""
    context = await _resolve_plan_context(session, init_data.user.id, now=datetime.now(UTC))
    if context.status != "ready":
        return WorkoutPlanResponse(status=context.status, available_from=context.available_from)

    band_items: list[BandItemInfo] = []
    if EquipmentType.BAND in (context.equipment_a_type, context.equipment_b_type):
        items = await EquipmentItemRepository(session).list_for_user(context.user_id)
        band_items = [
            BandItemInfo(id=item.id, name=item.name, resistance_kg=item.resistance_kg) for item in items
        ]

    return WorkoutPlanResponse(
        status="ready",
        workout_set_id=context.workout_set_id,
        target_a=context.target_a,
        target_b=context.target_b,
        work_sets_a=context.work_sets_a,
        work_sets_b=STRENGTH_BLOCK.work_sets,
        equipment_a=_equipment_info(
            context.equipment_a_type, context.equipment_a_value, context.equipment_a_item_id,
        ),
        equipment_b=_equipment_info(
            context.equipment_b_type, context.equipment_b_value, context.equipment_b_item_id,
        ),
        is_gap_rollback=context.is_gap_rollback,
        work_sets_growth_reason=(
            context.work_sets_growth_reason.value if context.work_sets_growth_reason is not None else None
        ),
        band_items=band_items,
        is_heavy_b=context.is_heavy_b,
        is_deload_a=context.is_deload_a,
        is_first_workout=context.is_first_workout,
    )


@router.post("/workout/submit", response_model=WorkoutSubmitResponse)
async def submit_workout(
    body: WorkoutSubmitRequest,
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> WorkoutSubmitResponse:
    """Записывает результаты через WorkoutLogService.record_workout — тот же
    сервис, что _finalize_workout бота (app/bot/handlers/workout.py) вызывает
    в конце живой тренировки, не отдельная реализация. Снаряд не
    переспрашивается: он взят из _resolve_plan_context (то же самое
    equipment_type/value/item_id, что унаследовала бы живая тренировка при
    needs_new_equipment=False, см. app/bot/handlers/equipment.py::
    _begin_equipment_setup) — статус "equipment_setup_required" уже отсеян
    контекстом раньше.

    Все проверки статуса повторяются заново на сервере (не доверяем
    клиенту цифры из предыдущего GET /plan — например, если тренировка уже
    записана параллельно из бота, статус здесь изменится сам). Аномалии
    (detect_anomalies — та же функция домена, что использует
    handle_block_a_result/handle_block_b_result бота) не блокируют запись
    жёстко: при первом заходе без confirm_anomalies=True возвращается
    anomaly_confirm_required и ничего не пишется в БД, повторный вызов с
    confirm_anomalies=True дописывает тренировку — тот же двухшаговый
    паттерн, что и anomaly_confirm_keyboard в боте."""
    now = datetime.now(UTC)
    context = await _resolve_plan_context(session, init_data.user.id, now=now)
    if context.status != "ready":
        return WorkoutSubmitResponse(status=context.status)

    block_a_reps = BlockLog(
        working_reps=tuple(body.block_a_working_reps), max_reps=body.block_a_max_reps,
    )
    block_b_reps = BlockLog(
        working_reps=tuple(body.block_b_working_reps), max_reps=body.block_b_max_reps,
    )

    workouts = WorkoutRepository(session)
    previous_avg_a = await workouts.get_previous_avg_working(context.user_id, BlockType.A)
    previous_avg_b = await workouts.get_previous_avg_working(context.user_id, BlockType.B)
    # Тест на максимум (issue #105) — структура ввода намеренно другая
    # (один подход без раскладки), сверять с ожидаемым числом рабочих
    # подходов/скачком нет смысла, тот же принцип, что у
    # handle_block_a_result бота (app/bot/handlers/workout.py).
    anomalies_a = AnomalyFlags() if context.is_deload_a else detect_anomalies(
        block_a_reps, previous_avg_working=previous_avg_a, expected_work_sets=context.work_sets_a,
    )
    anomalies_b = detect_anomalies(
        block_b_reps, previous_avg_working=previous_avg_b,
        expected_work_sets=STRENGTH_BLOCK.work_sets,
    )
    if not body.confirm_anomalies and (not anomalies_a.is_empty() or not anomalies_b.is_empty()):
        return WorkoutSubmitResponse(
            status="anomaly_confirm_required",
            anomalies_a=AnomalyFlagsResponse(**asdict(anomalies_a)),
            anomalies_b=AnomalyFlagsResponse(**asdict(anomalies_b)),
        )

    # Фактический вес (issue #45, часть 2) — та же правка "на месте", что
    # "✏️ Изменить вес/резину" в боте (app/bot/handlers/workout.py::
    # handle_change_block_equipment), только применяется тут, а не отдельным
    # шагом FSM до ввода повторений. Действует только для WEIGHT: снаряд
    # унаследован из _resolve_plan_context (needs_new_equipment=False уже
    # проверен там), а у BAND/BODYWEIGHT/AUSTRALIAN "вес" не имеет смысла —
    # тело/сопротивление резины клиент поправить не может, тот же принцип,
    # что у equipment.py (свободный ввод кг доступен только для WEIGHT).
    equipment_a_value = context.equipment_a_value
    if body.block_a_actual_weight is not None and context.equipment_a_type == EquipmentType.WEIGHT:
        equipment_a_value = body.block_a_actual_weight
    equipment_b_value = context.equipment_b_value
    if body.block_b_actual_weight is not None and context.equipment_b_type == EquipmentType.WEIGHT:
        equipment_b_value = body.block_b_actual_weight

    # Выбор резины (issue #48) — тот же принцип, что actual_weight выше,
    # только для BAND и item_id вместо числа (у BAND equipment_value не
    # заполняется, см. app/db/models.py::EquipmentItem). item должен
    # принадлежать вызывающему пользователю — id из чужого личного списка
    # не должен молча привязаться к этой тренировке.
    equipment_a_item_id = context.equipment_a_item_id
    equipment_b_item_id = context.equipment_b_item_id
    if body.block_a_actual_band_item_id is not None and context.equipment_a_type == EquipmentType.BAND:
        item = await EquipmentItemRepository(session).get_by_id(body.block_a_actual_band_item_id)
        if item is None or item.user_id != context.user_id:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid band item for block A")
        equipment_a_item_id = item.id
    if body.block_b_actual_band_item_id is not None and context.equipment_b_type == EquipmentType.BAND:
        item = await EquipmentItemRepository(session).get_by_id(body.block_b_actual_band_item_id)
        if item is None or item.user_id != context.user_id:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid band item for block B")
        equipment_b_item_id = item.id

    log_service = WorkoutLogService(session)
    workout = await log_service.record_workout(
        user_id=context.user_id,
        workout_set_id=context.workout_set_id,
        performed_at=now,
        block_a_reps=block_a_reps,
        block_b_reps=block_b_reps,
        block_a_equipment_type=context.equipment_a_type,
        block_a_equipment_value=equipment_a_value,
        block_b_equipment_type=context.equipment_b_type,
        block_b_equipment_value=equipment_b_value,
        block_a_equipment_item_id=equipment_a_item_id,
        block_b_equipment_item_id=equipment_b_item_id,
        # Первая тренировка (issue #124, PR 2) — context.target_a уже несёт
        # initial_volume_target ("замер минус 25%"), не флэт base_target,
        # который иначе досчитал бы record_workout сам (у него нет истории,
        # откуда взять реальный замер) — тот же override, что "target_a_override"
        # в data FSM бота для этого случая (app/bot/handlers/workout.py::
        # handle_start_workout). is_gap_rollback/is_first_workout взаимно
        # исключают друг друга (см. _resolve_plan_context).
        target_a_override=context.target_a if (context.is_gap_rollback or context.is_first_workout) else None,
        target_b_override=None,
        is_deload_a=context.is_deload_a,
        comment=body.comment,
    )

    block_a = next(b for b in workout.blocks if b.block_type == BlockType.A)
    block_b = next(b for b in workout.blocks if b.block_type == BlockType.B)

    # Черновик живой тренировки (issue #61), если был — удаляется здесь, в
    # той же обработке, что и запись blocks/workouts, а не отдельным
    # вызовом DELETE с клиента после успеха: сеть могла оборваться уже
    # после успешного submit, оставив черновик висеть и указывать на уже
    # записанную тренировку.
    await WorkoutDraftRepository(session).delete_for_user(context.user_id)

    return WorkoutSubmitResponse(
        status="ok",
        target_a=block_a.target_after,
        target_b=block_b.target_after,
        equipment_a=_equipment_info(
            block_a.equipment_type, block_a.equipment_value, block_a.equipment_item_id,
        ),
        equipment_b=_equipment_info(
            block_b.equipment_type, block_b.equipment_value, block_b.equipment_item_id,
        ),
        result_a=format_block_result(block_a.working_reps, block_a.max_reps, reported_volume=block_a.reported_volume),
        result_b=format_block_result(block_b.working_reps, block_b.max_reps, reported_volume=block_b.reported_volume),
        is_deload_a=block_a.is_deload,
    )


# --- Черновик тренировки в реальном времени (issue #61) ---------------------------------


def _draft_response(draft) -> WorkoutDraftResponse:
    if draft is None:
        return WorkoutDraftResponse(active=False)
    return WorkoutDraftResponse(
        active=True,
        step_index=draft.step_index,
        block_a_working_reps=draft.block_a_working_reps,
        block_a_max_reps=draft.block_a_max_reps,
        block_b_working_reps=draft.block_b_working_reps,
        block_b_max_reps=draft.block_b_max_reps,
        block_a_actual_weight=draft.block_a_actual_weight,
        block_b_actual_weight=draft.block_b_actual_weight,
        block_a_actual_band_item_id=draft.block_a_actual_band_item_id,
        block_b_actual_band_item_id=draft.block_b_actual_band_item_id,
        comment=draft.comment,
    )


@router.put("/workout/draft", response_model=WorkoutDraftResponse)
async def save_workout_draft(
    body: WorkoutDraftRequest,
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> WorkoutDraftResponse:
    """Сохраняет накопленный прогресс живой тренировки (issue #61) — по
    завершении каждого подхода (LiveWorkoutScreen.tsx), не только при
    финальной отправке через submit_workout выше. Апсертит целиком (тот же
    приём, что start_timer ниже) — клиент шлёт весь накопленный массив, а
    не один подход."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not onboarded")

    draft = await WorkoutDraftRepository(session).save(
        user_id=user.id,
        step_index=body.step_index,
        block_a_working_reps=body.block_a_working_reps,
        block_a_max_reps=body.block_a_max_reps,
        block_b_working_reps=body.block_b_working_reps,
        block_b_max_reps=body.block_b_max_reps,
        block_a_actual_weight=body.block_a_actual_weight,
        block_b_actual_weight=body.block_b_actual_weight,
        block_a_actual_band_item_id=body.block_a_actual_band_item_id,
        block_b_actual_band_item_id=body.block_b_actual_band_item_id,
        comment=body.comment,
    )
    return _draft_response(draft)


@router.get("/workout/draft", response_model=WorkoutDraftResponse)
async def get_workout_draft(
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> WorkoutDraftResponse:
    """Опрашивается при заходе на LiveWorkoutScreen вместе с планом (issue
    #61) — если есть незавершённый черновик, экран восстанавливается на
    том же шаге, а не начинается заново с "intro"."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        return WorkoutDraftResponse(active=False)
    draft = await WorkoutDraftRepository(session).get_for_user(user.id)
    return _draft_response(draft)


@router.delete("/workout/draft", response_model=WorkoutDraftResponse)
async def delete_workout_draft(
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> WorkoutDraftResponse:
    """Явная отмена тренировки ("Отмена" на LiveWorkoutScreen, issue #61) —
    идемпотентна, тот же принцип, что cancel_timer ниже."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is not None:
        await WorkoutDraftRepository(session).delete_for_user(user.id)
    return WorkoutDraftResponse(active=False)


@router.get("/history", response_model=HistoryResponse)
async def get_history(
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=20, ge=1, le=100),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> HistoryResponse:
    """Вкладка "История" Mini App (issue #50, волна 1) — те же факты, что
    печатает app.bot.handlers.history.handle_show_history (тот же
    WorkoutRepository.list_for_user, тот же format_block_result), только
    структурированные под карточки, а не единый текстовый блок бота.

    Пагинация — offset/limit-срез уже загруженного списка (тот же приём,
    что HISTORY_LIMIT-срез в handle_show_history), не отдельный SQL-запрос
    с LIMIT/OFFSET: list_for_user и так остаётся единственным источником
    истории пользователя во всём проекте (профиль/план/аномалии читают его
    же), заводить вторую версию с БД-пагинацией ради одного экрана — лишняя
    развилка без выигрыша при типичном объёме истории одного пользователя.
    Новейшие тренировки — первыми (естественный порядок для ленты).

    Журнал (#284) показывает ВСЕ legacy-карточки: старая схема — источник правды для перенесённой
    backfill-ом истории, а карточка — единственное представление с «Изменить»/«Удалить». Каждая карточка
    — представление нативной копии (origin = legacy_backfill, #308), которую Журнал v2 не дублирует
    (GET /api/v2/sessions?exclude_legacy_cards=true), а календарь/Профиль/Аналитика считают один раз. Параметр
    exclude_migrated (#282) удалён; неизвестные query-параметры FastAPI игнорирует, поэтому старые
    клиенты с `&exclude_migrated=true` продолжают работать и получают все записи."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        return HistoryResponse(items=[], has_more=False)

    history = await WorkoutRepository(session).list_for_user(user.id)
    # #308: карточка = представление КАНОНИЧЕСКОЙ копии. Если копию заместили (дубль нативной сессии,
    # сведение), карточку не показываем — иначе Журнал считал бы эту тренировку второй раз (A6).
    superseded = await TrainingSessionRepository(session).superseded_legacy_ids(user.id, SessionOrigin.LEGACY_BACKFILL)
    history = [w for w in history if w.id not in superseded]
    # «Следующая цель» (#285 L2) — только у самой свежей тренировки ВСЕЙ истории: id берётся до
    # фильтра по датам, иначе у новейшей карточки каждого месяца она показывалась бы как «текущая».
    latest_workout_id = history[-1].id if history else None
    # date_from/date_to (#256, Журнал по месяцам) — включительно, по той же дате,
    # что показывает карточка (performed_at.date()).
    # #308: день — ЛОКАЛЬНЫЙ день пользователя (timezone), тот же, что в календаре и в карточках Журнала v2:
    # одна тренировка не уезжает на соседний день из-за UTC (A1, J10).
    tz = resolve_timezone(user.timezone)
    if date_from is not None:
        history = [w for w in history if w.performed_at.astimezone(tz).date() >= date_from]
    if date_to is not None:
        history = [w for w in history if w.performed_at.astimezone(tz).date() <= date_to]
    newest_first = list(reversed(history))
    page = newest_first[offset : offset + limit]

    items = []
    for workout in page:
        block_a = next(b for b in workout.blocks if b.block_type == BlockType.A)
        block_b = next(b for b in workout.blocks if b.block_type == BlockType.B)
        is_latest = workout.id == latest_workout_id
        items.append(
            HistoryEntryResponse(
                workout_id=workout.id,
                performed_at=workout.performed_at.astimezone(tz).date().isoformat(),
                is_backdated=not workout.participates_in_cascade,
                is_deletable=True,
                comment=workout.comment,
                equipment_a=_equipment_info(
                    block_a.equipment_type, block_a.equipment_value, block_a.equipment_item_id,
                ),
                equipment_b=_equipment_info(
                    block_b.equipment_type, block_b.equipment_value, block_b.equipment_item_id,
                ),
                result_a=format_block_result(
                    block_a.working_reps, block_a.max_reps, reported_volume=block_a.reported_volume,
                ),
                result_b=format_block_result(
                    block_b.working_reps, block_b.max_reps, reported_volume=block_b.reported_volume,
                ),
                target_a=block_a.target_after if is_latest else None,
                target_b=block_b.target_after if is_latest else None,
            ),
        )
    return HistoryResponse(items=items, has_more=offset + limit < len(newest_first))


# strength (issue #82) больше не считает резину частью общей шкалы нагрузки
# (issue #110) — тот же принцип, что epley_progress уже применяет (issue
# #96): реальное сопротивление резины физически неизвестно (стёртая
# маркировка, растяжение), сравнивать его с кг отягощения нельзя ни в каком
# виде, даже со знаком минус. to_signed_load() как функция не тронута — она
# по-прежнему обслуживает резину для сравнений "легче/тяжелее" внутри
# прогрессии (recalculate_target), где обе стороны сравнения всегда один и
# тот же тип снаряда, не для этого графика.
_STRENGTH_ELIGIBLE_TYPES = (EquipmentType.WEIGHT, EquipmentType.BODYWEIGHT)


def _progress_value(block: BlockAssignment, metric: str, *, block_letter: str) -> Decimal | None:
    """Факт по выбранной метрике (issue #82) — см. докстринг
    ProgressPointResponse для смысла каждой ветки. strength скоуплена на
    блок Б (block_letter == "b") — для A возвращает None всегда, не
    придумывает число для метрики, которая для этого блока не определена."""
    if metric == "max_reps":
        return Decimal(block.log.best_set)
    if metric == "volume":
        return Decimal(block.log.volume)
    # metric == "strength"
    if block_letter != "b" or block.equipment_type not in _STRENGTH_ELIGIBLE_TYPES:
        return None
    return to_signed_load(block.equipment_type, block.equipment_value)


@router.get("/progress", response_model=ProgressResponse)
async def get_progress(
    metric: Literal["max_reps", "volume", "strength"] = Query(default="max_reps"),
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> ProgressResponse:
    """Данные для графика вкладки "Прогресс" (issue #82: переделано с плана
    на факт — см. история issue #50, волна 2, там строился по target_after).
    WorkoutRepository.list_records_for_user отдаёт те же доменные
    WorkoutRecord, что app.services.reports/app.domain.reports используют
    для отчётов бота — value_a/value_b читаются из уже записанного факта
    (BlockLog), не из плановой цели прогрессии."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        return ProgressResponse(metric=metric, points=[])

    records = await WorkoutRepository(session).list_records_for_user(user.id)
    points = [
        ProgressPointResponse(
            performed_at=record.performed_at.date().isoformat(),
            value_a=_progress_value(record.block_a, metric, block_letter="a"),
            value_b=_progress_value(record.block_b, metric, block_letter="b"),
            is_heavy_b=record.block_b.is_heavy,
            workout_set_id=record.workout_set_id,
        )
        for record in records
    ]
    return ProgressResponse(metric=metric, points=points)


def _equipment_progress_response(progress: EquipmentProgress | None) -> EquipmentProgressResponse | None:
    if progress is None:
        return None
    return EquipmentProgressResponse(
        equipment=_equipment_info(progress.equipment_type, progress.equipment_value, progress.equipment_item_id),
        first_volume=progress.first_volume,
        current_volume=progress.current_volume,
        change_pct=progress.change_pct,
    )


def _epley_progress_response(progress: EpleyProgress | None) -> EpleyProgressResponse | None:
    if progress is None:
        return None
    return EpleyProgressResponse(
        current_load_kg=progress.current_load_kg,
        change_pct_vs_previous=progress.change_pct_vs_previous,
        change_pct_vs_first=progress.change_pct_vs_first,
    )


@router.get("/analytics", response_model=AnalyticsResponse)
async def get_analytics(
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> AnalyticsResponse:
    """Аналитический блок вкладки "Прогресс" Mini App (issue #66, п.2) —
    те же вызовы app.domain.reports с теми же входными данными, что кнопки
    "📊 Прогресс"/"📈 Аналитика по всем циклам" бота
    (app/bot/handlers/reports.py::handle_show_progress_report/
    handle_show_all_cycles_analytics), только в JSON вместо готового
    текста — не отдельная копия вычислений. Недельная сводка скоупится по
    текущему (или только что закрытому) циклу, тем же способом, что и
    еженедельная рассылка (app/workers/weekly_report.py); прогресс на
    снаряде намеренно остаётся на полной истории — динамика "на одном и
    том же снаряде", а не "за цикл". epley_progress (issue #96) — тот же
    вызов app.domain.reports.epley_progress, что теперь добавляет строку в
    текст "📊 Прогресс" бота (app/bot/handlers/reports.py)."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        return AnalyticsResponse(has_data=False)

    workouts = WorkoutRepository(session)
    records = await workouts.list_records_for_user(user.id)
    if not records:
        return AnalyticsResponse(has_data=False)

    all_sets = await WorkoutSetRepository(session).list_for_user(user.id)
    current_set_records = await workouts.list_records_for_set(all_sets[-1].id)

    now = datetime.now(UTC)
    week_ago = now - timedelta(days=7)
    two_weeks_ago = now - timedelta(days=14)
    this_week = [r for r in current_set_records if r.performed_at >= week_ago]
    previous_week = [r for r in current_set_records if two_weeks_ago <= r.performed_at < week_ago]
    previous_week_volume = sum(r.block_a.log.volume + r.block_b.log.volume for r in previous_week)

    summary = weekly_summary(this_week, previous_week_volume)
    analytics = all_cycles_analytics(records)

    return AnalyticsResponse(
        has_data=True,
        weekly=WeeklySummaryResponse(**asdict(summary)),
        equipment_progress_a=_equipment_progress_response(current_equipment_progress(records, "a")),
        equipment_progress_b=_equipment_progress_response(current_equipment_progress(records, "b")),
        epley_progress=_epley_progress_response(epley_progress(records, user.weight_kg)),
        total_volume=analytics.total_volume,
        cycle_count=analytics.cycle_count,
        cycles=[CycleVolumeResponse(**asdict(c)) for c in analytics.cycles],
    )


@router.get("/subscription", response_model=SubscriptionResponse, response_model_exclude_unset=True)
async def get_subscription(
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> SubscriptionResponse:
    """Return only the prices and payment options applicable to this account."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)

    status_value = None
    status_label = None
    expires_at = None
    has_access = False
    if user is not None:
        # #300 (FD-11): статус для показа и has_access — от subscription_expires_at, не от залипшего кэша.
        user = await SubscriptionService(session).refresh_status(user.id, now=datetime.now(UTC))
        has_access = SubscriptionService.is_entitled(user, now=datetime.now(UTC))
        status_value = user.subscription_status.value
        status_label = format_subscription_status(user)
        if user.subscription_status in (SubscriptionStatus.TRIAL, SubscriptionStatus.ACTIVE):
            expires_at = (
                user.subscription_expires_at.date().isoformat()
                if user.subscription_expires_at is not None
                else None
            )

    course = _course_fields(user, init_data.user.id)
    if user and user.course_cohort == "retained":
        return SubscriptionResponse(
            paid_course=True, retained_access=True, can_purchase=False,
            is_onboarded=user.onboarding_completed_at is not None, status="active",
            status_label=status_label, expires_at=None, has_access=True, price_rub=None,
            price_stars=None, days=0, pricing_text_html=status_label, robokassa_available=False,
        )
    if not course and settings.paid_course_enabled:
        return SubscriptionResponse(
            is_onboarded=user is not None, status=status_value, status_label=status_label,
            expires_at=expires_at, has_access=has_access, price_rub=None, days=0,
            pricing_text_html=texts.LEGACY_SALES_PAUSED, robokassa_available=False,
        )
    pricing = texts.PRICING_TEXT
    if course:
        now = datetime.now(UTC)
        pricing = status_label or ""
        if user and settings.course_sales_allowed(user.telegram_id):
            course["sales_timezone"] = format_timezone_label(resolve_timezone(user.timezone).key)
            course["sales_messages_enabled"] = user.sales_consent_at is not None
        if user and await payment_pending(session, user.id, now=now):
            course.update(payment_pending=True, can_purchase=False, price_stars=None)
        else:
            course["can_purchase"] = settings.course_sales_allowed(init_data.user.id) and (
                user is None or StarsService.can_purchase(user, now=now)
            )
        if course["can_purchase"]:
            first_pass = user is None or await CoursePassService(session).is_first_pass(user, now=now)
            course["first_pass_eligible"] = first_pass
            course["can_apply_grant"] = bool(
                user and GrantService.eligible(user, now=now)
                and not await GrantRepository(session).for_user(user.id)
            )
            timing = "Продление добавляет 30 дней к текущему сроку." if has_access else purchase_start(first_pass)
            pricing = f"Разовая оплата — {COURSE_PRICE_XTR} ⭐. {timing} Поддержка — /paysupport."
            course.update(
                course_seller=settings.course_seller,
                course_offer_url=settings.course_offer_url, course_privacy_url=settings.course_privacy_url,
            )
        else:
            course["price_stars"] = None
        if user and user.return_offer_at:
            course["returning_member"] = True
        course["baseline_required"] = user is None or (
            user.onboarding_completed_at is None and await BaselineRepository(session).get_latest_for_user(user.id) is None
        )
        if user and user.pending_days and CoursePassService.has_access_or_reserved(user, now=now):
            status_label = "Пора сделать первый замер" if not course["activation_deadline_at"] else "Ожидаем первый замер"
    return SubscriptionResponse(
        **course,
        is_onboarded=user is not None and (not course or user.onboarding_completed_at is not None),
        status=status_value,
        status_label=status_label,
        expires_at=expires_at,
        has_access=has_access,
        price_rub=None if course else SUBSCRIPTION_PRICE_RUB,
        days=SUBSCRIPTION_DAYS,
        pricing_text_html=pricing,
        robokassa_available=not course and settings.robokassa_available,
    )


def _stars_dependencies():
    # The Telegram SDK and its handlers are only needed for a Stars checkout.
    from aiogram import Bot
    from aiogram.exceptions import TelegramAPIError

    from app.bot.handlers.payments_stars import create_course_invoice

    return Bot, TelegramAPIError, create_course_invoice


@router.post("/subscription/stars", response_model=PaymentLinkResponse)
async def pay_course(
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> PaymentLinkResponse:
    """Issue a one-off invoice before the first measurement. Only the bot credits a verified receipt."""
    if not settings.course_sales_allowed(init_data.user.id):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Course sales unavailable")
    user = await UserRepository(session).get_or_register(init_data.user.id)
    if (
        not user.paid_course or not StarsService.can_purchase(user, now=datetime.now(UTC))
        or await payment_pending(session, user.id, now=datetime.now(UTC))
    ):
        raise HTTPException(status.HTTP_409_CONFLICT, "Check current subscription")
    Bot, TelegramAPIError, create_course_invoice = await asyncio.to_thread(_stars_dependencies)
    try:
        async with Bot(token=settings.bot_token) as bot:
            url = await create_course_invoice(bot, user, session)
    except (TimeoutError, TelegramAPIError) as error:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Invoice unavailable") from error
    return PaymentLinkResponse(payment_url=url)


@router.post("/subscription/pay", response_model=PaymentLinkResponse)
async def pay_subscription(
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> PaymentLinkResponse:
    """Создаёт ссылку на оплату обычной подписки — тот же
    RobokassaService.create_payment_link, что handle_pay_robokassa бота
    (app/bot/handlers/subscription.py), без параметров amount_rub/
    description (диагностический платёж на 1₽ остаётся только в /admin
    бота, см. docs/payments.md). Подтверждение — тем же воркером
    sync_robokassa_payments, отдельного пути опроса для Mini App нет.

    404 у неонбордившегося (в Mini App недостижимо вживую — экран
    подписки виден только после онбординга — но дешевле проверить на
    сервере, чем гадать). 503 при незаданных robokassa_* — тот же смысл,
    что скрытая кнопка pay_robokassa в paywall_keyboard бота, только с
    явным кодом ошибки для фронтенда вместо молча пропавшей кнопки."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not onboarded")
    if settings.paid_course_enabled or user.paid_course:
        raise HTTPException(status.HTTP_409_CONFLICT, "Legacy payments unavailable")
    if not settings.robokassa_available:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Robokassa is not configured")

    client = RobokassaClient(
        merchant_login=settings.robokassa_merchant_login,
        password_1=settings.robokassa_password_1,
        password_2=settings.robokassa_password_2,
    )
    payment_url = await RobokassaService(session, client).create_payment_link(user.id)
    return PaymentLinkResponse(payment_url=payment_url)


@router.get("/oferta.pdf")
async def get_oferta_pdf() -> FileResponse:
    """Тот же файл, что бот отправляет по кнопке "Тарифы и реквизиты"
    (app/assets/__init__.py::OFERTA_PDF_PATH) — раздаётся напрямую с
    диска, не дублируется (issue #57, п.2). Публичный, без initData:
    тот же уровень доступа, что у текста PRICING_TEXT в /api/subscription,
    которое тоже отдаётся без проверки подписки/онбординга."""
    if settings.paid_course_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Legacy offer unavailable")
    return FileResponse(OFERTA_PDF_PATH, media_type="application/pdf", filename="oferta.pdf")


@router.get("/faq/band-help", response_model=BandHelpResponse)
async def get_band_help() -> BandHelpResponse:
    """Полный текст "Как выбрать резину" (issue #102) для FAQ-страницы Mini
    App (FaqScreen.tsx) — тот же texts.EQUIPMENT_BAND_HELP_TEXT, что кнопка
    "❓ Как выбрать резину" бота (app/bot/handlers/equipment.py::
    handle_band_name_help), не отдельная копия текста (тот же принцип, что
    pricing_text_html у /subscription). Публичный, без initData: как и
    оферта/pricing_text_html, это статический обучающий текст, не
    персональные данные."""
    return BandHelpResponse(text_html=texts.EQUIPMENT_BAND_HELP_TEXT)


@router.get("/warmup", response_model=WarmupResponse)
async def get_warmup() -> WarmupResponse:
    """Разминка (issue #124, PR 1) — тот же texts.WARMUP_FULL, что бот
    показывает перед первой тренировкой блока и по кнопке "Показать
    разминку" (app/bot/handlers/workout.py::handle_warmup_show), не
    отдельная копия текста. Публичный, без initData: тот же уровень
    доступа, что у /faq/band-help выше — статический обучающий текст, не
    персональные данные."""
    return WarmupResponse(text_html=texts.WARMUP_FULL)


# --- Редактирование истории (issue #52) ---------------------------------------------


def _history_block_detail(block) -> HistoryBlockDetail:
    return HistoryBlockDetail(
        working_reps=list(block.working_reps),
        max_reps=block.max_reps,
        reported_volume=block.reported_volume,
        target_before=block.target_before,
        equipment=_equipment_info(block.equipment_type, block.equipment_value, block.equipment_item_id),
    )


@router.get("/history/{workout_id}", response_model=HistoryEditDetailResponse)
async def get_history_workout(
    workout_id: int,
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> HistoryEditDetailResponse:
    """Детали одной тренировки для формы редактирования (issue #52) — те же
    факты, что app.bot.handlers.workout_edit::_start_editing кладёт в FSM
    перед переспросом блока A. Чужая/несуществующая тренировка — 404, не
    палим сам факт существования чужой записи отдельным статусом."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workout not found")

    workout = await WorkoutRepository(session).get_by_id(workout_id)
    if workout is None or workout.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workout not found")

    block_a = next(b for b in workout.blocks if b.block_type == BlockType.A)
    block_b = next(b for b in workout.blocks if b.block_type == BlockType.B)
    return HistoryEditDetailResponse(
        workout_id=workout.id,
        performed_at=workout.performed_at.date().isoformat(),
        is_editable=is_history_editable(workout),
        comment=workout.comment,
        is_free_entry=workout.is_free_entry,
        block_a=_history_block_detail(block_a),
        block_b=_history_block_detail(block_b),
    )


@router.patch("/history/{workout_id}", response_model=WorkoutSubmitResponse)
async def edit_history_workout(
    workout_id: int,
    body: HistoryEditRequest,
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> WorkoutSubmitResponse:
    """Правит уже введённые повторения прошлой тренировки.

    Тренировки цепочки каскада идут через WorkoutRepository.edit_workout —
    тот же каскадный пересчёт (recalculate_cascade) последующих тренировок
    цепочки, что и app.bot.handlers.workout_edit, не отдельная веб-копия.

    Внесённые не в цепочку (бэкдейт/свободные, issue #106) идут через
    edit_noncascade_workout — правит только сами цифры записи, без
    пересчёта цели/каскада (тот же инвариант, что и при первом вводе таких
    записей, issue #88). block_b_reported_volume — формат "только итог"
    блока Б бэкдейта (issue #88): аномалии для него не проверяются вообще,
    тем же принципом, что и при первом вводе в этом режиме
    (app.bot.handlers.backdate.py не вызывает detect_anomalies для
    waiting_for_block_b_total[_max]) — реальный объём здесь не в
    working_reps/max_reps, проверка смотрела бы не на то число.

    Аномалии (когда применимо) — тот же двухшаговый паттерн, что и
    submit_workout/submit_backdated_workout (anomaly_confirm_required без
    confirm_anomalies=True ничего не пишет). Правка веса/резины "на месте"
    — тот же приём, что submit_workout, применяется отдельным
    correct_block_equipment ПОСЛЕ edit_workout/edit_noncascade_workout."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workout not found")

    workouts = WorkoutRepository(session)
    workout = await workouts.get_by_id(workout_id)
    if workout is None or workout.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workout not found")
    if not is_history_editable(workout):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Workout is not editable")

    is_cascade = workout.participates_in_cascade

    block_a_orig = next(b for b in workout.blocks if b.block_type == BlockType.A)
    expected_work_sets_a = (
        block_a_orig.work_sets_before
        if block_a_orig.work_sets_before is not None
        else VOLUME_BLOCK.work_sets
    )

    block_a_reps = BlockLog(
        working_reps=tuple(body.block_a_working_reps), max_reps=body.block_a_max_reps,
        reported_volume=body.block_a_reported_volume,
    )
    block_b_reps = BlockLog(
        working_reps=tuple(body.block_b_working_reps), max_reps=body.block_b_max_reps,
        reported_volume=body.block_b_reported_volume,
    )

    if body.block_a_reported_volume is None:
        previous_avg_a = await workouts.get_previous_avg_working(
            user.id, BlockType.A, before=workout.performed_at,
        )
        anomalies_a = detect_anomalies(
            block_a_reps, previous_avg_working=previous_avg_a, expected_work_sets=expected_work_sets_a,
        )
    else:
        anomalies_a = AnomalyFlags()
    if body.block_b_reported_volume is None:
        previous_avg_b = await workouts.get_previous_avg_working(
            user.id, BlockType.B, before=workout.performed_at,
        )
        anomalies_b = detect_anomalies(
            block_b_reps, previous_avg_working=previous_avg_b, expected_work_sets=STRENGTH_BLOCK.work_sets,
        )
    else:
        anomalies_b = AnomalyFlags()
    if not body.confirm_anomalies and (not anomalies_a.is_empty() or not anomalies_b.is_empty()):
        return WorkoutSubmitResponse(
            status="anomaly_confirm_required",
            anomalies_a=AnomalyFlagsResponse(**asdict(anomalies_a)),
            anomalies_b=AnomalyFlagsResponse(**asdict(anomalies_b)),
        )

    # Резина валидируется ДО edit_workout (equipment_type блока сам
    # edit_workout не трогает, читать его можно и из workout ДО правки) —
    # иначе неверный item_id откатывал бы уже применённую правку повторений
    # наполовину (edit_workout закоммичен, correct_block_equipment — нет).
    block_b_orig = next(b for b in workout.blocks if b.block_type == BlockType.B)
    band_item_a = None
    band_item_b = None
    if body.block_a_actual_band_item_id is not None and block_a_orig.equipment_type == EquipmentType.BAND:
        band_item_a = await EquipmentItemRepository(session).get_by_id(body.block_a_actual_band_item_id)
        if band_item_a is None or band_item_a.user_id != user.id:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid band item for block A")
    if body.block_b_actual_band_item_id is not None and block_b_orig.equipment_type == EquipmentType.BAND:
        band_item_b = await EquipmentItemRepository(session).get_by_id(body.block_b_actual_band_item_id)
        if band_item_b is None or band_item_b.user_id != user.id:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid band item for block B")

    if is_cascade:
        workout = await workouts.edit_workout(
            workout_id=workout_id, block_a_reps=block_a_reps, block_b_reps=block_b_reps, comment=body.comment,
        )
    else:
        workout = await workouts.edit_noncascade_workout(
            workout_id=workout_id, block_a_reps=block_a_reps, block_b_reps=block_b_reps, comment=body.comment,
        )
    block_a = next(b for b in workout.blocks if b.block_type == BlockType.A)
    block_b = next(b for b in workout.blocks if b.block_type == BlockType.B)

    if body.block_a_actual_weight is not None and block_a.equipment_type == EquipmentType.WEIGHT:
        workout = await workouts.correct_block_equipment(
            workout_id=workout_id, block_type=BlockType.A, equipment_value=body.block_a_actual_weight,
        )
    if body.block_b_actual_weight is not None and block_b.equipment_type == EquipmentType.WEIGHT:
        workout = await workouts.correct_block_equipment(
            workout_id=workout_id, block_type=BlockType.B, equipment_value=body.block_b_actual_weight,
        )
    if band_item_a is not None:
        workout = await workouts.correct_block_equipment(
            workout_id=workout_id, block_type=BlockType.A, equipment_item_id=band_item_a.id,
        )
    if band_item_b is not None:
        workout = await workouts.correct_block_equipment(
            workout_id=workout_id, block_type=BlockType.B, equipment_item_id=band_item_b.id,
        )

    block_a = next(b for b in workout.blocks if b.block_type == BlockType.A)
    block_b = next(b for b in workout.blocks if b.block_type == BlockType.B)
    return WorkoutSubmitResponse(
        status="ok",
        target_a=block_a.target_after,
        target_b=block_b.target_after,
        equipment_a=_equipment_info(
            block_a.equipment_type, block_a.equipment_value, block_a.equipment_item_id,
        ),
        equipment_b=_equipment_info(
            block_b.equipment_type, block_b.equipment_value, block_b.equipment_item_id,
        ),
        result_a=format_block_result(block_a.working_reps, block_a.max_reps, reported_volume=block_a.reported_volume),
        result_b=format_block_result(block_b.working_reps, block_b.max_reps, reported_volume=block_b.reported_volume),
    )


@router.delete("/history/{workout_id}", response_model=HistoryDeleteResponse)
async def delete_history_workout(
    workout_id: int,
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> HistoryDeleteResponse:
    """Удаляет запись истории (issue #146). Два пути в зависимости от
    participates_in_cascade:

    - False (бэкдейт/свободные подтягивания) — нет sequence_number и нет
      последующих тренировок цепочки, пересчитывать нечего
      (delete_noncascade_workout).
    - True (обычная тренировка) — решение Кирилла, вариант A: удаление
      пересчитывает каскад для всей цепочки, начиная с позиции удалённой
      записи (delete_cascade_workout/WorkoutRepository.
      recalculate_cascade_on_delete) — реальный кейс: тренировка
      задублирована по ошибке, без пересчёта дубль продолжал бы искажать
      прогрессию задним числом у всех последующих тренировок.

    Архивирует, не удаляет молча в обоих случаях — см.
    app.services.workout_deletion. Подтверждение "точно удалить?" — на
    фронтенде (window.confirm, тот же паттерн, что и в App.tsx для потери
    прогресса живой тренировки), не отдельный шаг на бэкенде; для каскадных
    записей фронтенд использует более строгую формулировку (предупреждает
    про пересчёт целей последующих тренировок)."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workout not found")

    workout = await WorkoutRepository(session).get_by_id(workout_id)
    if workout is None or workout.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workout not found")
    if not is_history_editable(workout):
        # Та же граница допустимости, что и у правки (is_history_editable) —
        # в частности, отсекает ещё не завершённую (STARTED) живую тренировку:
        # у неё participates_in_cascade=True, но sequence_number ещё не
        # выставлен, recalculate_cascade_on_delete не смог бы найти её позицию
        # в цепочке.
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Workout is not deletable")

    if workout.participates_in_cascade:
        await delete_cascade_workout(session, workout)
    else:
        await delete_noncascade_workout(session, workout)
    return HistoryDeleteResponse(status="ok")


# --- Внесение задним числом (issue #52) -----------------------------------------------


@dataclass
class _BackdateContext:
    """Контекст для "Внести пропущенную тренировку" — тот же
    resolve_next_targets, что и _PlanContext, но БЕЗ гейтов too_early/
    gap_retest_required/deload_due: бэкдейт про прошлое, эти статусы про
    готовность к СЛЕДУЮЩЕЙ живой тренировке, не про него (согласовано в
    issue #52). target/equipment здесь — только пример/подсказка для формы,
    не авторитетное значение, которое просто наследуется, как в
    _PlanContext: реальный тип/значение снаряда всегда приходят явно от
    клиента (BackdateSubmitRequest) — тот же принцип, что
    _begin_equipment_setup(target_a_state=None, ...) у бота для бэкдейта.

    Исключение (issue #123): needs_new_equipment/пустая история ВСЁ ЖЕ
    блокируют поток статусами "first_workout"/"equipment_setup_required",
    как и у _PlanContext — без этого resolve_next_targets на пустой истории
    отдавал бы снаряд-заглушку (BAND без item_id), "ready" с ним вело в тупик
    400 при попытке сохранить. Заведение резины (issue #124, PR 3,
    POST /api/equipment/band-items) не снимает этот гейт — форма бэкдейта
    (BackdateSubmitRequest) по-прежнему требует явный снаряд от клиента, не
    решает вопрос "откуда взять первый снаряд вообще" сама. Это уже не про
    готовность к следующей ЖИВОЙ тренировке (та причина не трогается) — это
    про то, что снаряд для бэкдейта пока не из чего выбирать."""

    status: str
    user_id: int | None = None
    workout_set_id: int | None = None
    target_a: int | None = None
    target_b: int | None = None
    work_sets_a: int | None = None
    work_sets_b: int | None = None
    equipment_a_type: EquipmentType | None = None
    equipment_a_value: Decimal | None = None
    equipment_a_item_id: int | None = None
    equipment_b_type: EquipmentType | None = None
    equipment_b_value: Decimal | None = None
    equipment_b_item_id: int | None = None


async def _resolve_backdate_context(session: AsyncSession, telegram_id: int, *, now: datetime) -> _BackdateContext:
    user = await UserRepository(session).get_by_telegram_id(telegram_id)
    if user is None:
        return _BackdateContext(status="not_onboarded")

    # Прежним аккаунтам «Подтягивания» доступны бесплатно, новым нужен активированный курс.
    user = await SubscriptionService(session).refresh_status(user.id, now=now)
    if not ProgramAccessService.legacy_pullup_cascade_allowed(user, now=now):
        return _BackdateContext(status="no_access")

    workouts = WorkoutRepository(session)
    if not await workouts.list_for_user(user.id):
        return _BackdateContext(status="first_workout")

    target_a_state, target_b_state = await workouts.resolve_next_targets(user.id)
    if target_a_state.needs_new_equipment or target_b_state.needs_new_equipment:
        return _BackdateContext(status="equipment_setup_required")

    active_set = await ensure_active_workout_set(session, user.id)
    if active_set is None:
        return _BackdateContext(status="no_active_set")

    return _BackdateContext(
        status="ready",
        user_id=user.id,
        workout_set_id=active_set.id,
        target_a=target_a_state.target,
        target_b=target_b_state.target,
        work_sets_a=target_a_state.work_sets,
        work_sets_b=STRENGTH_BLOCK.work_sets,
        equipment_a_type=target_a_state.equipment_type,
        equipment_a_value=target_a_state.equipment_value,
        equipment_a_item_id=target_a_state.equipment_item_id,
        equipment_b_type=target_b_state.equipment_type,
        equipment_b_value=target_b_state.equipment_value,
        equipment_b_item_id=target_b_state.equipment_item_id,
    )


@router.get("/workout/backdate/plan", response_model=WorkoutPlanResponse)
async def get_backdate_plan(
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> WorkoutPlanResponse:
    """Контекст для формы "Добавить за дату" — те же цель/снаряд-пример, что
    GET /api/workout/plan, но band_items отдаётся всегда (не только когда
    текущий снаряд — BAND), потому что снаряд для бэкдейта выбирается явно
    и может отличаться от того, что унаследовала бы живая тренировка."""
    context = await _resolve_backdate_context(session, init_data.user.id, now=datetime.now(UTC))
    if context.status != "ready":
        return WorkoutPlanResponse(status=context.status)

    items = await EquipmentItemRepository(session).list_for_user(context.user_id)
    band_items = [BandItemInfo(id=item.id, name=item.name, resistance_kg=item.resistance_kg) for item in items]

    return WorkoutPlanResponse(
        status="ready",
        workout_set_id=context.workout_set_id,
        target_a=context.target_a,
        target_b=context.target_b,
        work_sets_a=context.work_sets_a,
        work_sets_b=context.work_sets_b,
        equipment_a=_equipment_info(
            context.equipment_a_type, context.equipment_a_value, context.equipment_a_item_id,
        ),
        equipment_b=_equipment_info(
            context.equipment_b_type, context.equipment_b_value, context.equipment_b_item_id,
        ),
        is_gap_rollback=False,
        band_items=band_items,
    )


def _parse_equipment_type_param(raw: str, *, field: str) -> EquipmentType:
    """Разбирает явно присланный тип снаряда (issue #52, переиспользуется
    свободными подтягиваниями issue #109) — в обоих случаях снаряд не
    наследуется из прогрессии, клиент указывает его сам."""
    try:
        return EquipmentType(raw)
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Invalid equipment type for {field}") from None


async def _resolve_explicit_equipment(
    session: AsyncSession,
    user_id: int,
    equipment_type: EquipmentType,
    equipment_value: Decimal | None,
    equipment_item_id: int | None,
    *,
    field: str,
) -> tuple[Decimal | None, int | None]:
    """Валидирует явно выбранный снаряд (не унаследованный) — используется
    и бэкдейтом (issue #52), и свободными подтягиваниями (issue #109), не
    отдельная копия для каждого."""
    if equipment_type == EquipmentType.WEIGHT:
        if equipment_value is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Missing weight for {field}")
        return equipment_value, None
    if equipment_type == EquipmentType.BAND:
        if equipment_item_id is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Missing band item for {field}")
        item = await EquipmentItemRepository(session).get_by_id(equipment_item_id)
        if item is None or item.user_id != user_id:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Invalid band item for {field}")
        return None, item.id
    return None, None


@router.post("/workout/backdate", response_model=WorkoutSubmitResponse)
async def submit_backdated_workout(
    body: BackdateSubmitRequest,
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> WorkoutSubmitResponse:
    """Записывает тренировку задним числом через
    WorkoutLogService.record_backdated_workout — тот же сервис, что
    finalize_backdated_workout бота (app/bot/handlers/backdate.py), не
    отдельная реализация. Единственная проверка даты — "не в будущем" (тот
    же `parsed_date.date() > now.date()`, что и handle_backdate_date/
    handle_calendar_date_picked бота): никакого лимита на глубину бэкдейта
    в реальном коде бота нет (issue #52, согласовано в комментарии — более
    раннее упоминание "7 дней" было ошибкой по памяти, не переносом
    существующей логики)."""
    try:
        performed_date = date.fromisoformat(body.performed_at)
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid date") from None

    now = datetime.now(UTC)
    # #294: «сегодня» — в часовом поясе профиля (как у клиента и у остальных v2-проверок), а не в UTC.
    backdate_user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    local_today = now.astimezone(resolve_timezone(backdate_user.timezone if backdate_user else None)).date()
    if performed_date > local_today:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Date cannot be in the future")

    context = await _resolve_backdate_context(session, init_data.user.id, now=now)
    if context.status != "ready":
        return WorkoutSubmitResponse(status=context.status)

    block_a_equipment_type = _parse_equipment_type_param(body.block_a_equipment_type, field="block A")
    block_b_equipment_type = _parse_equipment_type_param(body.block_b_equipment_type, field="block B")
    block_a_equipment_value, block_a_equipment_item_id = await _resolve_explicit_equipment(
        session, context.user_id, block_a_equipment_type,
        body.block_a_equipment_value, body.block_a_equipment_item_id, field="block A",
    )
    block_b_equipment_value, block_b_equipment_item_id = await _resolve_explicit_equipment(
        session, context.user_id, block_b_equipment_type,
        body.block_b_equipment_value, body.block_b_equipment_item_id, field="block B",
    )

    performed_at = datetime(performed_date.year, performed_date.month, performed_date.day, tzinfo=UTC)
    block_a_reps = BlockLog(working_reps=tuple(body.block_a_working_reps), max_reps=body.block_a_max_reps)
    block_b_reps = BlockLog(working_reps=tuple(body.block_b_working_reps), max_reps=body.block_b_max_reps)

    workouts = WorkoutRepository(session)
    previous_avg_a = await workouts.get_previous_avg_working(context.user_id, BlockType.A, before=performed_at)
    previous_avg_b = await workouts.get_previous_avg_working(context.user_id, BlockType.B, before=performed_at)
    anomalies_a = detect_anomalies(
        block_a_reps, previous_avg_working=previous_avg_a, expected_work_sets=context.work_sets_a,
    )
    anomalies_b = detect_anomalies(
        block_b_reps, previous_avg_working=previous_avg_b, expected_work_sets=context.work_sets_b,
    )
    if not body.confirm_anomalies and (not anomalies_a.is_empty() or not anomalies_b.is_empty()):
        return WorkoutSubmitResponse(
            status="anomaly_confirm_required",
            anomalies_a=AnomalyFlagsResponse(**asdict(anomalies_a)),
            anomalies_b=AnomalyFlagsResponse(**asdict(anomalies_b)),
        )

    log_service = WorkoutLogService(session)
    workout = await log_service.record_backdated_workout(
        user_id=context.user_id,
        workout_set_id=context.workout_set_id,
        performed_at=performed_at,
        block_a_reps=block_a_reps,
        block_b_reps=block_b_reps,
        block_a_equipment_type=block_a_equipment_type,
        block_a_equipment_value=block_a_equipment_value,
        block_b_equipment_type=block_b_equipment_type,
        block_b_equipment_value=block_b_equipment_value,
        block_a_equipment_item_id=block_a_equipment_item_id,
        block_b_equipment_item_id=block_b_equipment_item_id,
        comment=body.comment,
    )

    block_a = next(b for b in workout.blocks if b.block_type == BlockType.A)
    block_b = next(b for b in workout.blocks if b.block_type == BlockType.B)
    return WorkoutSubmitResponse(
        status="ok",
        target_a=block_a.target_after,
        target_b=block_b.target_after,
        equipment_a=_equipment_info(
            block_a.equipment_type, block_a.equipment_value, block_a.equipment_item_id,
        ),
        equipment_b=_equipment_info(
            block_b.equipment_type, block_b.equipment_value, block_b.equipment_item_id,
        ),
        result_a=format_block_result(block_a.working_reps, block_a.max_reps, reported_volume=block_a.reported_volume),
        result_b=format_block_result(block_b.working_reps, block_b.max_reps, reported_volume=block_b.reported_volume),
    )


# --- Свободные подтягивания (issue #109) ------------------------------------------------


@router.get("/free-workout/plan", response_model=FreeWorkoutPlanResponse)
async def get_free_workout_plan(
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> FreeWorkoutPlanResponse:
    """Контекст для формы "Внести свободные подтягивания" (issue #109) —
    тот же вход, что handle_free_workout_start бота
    (app/bot/handlers/free_workout.py): нет target/work_sets/унаследованного
    снаряда (вне цикла программы, сравнивать не с чем).

    Решение 2026-10-17: свободные подтягивания — доп. тренировка, Premium; форма видна всем,
    subscription_required подсказывает экрану объяснить это сразу, отказ — 402 на submit."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        return FreeWorkoutPlanResponse(status="not_onboarded")
    subscription_required = not ProgramAccessService.premium_feature_allowed(user, now=datetime.now(UTC))

    active_set = await ensure_active_workout_set(session, user.id)
    if active_set is None:
        return FreeWorkoutPlanResponse(status="no_active_set")

    items = await EquipmentItemRepository(session).list_for_user(user.id)
    band_items = [BandItemInfo(id=item.id, name=item.name, resistance_kg=item.resistance_kg) for item in items]

    return FreeWorkoutPlanResponse(
        status="ready", workout_set_id=active_set.id, band_items=band_items,
        subscription_required=subscription_required,
    )


@router.post("/free-workout/submit", response_model=FreeWorkoutSubmitResponse)
async def submit_free_workout(
    body: FreeWorkoutSubmitRequest,
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> FreeWorkoutSubmitResponse:
    """Записывает свободные подтягивания через
    WorkoutLogService.record_free_workout — тот же сервис, что
    _apply_free_workout_reps бота (app/bot/handlers/free_workout.py), не
    отдельная реализация. Произвольное число рабочих подходов (issue #109,
    тот же смысл, что parse_reps на свободный текст бота) — в отличие от
    WorkoutSubmitRequest/BackdateSubmitRequest здесь нет фиксированного
    work_sets, поэтому и anomaly-проверка на "ожидаемое число подходов"
    здесь не имеет смысла (expected_work_sets не передаём, как и у бота).

    Решение 2026-10-17: доп. тренировка — Premium, без подписки 402 до любой записи (введённое остаётся на
    экране клиента)."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        return FreeWorkoutSubmitResponse(status="not_onboarded")
    _require_premium_feature(user)

    active_set = await ensure_active_workout_set(session, user.id)
    if active_set is None:
        return FreeWorkoutSubmitResponse(status="no_active_set")

    equipment_type = _parse_equipment_type_param(body.equipment_type, field="equipment")
    equipment_value, equipment_item_id = await _resolve_explicit_equipment(
        session, user.id, equipment_type, body.equipment_value, body.equipment_item_id, field="equipment",
    )

    result = BlockLog(working_reps=tuple(body.working_reps), max_reps=body.max_reps)

    workouts = WorkoutRepository(session)
    previous_avg = await workouts.get_previous_free_avg_working(user.id)
    anomalies = detect_anomalies(result, previous_avg_working=previous_avg)
    if not body.confirm_anomalies and not anomalies.is_empty():
        return FreeWorkoutSubmitResponse(
            status="anomaly_confirm_required", anomalies=AnomalyFlagsResponse(**asdict(anomalies)),
        )

    now = datetime.now(UTC)
    await WorkoutLogService(session).record_free_workout(
        user_id=user.id, workout_set_id=active_set.id, performed_at=now,
        block_a_reps=result, equipment_type=equipment_type,
        equipment_value=equipment_value, equipment_item_id=equipment_item_id, comment=body.comment,
    )

    return FreeWorkoutSubmitResponse(
        status="ok",
        result_text=format_block_result(result.working_reps, result.max_reps),
        equipment=_equipment_info(equipment_type, equipment_value, equipment_item_id),
    )


# --- Персистентный таймер (issue #59, волна 1) ------------------------------------------


def _parse_timer_type(raw: str) -> ActiveTimerType:
    try:
        return ActiveTimerType(raw)
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid timer_type") from None


def _timer_status_response(timer, *, now: datetime) -> TimerStatusResponse:
    """Источник правды — сервер: остаток всегда считается заново из
    started_at/duration_seconds, никогда не читается из клиента (issue #59:
    "клиент просто спрашивает "сколько осталось" по факту открытия, а не
    ведёт свой независимый отсчёт"). Истёкшая запись не удаляется здесь —
    только следующий POST /api/timer/start (замена) или DELETE /api/timer
    её уберёт, поэтому active=False уже при remaining_seconds=0, хотя
    строка в БД физически ещё существует."""
    elapsed = (now - timer.started_at).total_seconds()
    remaining = max(0, timer.duration_seconds - int(elapsed))
    return TimerStatusResponse(
        active=remaining > 0,
        timer_type=timer.timer_type.value,
        duration_seconds=timer.duration_seconds,
        remaining_seconds=remaining,
        block_letter=timer.block_letter,
        set_number=timer.set_number,
    )


@router.post("/timer/start", response_model=TimerStatusResponse)
async def start_timer(
    body: TimerStartRequest,
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> TimerStatusResponse:
    """Стартует (или заменяет уже идущий, см. ActiveTimerRepository.start)
    персистентный таймер отдыха/большого перерыва режима тренировки в
    реальном времени (issue #59, Волна 2). started_at всегда серверное
    время — тело запроса его не содержит, чтобы рассинхрон часов клиента
    не мог сдвинуть момент, от которого считается остаток."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not onboarded")

    timer_type = _parse_timer_type(body.timer_type)
    now = datetime.now(UTC)
    timer = await ActiveTimerRepository(session).start(
        user_id=user.id,
        timer_type=timer_type,
        started_at=now,
        duration_seconds=body.duration_seconds,
        block_letter=body.block_letter,
        set_number=body.set_number,
    )
    return _timer_status_response(timer, now=now)


@router.get("/timer/status", response_model=TimerStatusResponse)
async def get_timer_status(
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> TimerStatusResponse:
    """Опрашивается фронтендом при каждом открытии/возврате в приложение
    (visibilitychange/focus, issue #59, Волна 2) — не полагается на
    локальный setInterval как источник правды, только как визуальный тик
    между опросами."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        return TimerStatusResponse(active=False)

    timer = await ActiveTimerRepository(session).get_for_user(user.id)
    if timer is None:
        return TimerStatusResponse(active=False)
    return _timer_status_response(timer, now=datetime.now(UTC))


@router.delete("/timer", response_model=TimerStatusResponse)
async def cancel_timer(
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> TimerStatusResponse:
    """Досрочная отмена — идемпотентна: отсутствие активного таймера (или
    неонбордившийся пользователь) не считается ошибкой, просто нечего
    отменять."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is not None:
        await ActiveTimerRepository(session).delete_for_user(user.id)
    return TimerStatusResponse(active=False)


# --- Персистентные настройки длительности таймера (issue #59, волна 2) ------------------


def _resolve_timer_preferences(user) -> TimerPreferencesResponse:
    return TimerPreferencesResponse(
        rest_seconds_block_a=user.rest_seconds_block_a or DEFAULT_REST_SECONDS_BLOCK_A,
        rest_seconds_block_b=user.rest_seconds_block_b or DEFAULT_REST_SECONDS_BLOCK_B,
        big_break_seconds=user.big_break_seconds or DEFAULT_BIG_BREAK_SECONDS,
        # `or` не годится здесь как для трёх полей выше — 0 (звук выключен)
        # валидное значение, но falsy, "or" молча подменил бы его дефолтом.
        sound_volume_percent=(
            user.sound_volume_percent
            if user.sound_volume_percent is not None
            else DEFAULT_TIMER_SOUND_VOLUME_PERCENT
        ),
    )


@router.get("/timer/preferences", response_model=TimerPreferencesResponse)
async def get_timer_preferences(
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> TimerPreferencesResponse:
    """Значения уже резолвлены дефолтом — NULL на users (никогда не
    настраивал) отдаётся как DEFAULT_REST_SECONDS_BLOCK_A/B/
    DEFAULT_BIG_BREAK_SECONDS, фронтенду не нужно знать про дефолты
    отдельно (issue #59, волна 2)."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not onboarded")
    return _resolve_timer_preferences(user)


@router.put("/timer/preferences", response_model=TimerPreferencesResponse)
async def update_timer_preferences(
    body: TimerPreferencesUpdateRequest,
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> TimerPreferencesResponse:
    """Сохраняет ровно одну настройку за раз (issue #59, волна 2: "для
    единообразия" — все настройки персистентны одинаково). Либо одну из трёх
    длительностей (block_letter="A"/"B" — отдых между подходами
    соответствующего блока, None — большой перерыв между блоками), либо
    громкость звука таймера (issue #90) — ровно одно из двух гарантировано
    схемой (TimerPreferencesUpdateRequest._check_exactly_one_value)."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not onboarded")

    if body.sound_volume_percent is not None:
        field, value = "sound_volume_percent", body.sound_volume_percent
    else:
        field = {
            "A": "rest_seconds_block_a",
            "B": "rest_seconds_block_b",
            None: "big_break_seconds",
        }[body.block_letter]
        value = body.duration_seconds
    updated = await UserRepository(session).update_timer_preference(user.id, field=field, value=value)
    return _resolve_timer_preferences(updated)


# --- Настройки отображения: единицы и тема (issue #268) --------------------------------


def _resolve_display_preferences(user) -> DisplayPreferencesResponse:
    return DisplayPreferencesResponse(
        weight_unit=user.weight_unit or "kg",
        height_unit=user.height_unit or "cm",
        theme=user.theme_pref or "auto",
    )


@router.get("/profile/prefs", response_model=DisplayPreferencesResponse)
async def get_display_preferences(
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> DisplayPreferencesResponse:
    """Единицы веса/роста и тема с дефолтами (kg/cm/auto). Хранение веса/роста
    остаётся метрическим — единицы влияют только на показ и ввод."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not onboarded")
    return _resolve_display_preferences(user)


@router.put("/profile/prefs", response_model=DisplayPreferencesResponse)
async def update_display_preferences(
    body: DisplayPreferencesUpdateRequest,
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> DisplayPreferencesResponse:
    users = UserRepository(session)
    user = await users.get_by_telegram_id(init_data.user.id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not onboarded")
    updated = await users.update_display_preferences(
        user.id, weight_unit=body.weight_unit, height_unit=body.height_unit, theme=body.theme,
    )
    return _resolve_display_preferences(updated)


async def _body_metric_history(
    history: BodyMetricRepository, user_id: int, metric: BodyMetric,
) -> BodyMetricHistoryResponse:
    entries = await history.list_for_user(user_id, metric)
    return BodyMetricHistoryResponse(
        metric=metric.value,
        items=[BodyMetricEntry(id=e.id, value=e.value, measured_at=e.measured_at) for e in entries],
        current=entries[0].value if entries else None,
    )


async def _current_user_id(init_data: InitData, session: AsyncSession) -> int:
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not onboarded")
    return user.id


@router.get("/profile/body-metrics", response_model=BodyMetricHistoryResponse)
async def get_body_metrics(
    metric: Literal["weight_kg", "height_cm"] = Query(...),
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> BodyMetricHistoryResponse:
    """История веса/роста (issue #270), новые сверху. Только свои замеры."""
    user_id = await _current_user_id(init_data, session)
    return await _body_metric_history(BodyMetricRepository(session), user_id, BodyMetric(metric))


@router.post("/profile/body-metrics", response_model=BodyMetricHistoryResponse, status_code=status.HTTP_201_CREATED)
async def add_body_metric(
    body: BodyMetricCreateRequest,
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> BodyMetricHistoryResponse:
    """«Добавить замер»: последний замер зеркалится в User.weight_kg/height_cm."""
    user_id = await _current_user_id(init_data, session)
    if body.metric == "height_cm":
        raise HTTPException(status.HTTP_409_CONFLICT, "Новый сбор роста отключён; история сохранена")
    history = BodyMetricRepository(session)
    await history.add(user_id, BodyMetric(body.metric), body.value, body.measured_at)
    return await _body_metric_history(history, user_id, BodyMetric(body.metric))


@router.patch("/profile/body-metrics/{entry_id}", response_model=BodyMetricHistoryResponse)
async def update_body_metric(
    entry_id: int,
    body: BodyMetricUpdateRequest,
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> BodyMetricHistoryResponse:
    user_id = await _current_user_id(init_data, session)
    history = BodyMetricRepository(session)
    entry = await history.get_owned(user_id, entry_id)
    if entry is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Body metric not found")
    metric = BodyMetric(entry.metric)
    if metric is BodyMetric.HEIGHT_CM:
        raise HTTPException(status.HTTP_409_CONFLICT, "Новый сбор роста отключён; история сохранена")
    if body.value is not None:
        try:
            BodyMetricCreateRequest(metric=metric.value, value=body.value)
        except ValueError as error:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Некорректное значение замера") from error
    await history.update(entry, value=body.value, measured_at=body.measured_at)
    return await _body_metric_history(history, user_id, metric)


@router.delete("/profile/body-metrics/{entry_id}", response_model=BodyMetricHistoryResponse)
async def delete_body_metric(
    entry_id: int,
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> BodyMetricHistoryResponse:
    """Удаление замера; если он был последним — User откатывается к предыдущему.
    Единственный замер удалить нельзя (409): GTO/WSF/лидерборд читают User.weight_kg."""
    user_id = await _current_user_id(init_data, session)
    history = BodyMetricRepository(session)
    entry = await history.get_owned(user_id, entry_id)
    if entry is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Body metric not found")
    metric = BodyMetric(entry.metric)
    try:
        await history.delete(entry)
    except LastBodyMetricError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, "Нельзя удалить единственный замер") from error
    return await _body_metric_history(history, user_id, metric)


# Текст для NULL leaderboard_display_name — форматирование, не доменное
# правило (issue #67), поэтому константа здесь, а не в app/domain/leaderboard.py.
_ANONYMOUS_LABEL = "Аноним"


@router.get("/leaderboard", response_model=LeaderboardResponse)
async def get_leaderboard(
    metric: Literal["max_reps", "max_weight", "total_volume"] = Query(...),
    gender: Literal["all", "male", "female"] = Query(default="all"),
    age_bucket: str = Query(default="all"),
    period: Literal["week", "month", "all"] = Query(default="all"),
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> LeaderboardResponse:
    """Вкладка "Лидерборд" Mini App (issue #67) — три метрики (переключаются
    значением metric на одном и том же экране, не отдельными эндпойнтами),
    с необязательным фильтром по полу/возрастной категории (ступени ГТО,
    см. app.domain.leaderboard.AGE_BUCKETS). Своя строка (is_current_user)
    отдаётся LeaderboardRepository.top() одним проходом, даже если
    пользователь вне топ-N — см. докстринг репозитория.

    period (issue #74, волна 2) имеет эффект только при metric=total_volume
    (см. LeaderboardRepository.top) — для остальных метрик игнорируется
    молча, а не отклоняется 400: фронтенд просто не показывает переключатель
    периода на других вкладках, отдельный запрет здесь избыточен."""
    if age_bucket != "all" and age_bucket not in AGE_BUCKETS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid age_bucket")

    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    requesting_user_id = user.id if user is not None else None

    entries = await LeaderboardRepository(session).top(
        metric=LeaderboardMetric(metric),
        gender=None if gender == "all" else gender,
        age_bucket=None if age_bucket == "all" else age_bucket,
        requesting_user_id=requesting_user_id,
        period=None if period == "all" else period,
        limit=LEADERBOARD_TOP_LIMIT,
    )
    my_rank = next((entry.rank for entry in entries if entry.is_current_user), None)

    return LeaderboardResponse(
        metric=metric,
        entries=[
            LeaderboardEntryResponse(
                rank=entry.rank,
                display_name=entry.display_name or _ANONYMOUS_LABEL,
                value=entry.value,
                is_current_user=entry.is_current_user,
            )
            for entry in entries
        ],
        my_display_name=user.leaderboard_display_name if user is not None else None,
        my_rank=my_rank,
    )


@router.put("/leaderboard/display-name", response_model=LeaderboardDisplayNameResponse)
async def update_leaderboard_display_name(
    body: LeaderboardDisplayNameUpdateRequest,
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> LeaderboardDisplayNameResponse:
    """Пустая строка нормализуется в None здесь же — тот же результат, что
    явный null от клиента: "анонимно" (issue #67)."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not onboarded")

    display_name = body.display_name.strip() if body.display_name else None
    updated = await UserRepository(session).set_leaderboard_display_name(user.id, display_name or None)
    return LeaderboardDisplayNameResponse(display_name=updated.leaderboard_display_name)


# --- Факультатив (issue #94) ---------------------------------------------------------

# Тот же (мин, макс) чисел в последовательности, что _SEQUENCE_LIMITS в
# app/bot/handlers/electives.py — max_reps_ladder всегда ровно
# MAX_REPS_LADDER_SETS (4) подходов, остальные два формата допускают
# неполную раскладку (человек мог не дотянуть до конца лесенки/трёх минут).
_ELECTIVE_SEQUENCE_LIMITS: dict[ElectiveType, tuple[int, int]] = {
    ElectiveType.MAX_REPS_LADDER: (MAX_REPS_LADDER_SETS, MAX_REPS_LADDER_SETS),
    ElectiveType.W_LADDER: (1, len(W_LADDER)),
    ElectiveType.THREE_MINUTES: (1, THREE_MINUTES_MAX_INTERVALS),
}

_ELECTIVE_LABELS: dict[ElectiveType, str] = {
    ElectiveType.MAX_REPS_LADDER: texts.ELECTIVE_LABEL_MAX_REPS_LADDER,
    ElectiveType.W_LADDER: texts.ELECTIVE_LABEL_W_LADDER,
    ElectiveType.THREE_MINUTES: texts.ELECTIVE_LABEL_THREE_MINUTES,
    ElectiveType.VOLUME_TARGET: texts.ELECTIVE_LABEL_VOLUME_TARGET,
}


@router.get("/elective/plan", response_model=ElectivePlanResponse)
async def get_elective_plan(
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> ElectivePlanResponse:
    """Экран факультатива Mini App (issue #94) — тот же путь, что
    handle_electives_start бота (app/bot/handlers/electives.py): доступность
    определяется недельным лимитом (is_elective_allowed) и ротацией без
    повтора (available_elective_types), не статусом готовности к обычной
    тренировке — форма видна в любой день, так же как кнопка "🎯 Факультатив"
    в workout_section_keyboard бота.

    is_rest_day/ready_at/hours_left — только для проактивного текста
    "сегодня как раз день отдыха" на том же экране (issue #94, п.1-2), не
    гейт формы; тот же расчёт, что app.bot.handlers.workout.
    resolve_rest_day_notice, но без текста/клавиатуры бота — Mini App
    рисует свой экран.

    Факультативы входят в доступ к программе подтягиваний."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        return ElectivePlanResponse(status="not_onboarded")

    now = datetime.now(UTC)
    if not ProgramAccessService.legacy_pullup_cascade_allowed(user, now=now):
        raise _subscription_required(user)
    is_admin = settings.is_admin(init_data.user.id)
    service = ElectiveLogService(session)
    target_a_state = await service.volume_target(user.id, bypass_transition_wait=is_admin)
    if target_a_state is None:
        return ElectivePlanResponse(status="needs_first_workout")

    is_rest_day = False
    ready_at: str | None = None
    hours_left: int | None = None
    if not is_admin:
        # issue #304 (K1): «день отдыха» — тот же источник, что и запрет старта основной тренировки.
        spacing = await MainSpacingService(session).status(user, now=now)
        if spacing.too_early:
            is_rest_day = True
            ready_at_dt = spacing.available_from_at(user.timezone)
            ready_at = spacing.available_from.isoformat()
            hours_left = max(0, math.ceil((ready_at_dt - now).total_seconds() / 3600))

    electives = ElectiveWorkoutRepository(session)
    week_ago = now - timedelta(days=ELECTIVE_WEEK_WINDOW_DAYS)
    entries_this_week = await electives.count_since(user.id, week_ago)
    elective_allowed = is_elective_allowed(entries_this_week)

    available_types: list[ElectiveTypeInfo] = []
    equipment_label = None
    if elective_allowed:
        types_history = await electives.list_types_for_user(user.id)
        available = available_elective_types(types_history)

        equipment_label = format_equipment_label(target_a_state.equipment_type, target_a_state.equipment_value)

        for elective_type in ElectiveType:
            if elective_type not in available:
                continue
            if elective_type == ElectiveType.VOLUME_TARGET:
                available_types.append(
                    ElectiveTypeInfo(
                        value=elective_type.value,
                        label=_ELECTIVE_LABELS[elective_type],
                        input_kind="total",
                        volume_goal=volume_target_goal(target_a_state.target),
                    ),
                )
            else:
                min_count, max_count = _ELECTIVE_SEQUENCE_LIMITS[elective_type]
                available_types.append(
                    ElectiveTypeInfo(
                        value=elective_type.value,
                        label=_ELECTIVE_LABELS[elective_type],
                        input_kind="sequence",
                        min_count=min_count,
                        max_count=max_count,
                    ),
                )

    return ElectivePlanResponse(
        status="ready",
        is_rest_day=is_rest_day,
        ready_at=ready_at,
        hours_left=hours_left,
        elective_allowed=elective_allowed,
        elective_limit=ELECTIVE_MAX_PER_WEEK,
        entries_this_week=entries_this_week,
        available_types=available_types,
        equipment_label=equipment_label,
    )


@router.post("/elective/submit", response_model=ElectiveSubmitResponse)
async def submit_elective(
    body: ElectiveSubmitRequest,
    init_data: InitData = Depends(get_validated_init_data),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> ElectiveSubmitResponse:
    """Записывает факультатив через ElectiveLogService.record — тот же
    сервис, что _finalize_elective бота (app/bot/handlers/electives.py), не
    отдельная реализация. Все проверки статуса/лимита повторяются заново на
    сервере (не доверяем клиенту ответу предыдущего GET /elective/plan —
    например, если факультатив уже был записан параллельно из бота, лимит
    здесь пересчитается сам)."""
    user = await UserRepository(session).get_by_telegram_id(init_data.user.id)
    if user is None:
        return ElectiveSubmitResponse(status="not_onboarded")

    now = datetime.now(UTC)
    if not ProgramAccessService.legacy_pullup_cascade_allowed(user, now=now):
        raise _subscription_required(user)
    is_admin = settings.is_admin(init_data.user.id)
    service = ElectiveLogService(session)
    target_a_state = await service.volume_target(user.id, bypass_transition_wait=is_admin)
    if target_a_state is None:
        return ElectiveSubmitResponse(status="needs_first_workout")

    try:
        elective_type = ElectiveType(body.elective_type)
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid elective_type") from None

    if elective_type == ElectiveType.VOLUME_TARGET:
        if body.total_reps <= 0:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "total_reps must be positive")
        reps_sequence = None
        total_reps = body.total_reps
    else:
        min_count, max_count = _ELECTIVE_SEQUENCE_LIMITS[elective_type]
        if body.reps_sequence is None or not (min_count <= len(body.reps_sequence) <= max_count):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid reps_sequence length")
        reps_sequence = body.reps_sequence
        # Пересчитывается из raw-последовательности, не доверяем
        # total_reps клиента буквально — тот же принцип, что и остальные
        # Submit-эндпойнты (сервер как источник истины для того, что
        # реально идёт в БД/лидерборд).
        total_reps = sum(reps_sequence)

    try:
        await service.record(
            user_id=user.id, elective_type=elective_type, performed_at=now,
            total_reps=total_reps, reps_sequence=reps_sequence,
            equipment_type=target_a_state.equipment_type,
            equipment_value=target_a_state.equipment_value,
            equipment_item_id=target_a_state.equipment_item_id,
        )
    except ElectiveUnavailable as exc:
        if str(exc) == "subscription_required":
            raise _subscription_required(user) from exc
        return ElectiveSubmitResponse(status=str(exc))

    return ElectiveSubmitResponse(
        status="ok",
        result_text=format_elective_result(reps_sequence, total_reps),
        equipment_label=format_equipment_label(target_a_state.equipment_type, target_a_state.equipment_value),
    )
