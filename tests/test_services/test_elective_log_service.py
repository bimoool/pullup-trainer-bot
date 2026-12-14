import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db.models import User
from app.db.repositories.achievements import AchievementRepository
from app.db.repositories.events import EventRepository
from app.domain.constants import EquipmentType
from app.domain.electives import ElectiveType
from app.services.elective_log import ElectiveLogService, ElectiveUnavailable


async def test_record_creates_elective_and_event(session, user: User):
    service = ElectiveLogService(session)

    elective = await service.record(
        user_id=user.id, elective_type=ElectiveType.THREE_MINUTES, performed_at=datetime.now(UTC),
        total_reps=42, reps_sequence=[10, 9, 8, 7, 5, 3], equipment_type=EquipmentType.BODYWEIGHT,
    )

    assert elective.total_reps == 42
    assert elective.reps_sequence == [10, 9, 8, 7, 5, 3]

    [event] = await EventRepository(session).list_for_user(user.id)
    assert event.event_type == "elective_completed"
    assert event.payload == {"elective_type": "three_minutes", "volume": 42}


async def test_record_volume_target_event_payload(session, user: User):
    service = ElectiveLogService(session)

    await service.record(
        user_id=user.id, elective_type=ElectiveType.VOLUME_TARGET, performed_at=datetime.now(UTC),
        total_reps=52, reps_sequence=None, equipment_type=EquipmentType.BAND,
    )

    [event] = await EventRepository(session).list_for_user(user.id)
    assert event.payload == {"elective_type": "volume_target", "volume": 52}


async def test_record_checks_volume_milestones(session, user: User):
    service = ElectiveLogService(session)

    await service.record(
        user_id=user.id, elective_type=ElectiveType.VOLUME_TARGET, performed_at=datetime.now(UTC),
        total_reps=150, reps_sequence=None, equipment_type=EquipmentType.BODYWEIGHT,
    )

    assert await AchievementRepository(session).has_unlocked(user.id, "volume_100") is True


async def test_record_does_not_unlock_volume_milestone_below_threshold(session, user: User):
    service = ElectiveLogService(session)

    await service.record(
        user_id=user.id, elective_type=ElectiveType.VOLUME_TARGET, performed_at=datetime.now(UTC),
        total_reps=50, reps_sequence=None, equipment_type=EquipmentType.BODYWEIGHT,
    )

    assert await AchievementRepository(session).has_unlocked(user.id, "volume_100") is False


@pytest.mark.parametrize("with_previous", [False, True])
async def test_competing_submissions_serialize_rotation_and_limit(session, user: User, with_previous: bool):
    sessions = async_sessionmaker(session.bind, expire_on_commit=False)
    if with_previous:
        await ElectiveLogService(session).record(
            user_id=user.id, elective_type=ElectiveType.VOLUME_TARGET, performed_at=datetime.now(UTC),
            total_reps=10, reps_sequence=None, equipment_type=EquipmentType.BODYWEIGHT,
        )
    await session.commit()

    async def submit(kind: ElectiveType) -> str:
        async with sessions.begin() as writer:
            try:
                await ElectiveLogService(writer).record(
                    user_id=user.id, elective_type=kind, performed_at=datetime.now(UTC),
                    total_reps=10, reps_sequence=[5, 5], equipment_type=EquipmentType.BODYWEIGHT,
                )
            except ElectiveUnavailable as exc:
                return str(exc)
            return "ok"

    first = ElectiveType.W_LADDER
    second = ElectiveType.THREE_MINUTES if with_previous else first
    outcomes = await asyncio.gather(submit(first), submit(second))
    assert set(outcomes) == {"ok", "limit_reached" if with_previous else "type_unavailable"}
    events = await EventRepository(session).list_for_user(user.id)
    assert len(events) == (2 if with_previous else 1)
