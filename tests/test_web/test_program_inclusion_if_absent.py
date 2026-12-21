"""One tap on Home can reach the same account through more than one device."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from app.db.models import Baseline, SubscriptionStatus
from app.db.models_program import PlanItem, ProgramInclusion, TrainingPlan
from app.db.repositories.users import UserRepository
from app.web.main import app
from tests.test_web._v2_client import v2_get, v2_post
from tests.test_web.test_v2_course_v5 import _pullups
from tests.test_web.test_v2_live_session_concurrency import _gate, _per_request_sessions
from tests.test_web.test_v2_program_inclusions import _make_step_program

ENDPOINT = "/api/v2/program-inclusions"


@pytest.fixture
async def paid_course(session, user):
    now = datetime.now(UTC)
    user.timezone = "UTC"
    user.paid_course = True
    user.subscription_status = SubscriptionStatus.ACTIVE
    user.subscription_expires_at = now + timedelta(days=30)
    user.onboarding_completed_at = now
    session.add(Baseline(user_id=user.id, performed_at=now, reps=10))
    return await _pullups(session)


@pytest.mark.parametrize("existing_plan", [False, True])
async def test_two_devices_add_once(
    session, test_dsn, user, paid_course, existing_plan, monkeypatch,
):
    if existing_plan:
        session.add(TrainingPlan(user_id=user.id))
    await session.commit()
    body = {"program_id": paid_course.id, "if_absent": True}
    with monkeypatch.context() as patch, _per_request_sessions(test_dsn, user.telegram_id) as engine:
        # Each request uses its own real transaction. Synchronise before any account lock.
        _gate(patch, UserRepository, "get_by_telegram_id")
        try:
            transport = ASGITransport(app=app, raise_app_exceptions=False)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                results = await asyncio.wait_for(asyncio.gather(
                    client.post(ENDPOINT, json=body), client.post(ENDPOINT, json=body),
                ), timeout=20)
        finally:
            await engine.dispose()

    assert [r.status_code for r in results] == [200, 200]
    assert results[0].json()["id"] == results[1].json()["id"]
    assert await session.scalar(select(func.count()).select_from(TrainingPlan)) == 1
    only, = await session.scalars(select(ProgramInclusion))
    assert only.is_active and only.id == results[0].json()["id"]
    assert only.progression_state["program_version"] == "pullups_v5_6"
    assert await session.scalar(select(func.count()).select_from(PlanItem)) == 2
    dashboard = await v2_get(session, user.telegram_id, "/api/v2/dashboard/status")
    assert dashboard.status_code == 200 and dashboard.json()["status"] != "multiple_active_inclusions"


async def test_if_absent_preserves_active_and_resumes_removed_course(session, user, paid_course):
    body = {"program_id": paid_course.id, "if_absent": True}
    first = await v2_post(session, user.telegram_id, ENDPOINT, body)
    assert first.status_code == 200
    ident = first.json()["id"]
    item_ids = set(await session.scalars(select(PlanItem.id)))
    for removed in (False, True):
        if removed:
            deactivate = await v2_post(session, user.telegram_id, f"{ENDPOINT}/{ident}/deactivate", {})
            assert deactivate.status_code == 200
        again = await v2_post(session, user.telegram_id, ENDPOINT, body)
        assert again.status_code == 200
        assert again.json() == first.json()
        assert set(await session.scalars(select(PlanItem.id))) == item_ids

    # Non-opt-in callers may request another inclusion, including an explicit restart.
    for payload in ({}, {"restart": True}):
        separate = await v2_post(session, user.telegram_id, ENDPOINT, {"program_id": paid_course.id, **payload})
        assert separate.status_code == 200 and separate.json()["id"] != ident
    assert (await v2_post(session, user.telegram_id, ENDPOINT, body)).json()["id"] == ident
    assert await session.scalar(select(func.count()).select_from(ProgramInclusion)) == 3


async def test_if_absent_matches_the_program_not_just_any_active_course(session, user, paid_course):
    other = await _make_step_program(session, category="other")
    for program in (other, paid_course):
        response = await v2_post(session, user.telegram_id, ENDPOINT, {
            "program_id": program.id, "if_absent": True,
        })
        assert response.status_code == 200
        assert response.json()["program_id"] == program.id
    assert await session.scalar(select(func.count()).select_from(ProgramInclusion)) == 2


async def test_if_absent_rejects_restart_before_writing(session, user, paid_course):
    result = await v2_post(session, user.telegram_id, ENDPOINT, {
        "program_id": paid_course.id, "if_absent": True, "restart": True,
    })
    assert result.status_code == 422
    assert not await session.scalar(select(TrainingPlan))


async def test_if_absent_rechecks_paid_access_even_when_included(session, user, paid_course):
    body = {"program_id": paid_course.id, "if_absent": True}
    assert (await v2_post(session, user.telegram_id, ENDPOINT, body)).status_code == 200
    user.subscription_expires_at = datetime.now(UTC) - timedelta(hours=1)
    await session.commit()
    assert (await v2_post(session, user.telegram_id, ENDPOINT, body)).status_code == 402
    assert await session.scalar(select(func.count()).select_from(ProgramInclusion)) == 1
