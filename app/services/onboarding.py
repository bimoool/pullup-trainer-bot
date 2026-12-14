from datetime import date, datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Baseline, Gender, User, WorkoutSet
from app.db.repositories.baselines import BaselineRepository
from app.db.repositories.users import UserRepository
from app.db.repositories.workout_sets import WorkoutSetRepository
from app.domain.achievements import AchievementCode, check_first_baseline
from app.services.course_pass import CoursePassService
from app.services.gamification import GamificationService
from app.services.program_access import SubscriptionRequiredError
from app.services.subscription import SubscriptionService

# Часть 10: сумма за "Первый замер" утверждена. Остальные ачивки (Этап 1:
# "coins_reward — в Этап 6") по-прежнему разблокируются с наградой 0 —
# суммы для них ещё не определены, разбираем отдельным заходом.
FIRST_BASELINE_COINS = 50


class OnboardingService:
    """Оркестрирует онбординг за две операции (замер и анкета — разнесены,
    потому что между ними в реальном сценарии всегда есть хендлеры анкеты):
    1) замер + первый сет (веток больше нет — сет создаётся всегда);
    2) анкета + отметка онбординга завершённым + триал только для прежней модели.

    Замер теперь — одно число (максимум на собственном весе), снаряды для
    обоих блоков подбирает не этот сервис, а domain.suggest_starting_equipment
    прямо в хендлере первой тренировки — здесь их незачем хранить заранее."""

    def __init__(self, session: AsyncSession) -> None:
        self._users = UserRepository(session)
        self._baselines = BaselineRepository(session)
        self._workout_sets = WorkoutSetRepository(session)
        self._passes = CoursePassService(session)
        self._subscriptions = SubscriptionService(session)
        self._gamification = GamificationService(session)

    async def record_baseline_and_start(
        self, *, user_id: int, performed_at: datetime, reps: int,
    ) -> tuple[Baseline, WorkoutSet, User]:
        user = await self._passes.activate(user_id, now=performed_at)
        previous = await self._baselines.get_latest_for_user(user_id)
        if user.paid_course and previous is not None:
            # Bot and Mini App can confirm the same initial measurement concurrently.
            # The user lock taken by activate serializes both requests.
            active = await self._workout_sets.get_active_for_user(user_id)
            if active is not None and active.started_from_baseline_id == previous.id:
                return previous, active, user
        is_first_baseline = previous is None

        baseline = await self._baselines.create(user_id=user_id, performed_at=performed_at, reps=reps)

        if check_first_baseline(is_first_baseline):
            await self._gamification.unlock_achievement(
                user_id=user_id, code=AchievementCode.FIRST_BASELINE, coins_reward=FIRST_BASELINE_COINS,
            )

        workout_set = await self._workout_sets.create(user_id=user_id, started_from_baseline_id=baseline.id)
        return baseline, workout_set, user

    async def complete_questionnaire_and_start_trial(
        self,
        *,
        user_id: int,
        weight_kg: Decimal | None = None,
        height_cm: int | None = None,
        gender: Gender | None = None,
        birth_date: date | None = None,
        timezone: str,
        now: datetime,
    ) -> User:
        user = await self._users.get_by_id_for_update(user_id)
        if user.paid_course and (
            not self._subscriptions.is_entitled(user, now=now)
            or await self._baselines.get_latest_for_user(user.id) is None
        ):
            raise SubscriptionRequiredError
        await self._users.update_profile(
            user_id, weight_kg=weight_kg, height_cm=height_cm,
            gender=gender, birth_date=birth_date, timezone=timezone,
        )
        if user.onboarding_completed_at is None:
            await self._users.complete_onboarding(user_id, now)
        if user.paid_course:
            return user
        return await self._subscriptions.start_trial(user_id, now=now)
