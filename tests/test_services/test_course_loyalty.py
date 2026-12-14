"""Льготный переход проверяется на фиксированном срезе реальной схемы PostgreSQL."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.db.models import Block, BlockType, ElectiveWorkout, User, Workout, WorkoutStatus
from app.db.models_program import Exercise, SessionBlock, SessionStatus, SetLog
from app.db.repositories.baselines import BaselineRepository
from app.db.repositories.legacy_convergence import LegacyConvergenceRepository
from app.db.repositories.training_sessions import (
    SessionBlockInput,
    SetLogInput,
    TrainingSessionRepository,
)
from app.db.repositories.workout_sets import WorkoutSetRepository
from app.domain.constants import EquipmentType
from app.domain.electives import ElectiveType
from app.domain.multi_program import MetricType, SessionSource
from app.domain.training_session_v2 import SessionOrigin, SetStatus
from app.services.course_loyalty import active_legacy_user_ids, ever_trained_legacy_user_ids

NOW = datetime(2027, 1, 4, 0, 15, tzinfo=UTC)  # понедельник, граница недели, месяца и года
CUTOFF = datetime(2026, 12, 21, 0, 15, tzinfo=UTC)
TICK = timedelta(microseconds=1)


async def _workout(session, user_id, at):
    baseline = await BaselineRepository(session).create(user_id=user_id, performed_at=at, reps=6)
    group = await WorkoutSetRepository(session).create(
        user_id=user_id, started_from_baseline_id=baseline.id
    )
    workout = Workout(
        user_id=user_id,
        workout_set_id=group.id,
        performed_at=at,
        status=WorkoutStatus.COMPLETED,
        blocks=[
            Block(
                block_type=BlockType.A,
                working_reps=[0, 4],
                max_reps=0,
                target_before=4,
                target_after=4,
                equipment_type=EquipmentType.BODYWEIGHT,
            )
        ],
        is_free_entry=True,
    )
    session.add(workout)
    await session.flush()
    return workout


async def _elective(session, user_id, at):
    elective = ElectiveWorkout(
        user_id=user_id,
        performed_at=at,
        elective_type=ElectiveType.VOLUME_TARGET,
        total_reps=15,
        equipment_type=EquipmentType.BODYWEIGHT,
    )
    session.add(elective)
    await session.flush()
    return elective


async def _training(session, user_id, at, *, source=SessionSource.PLAN):
    exercise = Exercise(
        name=f"Подтягивания {user_id}", metric_type=MetricType.REPS, category="pull"
    )
    session.add(exercise)
    await session.flush()
    return await TrainingSessionRepository(session).create_session(
        user_id=user_id,
        source=source,
        performed_at=at,
        completed_at=at,
        effort=None,
        comment=None,
        blocks=[
            SessionBlockInput(
                exercise_id=exercise.id,
                sets=[SetLogInput(1, MetricType.REPS, 5, "reps")],
            )
        ],
    )


async def _activity(session, user_id, at):
    return await TrainingSessionRepository(session).create_session(
        user_id=user_id,
        source=SessionSource.FREEFORM,
        performed_at=at,
        completed_at=at,
        effort=None,
        comment=None,
        blocks=[],
        activity_type="running",
        duration_seconds=60,
    )


@pytest.mark.parametrize("record", [_training, _workout, _elective, _activity])
async def test_cutoff_and_new_accounts(session, record):
    times = (NOW, CUTOFF + TICK, CUTOFF, CUTOFF - TICK, NOW - timedelta(days=31), NOW + TICK, NOW)
    users = [User(telegram_id=i, paid_course=i == 7) for i in range(1, 8)]
    session.add_all(users)
    await session.flush()
    for member, at in zip(users, times, strict=True):
        await record(session, member.id, at)

    assert await active_legacy_user_ids(session, now=NOW) == [u.id for u in users[:3]]
    assert await ever_trained_legacy_user_ids(session, now=NOW) == [u.id for u in users[:5]]


async def test_real_sets_only_and_unique_across_sources(session, user):
    await BaselineRepository(session).create(user_id=user.id, performed_at=NOW, reps=10)
    assert await ever_trained_legacy_user_ids(session, now=NOW) == []
    training = await _training(session, user.id, CUTOFF, source=SessionSource.BACKDATED)
    block = await session.scalar(select(SessionBlock).where(SessionBlock.session_id == training.id))
    log = await session.scalar(select(SetLog).where(SetLog.session_block_id == block.id))
    assert log.session_id is None  # ручные и старые записи привязаны к сессии через блок
    log.load_actual = {"kg": 0}
    training.completed_at = None
    assert await active_legacy_user_ids(session, now=NOW) == [user.id]
    log.status = SetStatus.NOT_PERFORMED.value
    assert await ever_trained_legacy_user_ids(session, now=NOW) == []
    log.status = SetStatus.PERFORMED.value
    log.value = 0
    assert await ever_trained_legacy_user_ids(session, now=NOW) == []
    log.value = 4
    training.completed_at = NOW + TICK
    assert await ever_trained_legacy_user_ids(session, now=NOW) == []
    training.completed_at = None
    training.status = SessionStatus.STARTED
    assert await ever_trained_legacy_user_ids(session, now=NOW) == []
    training.status = SessionStatus.COMPLETED
    training.engine_status = "cancelled"
    assert await ever_trained_legacy_user_ids(session, now=NOW) == []
    training.engine_status = "completed"
    await _workout(session, user.id, NOW)
    await _elective(session, user.id, NOW)
    assert await active_legacy_user_ids(session, now=NOW) == [user.id]


async def test_interval_needs_completed_work_and_duration_alone_is_not_training(session, user):
    training = await _activity(session, user.id, NOW)
    training.duration_seconds = 0
    assert await ever_trained_legacy_user_ids(session, now=NOW) == []
    training.activity_type = None
    training.duration_seconds = 180
    block = SessionBlock(session_id=training.id, order_index=0)
    session.add(block)
    assert await ever_trained_legacy_user_ids(session, now=NOW) == []
    block.result = {"actual_duration_seconds": 1, "completed_cycles": 0}
    assert await ever_trained_legacy_user_ids(session, now=NOW) == []
    block.result = {"actual_duration_seconds": 180, "completed_cycles": 6}
    assert await active_legacy_user_ids(session, now=NOW) == [user.id]


async def test_legacy_requires_actual_work_and_respects_superseded_copies(session, user):
    elective = await _elective(session, user.id, NOW)
    elective.total_reps = 0
    workout = await _workout(session, user.id, NOW)
    workout.status = WorkoutStatus.STARTED
    assert await ever_trained_legacy_user_ids(session, now=NOW) == []
    workout.status = WorkoutStatus.COMPLETED
    block = workout.blocks[0]
    block.working_reps = [0, 0]
    assert await ever_trained_legacy_user_ids(session, now=NOW) == []
    block.working_reps = []
    block.max_reps = 1
    assert await active_legacy_user_ids(session, now=NOW) == [user.id]
    block.max_reps = 0
    block.reported_volume = 12
    assert await active_legacy_user_ids(session, now=NOW) == [user.id]

    copies = LegacyConvergenceRepository(session)
    await copies.sync_workout(workout)
    copy = await copies.find_copy(SessionOrigin.LEGACY_BACKFILL, workout.id)
    copy.superseded_at = NOW
    assert await ever_trained_legacy_user_ids(session, now=NOW) == []

    elective.total_reps = 12
    await copies.sync_elective(elective)
    copy = await copies.find_copy(SessionOrigin.LEGACY_ELECTIVE, elective.id)
    copy.performed_at = CUTOFF - TICK  # пользователь поменял дату в Журнале
    assert await active_legacy_user_ids(session, now=NOW) == []
    assert await ever_trained_legacy_user_ids(session, now=NOW) == [user.id]
    copy.superseded_at = NOW
    assert await ever_trained_legacy_user_ids(session, now=NOW) == []


@pytest.mark.parametrize("lookup", [active_legacy_user_ids, ever_trained_legacy_user_ids])
async def test_naive_cutoff_rejected(session, lookup):
    with pytest.raises(ValueError):
        await lookup(session, now=NOW.replace(tzinfo=None))
