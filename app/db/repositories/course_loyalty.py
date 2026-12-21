"""Фактические занятия до перехода на платный курс."""

from datetime import datetime

from sqlalchemy import and_, cast, exists, or_, select, union_all
from sqlalchemy.dialects.postgresql import JSONPATH
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Block, BlockType, ElectiveWorkout, User, Workout, WorkoutStatus
from app.db.models_program import SessionBlock, SetLog, TrainingSession
from app.db.repositories.training_sessions import TrainingSessionRepository
from app.domain.activity_types import ACTIVITY_TYPES, MAX_ACTIVITY_SECONDS, MIN_ACTIVITY_SECONDS
from app.domain.live_engine import COMPLETED
from app.domain.training_session_v2 import SessionOrigin, SetStatus


class CourseLoyaltyRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def trained_user_ids(self, *, since: datetime | None, until: datetime) -> list[int]:
        """Один запрос, одна строка на users.id независимо от числа источников и занятий."""

        def in_window(performed_at):
            if since is None:
                return performed_at <= until
            return performed_at.between(since, until)

        # У ручных и старых записей SetLog.session_id может отсутствовать.
        performed_set = exists().where(
            SessionBlock.session_id == TrainingSession.id,
            SetLog.session_block_id == SessionBlock.id,
            SetLog.status == SetStatus.PERFORMED.value,
            SetLog.value > 0,
        )
        # У интервалов до движка v2 весь факт хранится в итоге блока.
        interval = exists().where(
            SessionBlock.session_id == TrainingSession.id,
            SessionBlock.result.path_exists(
                cast("$ ? (@.completed_cycles > 0 && @.actual_duration_seconds > 0)", JSONPATH)
            ),
        )
        activity = and_(
            TrainingSession.activity_type.in_(ACTIVITY_TYPES),
            TrainingSession.duration_seconds.between(MIN_ACTIVITY_SECONDS, MAX_ACTIVITY_SECONDS),
        )
        sessions = select(TrainingSession.user_id).where(
            TrainingSessionRepository.canonical_predicate(),
            or_(
                TrainingSession.engine_status.is_(None), TrainingSession.engine_status == COMPLETED
            ),
            in_window(TrainingSession.performed_at),
            or_(TrainingSession.completed_at.is_(None), TrainingSession.completed_at <= until),
            or_(performed_set, interval, activity),
        )

        # До сведения истории записи могут быть только в старых таблицах.
        # При наличии копии учитываем только её, чтобы не возвращать удалённые
        # занятия и не отменять перенос даты факультатива в Журнале.
        def has_copy(origin, legacy_id):
            return exists().where(
                TrainingSession.origin == origin.value, TrainingSession.legacy_id == legacy_id
            )

        workouts = select(Workout.user_id).where(
            Workout.status == WorkoutStatus.COMPLETED,
            in_window(Workout.performed_at),
            ~has_copy(SessionOrigin.LEGACY_BACKFILL, Workout.id),
            exists().where(
                Block.workout_id == Workout.id,
                or_(~Workout.is_free_entry, Block.block_type == BlockType.A),
                or_(
                    Block.max_reps > 0,
                    Block.reported_volume > 0,
                    Block.working_reps.path_exists(cast("$[*] ? (@ > 0)", JSONPATH)),
                ),
            ),
        )
        electives = select(ElectiveWorkout.user_id).where(
            in_window(ElectiveWorkout.performed_at),
            ElectiveWorkout.total_reps > 0,
            ~has_copy(SessionOrigin.LEGACY_ELECTIVE, ElectiveWorkout.id),
        )
        query = (
            select(User.id)
            .where(
                ~User.paid_course,
                User.id.in_(union_all(sessions, workouts, electives)),
            )
            .order_by(User.id)
        )
        return list(await self._session.scalars(query))
