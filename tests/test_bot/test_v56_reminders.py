from datetime import UTC, datetime, timedelta

import pytest

from app.bot import texts
from app.db.models_program import TrainingSession
from app.workers.training_reminder import send_training_reminders
from tests.test_bot.test_training_reminder import _sent_texts
from tests.test_web._v2_client import v2_get
from tests.test_web.test_v2_course_v5 import clock  # noqa: F401
from tests.test_web.test_v2_course_v5_engine import VALID, _a_day, _event, _run


@pytest.fixture
async def trained(session, clock):  # noqa: F811
    member, _, _, day = await _a_day(session, 71559)
    await _run(session, member, day, [[17, 17, 17, 19], [5] * 5])
    await _event(session, member, day["id"], "confirm_blocks", {"checks": VALID})
    training = await session.get(TrainingSession, day["id"])
    training.performed_at = datetime.now(UTC) - timedelta(days=4)
    member.paid_course = True
    member.training_reminder_enabled = True
    member.training_reminder_hour = datetime.now(UTC).hour
    await session.commit()
    return member


async def test_v56_reminder_without_legacy_workout(session, trained, bot):
    await send_training_reminders(bot, session=session)
    assert _sent_texts(bot) == [texts.TRAINING_REMINDER_TODAY]


async def test_v56_hello_without_legacy_workout(session, trained):
    hello = await v2_get(session, trained.telegram_id, "/api/hello")
    assert hello.status_code == 200
    assert hello.json()["days_since_last_workout"] == 4
