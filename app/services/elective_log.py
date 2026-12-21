from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ElectiveWorkout, EquipmentType
from app.db.repositories.elective_workouts import ElectiveWorkoutRepository
from app.db.repositories.events import EventRepository
from app.db.repositories.training_sessions import TrainingSessionRepository
from app.db.repositories.users import UserRepository
from app.db.repositories.workouts import WorkoutRepository
from app.domain.electives import (
    ELECTIVE_WEEK_WINDOW_DAYS,
    ElectiveType,
    available_elective_types,
    is_elective_allowed,
)
from app.domain.pullups_v5 import V5State, is_v5_state
from app.services.achievement_checks import unlock_volume_milestones
from app.services.program_access import ProgramAccessService


@dataclass(frozen=True)
class ElectiveTarget:
    target: int
    equipment_type: EquipmentType
    equipment_value: Decimal | None = None
    equipment_item_id: int | None = None


class ElectiveUnavailable(ValueError):
    """Доступ или выбор устарел между открытием формы и записью."""


class ElectiveLogService:
    """Оркестрация записи факультатива: сама запись (ElectiveWorkoutRepository)
    + событие в аналитику (EventRepository, тот же канал, что фидбек и
    /workers/sheets_sync.py). Монет за сам факультатив нет — тот же
    прецедент, что и для свободных подтягиваний/бэкдейта: вне плана, не
    про мотивацию выполнения цикла из 12. Но факультативы входят в
    пожизненный объём подтягиваний (ревизия ачивок) — проверяем пороги
    VOLUME_* после каждой записи."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._electives = ElectiveWorkoutRepository(session)
        self._events = EventRepository(session)

    async def volume_target(self, user_id: int, *, bypass_transition_wait: bool = False) -> ElectiveTarget | None:
        """Последнее основное занятие определяет источник цели, свободные записи её не меняют."""
        workouts = WorkoutRepository(self._session)
        legacy_at = await workouts.latest_completed_performed_at(user_id, structured_only=True)
        native = await TrainingSessionRepository(self._session).latest_pullup_progression(user_id)
        if legacy_at and (native is None or legacy_at >= native[0]):
            block, _ = await workouts.resolve_next_targets(user_id, bypass_transition_wait=bypass_transition_wait)
            return ElectiveTarget(block.target, block.equipment_type, block.equipment_value, block.equipment_item_id)
        if native is None:
            return None

        _, state = native
        if is_v5_state(state):
            # И после B используем первую рабочую цель объёмного блока A.
            volume = V5State.from_dict(state).volume_a
            if not volume.targets:
                return None
            assistance = volume.assistance
            if assistance is not None and not assistance.is_bodyweight:
                return ElectiveTarget(volume.targets[0], EquipmentType.BAND, equipment_item_id=assistance.equipment_item_id)
            return ElectiveTarget(volume.targets[0], EquipmentType.BODYWEIGHT)

        block_a = state.get("block_a")
        if not block_a:
            return None
        value = block_a.get("equipment_value")
        return ElectiveTarget(
            block_a["target"], EquipmentType(block_a["equipment_type"]),
            Decimal(str(value)) if value is not None else None, block_a.get("equipment_item_id"),
        )

    async def record(
        self,
        *,
        user_id: int,
        elective_type: ElectiveType,
        performed_at: datetime,
        total_reps: int,
        reps_sequence: list[int] | None,
        equipment_type: EquipmentType,
        equipment_value: Decimal | None = None,
        equipment_item_id: int | None = None,
    ) -> ElectiveWorkout:
        # Бот и Mini App конкурируют за один лимит. Лочим и при пустой истории.
        user = await UserRepository(self._session).get_by_id_for_update(user_id)
        if not ProgramAccessService.legacy_pullup_cascade_allowed(user, now=performed_at):
            raise ElectiveUnavailable("subscription_required")
        since = performed_at - timedelta(days=ELECTIVE_WEEK_WINDOW_DAYS)
        if not is_elective_allowed(await self._electives.count_since(user_id, since)):
            raise ElectiveUnavailable("limit_reached")
        if elective_type not in available_elective_types(await self._electives.list_types_for_user(user_id)):
            raise ElectiveUnavailable("type_unavailable")
        elective = await self._electives.create(
            user_id=user_id, elective_type=elective_type, performed_at=performed_at,
            total_reps=total_reps, reps_sequence=reps_sequence,
            equipment_type=equipment_type, equipment_value=equipment_value,
            equipment_item_id=equipment_item_id,
        )
        await self._events.create(
            user_id=user_id, event_type="elective_completed",
            payload={"elective_type": elective_type.value, "volume": total_reps},
        )
        await unlock_volume_milestones(self._session, user_id)
        return elective
