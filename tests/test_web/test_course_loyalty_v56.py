"""Живой курс V5.6 на границе окна льготного перехода."""

from datetime import timedelta

from app.db.models_program import TrainingSession
from app.services.course_loyalty import active_legacy_user_ids, ever_trained_legacy_user_ids
from tests.test_web.test_v2_course_v5 import clock  # noqa: F401
from tests.test_web.test_v2_course_v5_engine import VALID, _a_day, _event, _run


async def test_live_v56_counts_after_confirmation(session, clock):  # noqa: F811
    member, _, _, day = await _a_day(session, 305815)
    pending = await _run(session, member, day, [[17, 17, 17, 19], [5] * 5])
    assert pending["engine"]["state"]["phase"] == "CONFIRM"
    training = await session.get(TrainingSession, day["id"])
    cutoff = training.performed_at + timedelta(days=14)
    assert await ever_trained_legacy_user_ids(session, now=cutoff) == []
    await _event(session, member, day["id"], "confirm_blocks", {"checks": VALID})
    assert await active_legacy_user_ids(session, now=cutoff) == [member.id]
    assert await active_legacy_user_ids(session, now=cutoff + timedelta(microseconds=1)) == []
    assert await ever_trained_legacy_user_ids(session, now=cutoff + timedelta(days=17)) == [
        member.id
    ]
