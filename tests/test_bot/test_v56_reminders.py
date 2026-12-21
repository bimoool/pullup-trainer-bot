from datetime import UTC, datetime, timedelta

import pytest
from aiogram.methods import SendMessage
from sqlalchemy import select

from app.bot import texts
from app.config import settings
from app.db.models import SubscriptionSource
from app.db.models_program import TrainingSession
from app.db.repositories.legacy_convergence import (
    REASON_NATIVE_DUPLICATE,
    LegacyConvergenceRepository,
)
from app.db.repositories.training_plans import TrainingPlanRepository
from app.db.repositories.workout_sets import WorkoutSetRepository
from app.domain.training_session_v2 import SessionOrigin
from app.services.course_pass import CoursePassService
from app.workers.training_reminder import send_training_reminders
from tests.test_bot.conftest import make_callback_update
from tests.test_bot.test_training_reminder import _record_history, _sent_texts
from tests.test_web._v2_client import v2_get, v2_post
from tests.test_web.test_dashboard import _record_workout
from tests.test_web.test_v2_course_v5 import clock  # noqa: F401
from tests.test_web.test_v2_course_v5_engine import VALID, _a_day, _event, _run


@pytest.fixture
async def trained(session, clock, request):  # noqa: F811
    member, _, _, day = await _a_day(session, 71559)
    await _run(session, member, day, [[17, 17, 17, 19], [5] * 5])
    await _event(session, member, day["id"], "confirm_blocks", {"checks": VALID})
    training = await session.get(TrainingSession, day["id"])
    training.performed_at = datetime.now(UTC) - timedelta(days=getattr(request, "param", 4))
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


@pytest.mark.parametrize("button", ["show_plan", "start_workout"])
async def test_bot_continues_v56_without_legacy_restart(session, trained, dispatcher, bot, monkeypatch, button):
    monkeypatch.setattr(settings, "mini_app_url", "https://app.example.org/training?version=1")
    uid = trained.telegram_id
    await dispatcher.feed_update(bot, make_callback_update(telegram_id=uid, data=button), session=session)

    messages = [m for m in bot.session.sent_methods if isinstance(m, SendMessage)]
    assert len(messages) == 1
    assert "Планы" in messages[0].text and "первую тренировку" not in messages[0].text
    link = messages[0].reply_markup.inline_keyboard[0][0]
    assert link.web_app.url == "https://app.example.org/training?version=1&tab=plans"
    assert await dispatcher.fsm.get_context(bot=bot, chat_id=uid, user_id=uid).get_state() is None
    assert await WorkoutSetRepository(session).get_active_for_user(trained.id) is None


async def test_legacy_api_points_to_current_plan_and_never_credits_an_unrelated_session(session, trained):
    uid = trained.telegram_id
    hello = await v2_get(session, uid, "/api/hello")
    assert hello.json()["days_since_last_workout"] == 4
    for path in ("/api/workout/plan", "/api/dashboard"):
        response = await v2_get(session, uid, path)
        assert response.status_code == 200 and not response.json()["is_first_workout"]
        assert response.json()["status"] == "continue_in_plan"
    stale = await v2_post(session, uid, "/api/workout/submit", {
        "block_a_working_reps": [12, 12, 12], "block_a_max_reps": 12,
        "block_b_working_reps": [5, 5, 5, 5], "block_b_max_reps": 5,
    })
    assert stale.status_code == 200 and stale.json()["status"] == "continue_in_plan"
    assert await WorkoutSetRepository(session).get_active_for_user(trained.id) is None


async def test_inactive_course_does_not_redirect_to_an_empty_plan(session, trained):
    plans = TrainingPlanRepository(session)
    plan = await plans.get_for_user(trained.id)
    (inclusion,) = await plans.list_inclusions(plan.id)
    inclusion.is_active = False
    await session.commit()
    response = await v2_get(session, trained.telegram_id, "/api/workout/plan")
    assert response.json()["status"] == "ready" and response.json()["equipment_a"] is not None


async def test_hello_only_shows_course_after_activation_while_entitled(session, user):
    now = datetime.now(UTC)
    uid = user.telegram_id
    user.paid_course = True
    await session.flush()
    passes = CoursePassService(session)
    await passes.grant(user.id, source=SubscriptionSource.ADMIN_GRANT, now=now)
    await session.commit()
    assert (await v2_get(session, uid, "/api/hello")).json()["course_access"] is False
    await passes.activate(user.id, now=now)
    user.onboarding_completed_at = now
    await session.commit()
    assert (await v2_get(session, uid, "/api/hello")).json()["course_access"] is True
    user.subscription_expires_at = now - timedelta(seconds=1)
    await session.commit()
    assert (await v2_get(session, uid, "/api/hello")).json()["course_access"] is False


async def test_expired_v56_never_receives_redirect(session, trained, dispatcher, bot, monkeypatch):
    monkeypatch.setattr(settings, "mini_app_url", "https://app.example.org/training")
    trained.subscription_expires_at = datetime.now(UTC) - timedelta(days=1)
    await session.commit()
    uid = trained.telegram_id
    plan = await v2_get(session, uid, "/api/workout/plan")
    assert plan.json()["status"] == "no_access"
    await dispatcher.feed_update(bot, make_callback_update(telegram_id=uid, data="start_workout"), session=session)
    messages = _sent_texts(bot)
    assert messages and texts.CONTINUE_IN_PLAN not in messages


async def test_mixed_history_preserves_the_original_bot_equipment(session, trained):
    await _record_history(session, trained, days_ago=7)
    await session.commit()
    plan = (await v2_get(session, trained.telegram_id, "/api/workout/plan")).json()
    assert plan["status"] == "ready" and plan["is_first_workout"] is False
    assert plan["equipment_a"]["type"] == "band"


@pytest.mark.parametrize("trained", [1], indirect=True)
async def test_active_plan_continues_to_respect_rest(session, trained, dispatcher, bot):
    uid = trained.telegram_id
    plan = await v2_get(session, uid, "/api/workout/plan")
    assert plan.json()["status"] == "too_early"
    await dispatcher.feed_update(bot, make_callback_update(telegram_id=uid, data="start_workout"), session=session)
    messages = _sent_texts(bot)
    assert messages and texts.CONTINUE_IN_PLAN not in messages


@pytest.mark.parametrize(("hour", "streak"), [(18, 2), (19, 1)])
async def test_dashboard_counts_native_and_legacy_main_once_across_local_month(session, trained, hour, streak):
    async def counts():
        body = (await v2_get(session, trained.telegram_id, "/api/dashboard")).json()
        return body["workouts_count"], body["streak"]

    # 01.11 (00:30 local) to 21.11 / 22.11. The streak resets at 21 full calendar days.
    trained.timezone = "Asia/Yekaterinburg"
    native = await session.scalar(select(TrainingSession).where(TrainingSession.user_id == trained.id))
    native.performed_at = datetime(2026, 11, 21, hour, 30, tzinfo=UTC)
    await session.commit()
    assert await counts() == (1, 1)
    await _record_workout(session, trained, performed_at=datetime(2026, 10, 31, 19, 30, tzinfo=UTC))
    await session.commit()
    copy = await session.scalar(select(TrainingSession).where(
        TrainingSession.user_id == trained.id, TrainingSession.origin == SessionOrigin.LEGACY_BACKFILL.value,
    ))
    assert copy is not None
    assert await counts() == (2, streak)
    await LegacyConvergenceRepository(session).supersede_copy(
        copy, reason=REASON_NATIVE_DUPLICATE, superseded_by_id=native.id,
    )
    await session.commit()
    assert await counts() == (1, 1)
