"""Server-side access decisions for both the original and the paid course cohorts."""

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import User
from app.db.models_program import ProgramInclusion
from app.db.repositories.programs import ProgramRepository
from app.domain.program_access import (
    EXTRA_TRAINING_ACCESS_LEVEL,
    LEGACY_PULLUP_CASCADE_ACCESS_LEVEL,
    ProgramAccessLevel,
    premium_feature_allowed,
    program_training_allowed,
    programs_training_allowed,
    record_within_free_inclusion,
)
from app.services.subscription import SubscriptionService


class SubscriptionRequiredError(Exception):
    """Старт/запись тренировки платной (Premium) программы или доп. тренировки, создание своего контента без
    действующей подписки (#300, PROJECT_SPEC, D6, решение 2026-10-17): роут -> 402 {"code": "subscription_required"},
    бот -> пейволл."""

    def __init__(self) -> None:
        super().__init__("Subscription required")


class ProgramAccessService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._programs = ProgramRepository(session)

    @staticmethod
    def effective_level(user: User, level: str | None) -> str:
        """Paid accounts require a pass for the same catalog entry that older accounts keep for free."""
        if user.paid_course or level is None:
            return ProgramAccessLevel.PREMIUM.value
        return level

    async def inclusions_training_allowed(self, user: User, inclusion_ids: list[int], *, now: datetime) -> bool:
        """Тренировка по строкам этих инклюзий разрешена, если разрешена по каждой из их программ. Инклюзия, чья
        программа не найдена, считается платной (fail closed)."""
        return await self.training_parts_allowed(user, inclusion_ids, now=now)

    async def training_parts_allowed(
        self, user: User, inclusion_ids: list[int | None], *, now: datetime,
    ) -> bool:
        """Одна тренировка из частей: id инклюзии (занятие программы) или None (доп. часть — строка плана без
        программы, тренировка вне курса). Разрешено, только если разрешена каждая часть: смешанный старт
        «Подтягивания» + доп. строка без подписки отклоняется целиком."""
        ids = sorted({inclusion_id for inclusion_id in inclusion_ids if inclusion_id is not None})
        levels_by_inclusion = await self._programs.access_levels_for_inclusions(ids)
        levels = [
            self.effective_level(user, levels_by_inclusion.get(inclusion_id))
            if inclusion_id is not None else EXTRA_TRAINING_ACCESS_LEVEL
            for inclusion_id in inclusion_ids
        ]
        return programs_training_allowed(levels, entitled=SubscriptionService.is_entitled(user, now=now))

    async def require_inclusions_training_access(self, user: User, inclusion_ids: list[int], *, now: datetime) -> None:
        if not await self.inclusions_training_allowed(user, inclusion_ids, now=now):
            raise SubscriptionRequiredError

    async def require_training_parts_access(
        self, user: User, inclusion_ids: list[int | None], *, now: datetime,
    ) -> None:
        if not await self.training_parts_allowed(user, inclusion_ids, now=now):
            raise SubscriptionRequiredError

    async def plan_record_allowed(
        self, user: User, inclusion_id: int | None, *, exercise_ids: list[int], complex_ids: list[int],
        workout_definition_id: int | None, now: datetime,
    ) -> bool:
        """POST /api/v2/sessions source=plan: запись занятия программы. С подпиской — как раньше; без неё — только
        бесплатная программа И только её предписанное содержимое (снимок инклюзии). Чужое упражнение/тренировка в
        записи «Подтягиваний» — доп. часть, Premium (иначе прямой запрос записал бы любую тренировку бесплатно)."""
        if not await self.training_parts_allowed(user, [inclusion_id], now=now):
            return False
        if SubscriptionService.is_entitled(user, now=now) or inclusion_id is None:
            return True
        inclusion = await self._session.get(ProgramInclusion, inclusion_id)
        levels = await self._programs.access_levels_for_inclusions([inclusion_id])
        if inclusion is None or levels.get(inclusion_id) != ProgramAccessLevel.FREE.value:
            return inclusion is None  # несуществующая — 404 у вызывающего, не 402
        return record_within_free_inclusion(
            inclusion.snapshot, exercise_ids=exercise_ids, complex_ids=complex_ids,
            workout_definition_id=workout_definition_id,
        )

    async def program_allowed(self, user: User, program_id: int, *, now: datetime) -> bool:
        """Добавить программу в план / тренироваться по ней (решение 2026-10-17: «другие программы» — Premium).
        Неизвестная программа — платная (fail closed; 404 решает вызывающий)."""
        program = await self._programs.get_by_id(program_id)
        level = program.access_level if program is not None else None
        return program_training_allowed(
            self.effective_level(user, level), entitled=SubscriptionService.is_entitled(user, now=now),
        )

    @staticmethod
    def premium_feature_allowed(user: User, *, now: datetime) -> bool:
        """Premium-функция вне бесплатной программы: доп./свободная тренировка, экспорт истории, своё упражнение /
        тренировка / план, добавление в план, «Повторить» в Журнале."""
        return premium_feature_allowed(entitled=SubscriptionService.is_entitled(user, now=now))

    @classmethod
    def require_premium_feature(cls, user: User, *, now: datetime) -> None:
        if not cls.premium_feature_allowed(user, now=now):
            raise SubscriptionRequiredError

    @classmethod
    def legacy_pullup_cascade_allowed(cls, user: User, *, now: datetime) -> bool:
        """Legacy-каскад подтягиваний (бот, старые /api/workout/*) — та же программа «Подтягивания»
        (LEGACY_PULLUP_CASCADE_ACCESS_LEVEL), то же решение."""
        return program_training_allowed(
            cls.effective_level(user, LEGACY_PULLUP_CASCADE_ACCESS_LEVEL),
            entitled=SubscriptionService.is_entitled(user, now=now),
        )
