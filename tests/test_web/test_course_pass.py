"""One-off purchases and approved grants, including direct API calls outside the Mini App."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.config import settings
from app.db.models import SubscriptionSource, SubscriptionStatus
from app.db.repositories.baselines import BaselineRepository
from app.db.repositories.subscriptions import SubscriptionRepository
from app.db.repositories.users import UserRepository
from app.services.course_pass import CoursePassService
from app.services.program_access import SubscriptionRequiredError
from app.services.subscription import SubscriptionService
from tests.test_web._v2_client import v2_get, v2_post
from tests.test_web.test_free_program_access import (
    _add_to_plan,
    _current_course_items,
    _expire,
    _free_program,
)

pytestmark = pytest.mark.usefixtures("published_course_terms")

NOW = datetime(2026, 12, 31, 22, tzinfo=UTC)
DAY = timedelta(days=1)


@pytest.fixture
async def paid_user(session, monkeypatch):
    monkeypatch.setattr(settings, "paid_course_enabled", True)
    user = await UserRepository(session).get_or_register(telegram_id=818181)
    assert user.paid_course
    return user


@pytest.mark.parametrize("source", [SubscriptionSource.STARS, SubscriptionSource.ADMIN_GRANT])
@pytest.mark.parametrize("delay", [0, 7, 14, 20])
async def test_activation_window_and_expiry(session, paid_user, source, delay):
    service = CoursePassService(session)
    user = await service.grant(paid_user.id, now=NOW, source=source, payment_reference="order")
    assert user.activation_deadline_at == NOW + 14 * DAY
    assert user.subscription_expires_at == NOW + 44 * DAY
    assert service.has_access_or_reserved(user, now=NOW)
    assert not SubscriptionService.is_entitled(user, now=NOW + delay * DAY)

    start = NOW + min(delay, 14) * DAY
    await service.activate(user.id, now=NOW + delay * DAY)
    await service.activate(user.id, now=NOW + (delay + 1) * DAY)
    assert user.activation_deadline_at is None and user.pending_days == 0
    assert user.subscription_expires_at == start + 30 * DAY
    assert SubscriptionService.is_entitled(user, now=start + 30 * DAY - timedelta(seconds=1))
    assert not SubscriptionService.is_entitled(user, now=start + 30 * DAY)
    [receipt] = await SubscriptionRepository(session).list_for_user(user.id)
    assert (receipt.source, receipt.started_at, receipt.ends_at) == (source, start, start + 30 * DAY)


async def test_renewals_share_one_activation_window_and_replays_never_extend(session, paid_user):
    service = CoursePassService(session)

    async def purchase(day, ref):
        return await service.grant(
            paid_user.id, now=NOW + day * DAY, source=SubscriptionSource.STARS, payment_reference=ref,
        )

    user = await purchase(0, "first")
    await purchase(1, "first")
    await purchase(3, "second")
    assert user.pending_days == 60 and user.activation_deadline_at == NOW + 14 * DAY
    assert user.subscription_expires_at == NOW + 74 * DAY
    await service.activate(user.id, now=NOW + 5 * DAY)
    assert user.subscription_expires_at == NOW + 65 * DAY
    await purchase(6, "first")
    await purchase(7, "third")
    assert user.subscription_expires_at == NOW + 95 * DAY and user.activation_deadline_at is None
    periods = await SubscriptionRepository(session).list_for_user(user.id)
    assert [(r.started_at, r.ends_at) for r in periods] == [
        (NOW + d * DAY, NOW + (d + 30) * DAY) for d in (5, 35, 65)
    ]


async def test_missed_start_does_not_restore_time_or_move_previous_receipts(session, paid_user):
    service = CoursePassService(session)
    user = await service.grant(paid_user.id, now=NOW, source=SubscriptionSource.ADMIN_GRANT)
    with pytest.raises(SubscriptionRequiredError):
        await service.activate(user.id, now=NOW + 44 * DAY)
    await service.grant(user.id, now=NOW + 50 * DAY, source=SubscriptionSource.STARS, payment_reference="purchase")
    await service.activate(user.id, now=NOW + 51 * DAY)
    expired, current = await SubscriptionRepository(session).list_for_user(user.id)
    assert expired.ends_at == NOW + 44 * DAY
    assert current.started_at == NOW + 50 * DAY
    assert current.ends_at == user.subscription_expires_at == NOW + 80 * DAY


async def test_direct_onboarding_and_course_gates(session, paid_user):
    user = paid_user
    service = CoursePassService(session)
    program = await _free_program(session)
    questionnaire = ("/api/onboarding/questionnaire", {"timezone": "Europe/Moscow"})
    baseline = ("/api/onboarding/baseline", {"reps": 8})
    inclusion = ("/api/v2/program-inclusions", {"program_id": program.id, "program_version": "pullups_legacy_step"})

    async def blocked(*requests):
        for path, body in requests:
            response = await v2_post(session, user.telegram_id, path, body)
            assert response.status_code == 402, response.text
            assert response.json()["detail"]["code"] == "subscription_required"
            assert "бесплат" not in response.json()["detail"]["message"]

    await blocked(baseline, questionnaire, inclusion)
    programs = (await v2_get(session, user.telegram_id, "/api/v2/programs")).json()["programs"]
    assert next(p for p in programs if p["id"] == program.id)["access_level"] == "premium"
    await service.grant(user.id, now=datetime.now(UTC), source=SubscriptionSource.STARS, payment_reference="charge")
    await blocked(questionnaire, inclusion)
    assert user.onboarding_completed_at is None
    assert not await BaselineRepository(session).list_for_user(user.id)

    assert (await v2_post(session, user.telegram_id, *baseline)).status_code == 200
    [record] = await BaselineRepository(session).list_for_user(user.id)
    response = await v2_post(session, user.telegram_id, *questionnaire)
    assert response.status_code == 200 and response.json()["trial_days"] == 0
    assert user.subscription_status == SubscriptionStatus.ACTIVE
    assert user.subscription_expires_at == record.performed_at + 30 * DAY
    assert len(await SubscriptionRepository(session).list_for_user(user.id)) == 1
    added = await _add_to_plan(session, user, program.id)
    assert added["access_level"] == "premium"
    items = await _current_course_items(session, user, added["id"])
    await _expire(session, user)
    live = ("/api/v2/sessions/live", {"client_session_id": str(uuid.uuid4()), "plan_item_ids": items})
    await blocked(baseline, questionnaire, live)
    for path in ("/api/workout/plan", "/api/workout/backdate/plan"):
        assert (await v2_get(session, user.telegram_id, path)).json()["status"] == "no_access"


async def test_bot_and_miniapp_baseline_replay_cannot_restart_a_paid_course(session, paid_user):
    user = paid_user
    await CoursePassService(session).grant(user.id, now=datetime.now(UTC), source=SubscriptionSource.ADMIN_GRANT)
    path = "/api/onboarding/baseline"
    first = await v2_post(session, user.telegram_id, path, {"reps": 5})
    assert first.status_code == 200
    expiration = user.subscription_expires_at
    retry = await v2_post(session, user.telegram_id, path, {"reps": 7})
    assert retry.status_code == 200 and retry.json() == first.json()
    assert user.subscription_expires_at == expiration
    [record] = await BaselineRepository(session).list_for_user(user.id)
    assert record.reps == 5


async def test_protocol_result_cannot_preempt_paid_baseline(session, paid_user):
    from tests.test_web.test_v2_assessments import _day, _protocols, _record

    protocols = await _protocols(session, paid_user)
    protocol_id = protocols["Максимум подтягиваний"]["id"]
    response = await _record(session, paid_user, protocol_id, 20, _day(-1))
    assert response.status_code == 402
    assert (await _protocols(session, paid_user))["Максимум подтягиваний"]["results_count"] == 0


@pytest.mark.parametrize("old_source", [SubscriptionSource.STARS, SubscriptionSource.ADMIN_GRANT])
async def test_repurchase_after_unmeasured_expiry_starts_immediately(session, paid_user, old_source):
    service = CoursePassService(session)
    await service.grant(paid_user.id, now=NOW, source=old_source, payment_reference="initial")
    repurchase = NOW + 48 * DAY
    assert not await service.is_first_pass(paid_user, now=repurchase)
    await service.grant(paid_user.id, now=repurchase, source=SubscriptionSource.STARS, payment_reference="second")
    assert paid_user.subscription_expires_at == repurchase + 30 * DAY
    assert not SubscriptionService.is_entitled(paid_user, now=repurchase)
    await service.activate(paid_user.id, now=repurchase + 10 * DAY)
    assert SubscriptionService.is_entitled(paid_user, now=repurchase + 10 * DAY)
    assert not SubscriptionService.is_entitled(paid_user, now=repurchase + 30 * DAY)
    first, second = await SubscriptionRepository(session).list_for_user(paid_user.id)
    assert first.ends_at == NOW + 44 * DAY
    assert (second.started_at, second.ends_at) == (repurchase, repurchase + 30 * DAY)


async def test_offer_uses_actual_history_and_manual_grant_eligibility(session, paid_user, monkeypatch):
    from app.db.repositories.grants import GrantRepository
    from tests.test_web.test_subscription import _get_subscription

    monkeypatch.setattr(settings, "admin_ids", "19202")
    paid_user.timezone = "Asia/Yekaterinburg"
    paid_user.created_at = datetime.now(UTC) - 7 * DAY
    await session.commit()
    quote = await _get_subscription(session, paid_user.telegram_id)
    assert quote["can_apply_grant"] and quote["first_pass_eligible"]
    assert not quote["sales_messages_enabled"] and "Екатеринбург" in quote["sales_timezone"]
    await GrantRepository(session).submit(paid_user.id, "Хочу тренироваться")
    await session.commit()
    assert not (await _get_subscription(session, paid_user.telegram_id))["can_apply_grant"]
    await CoursePassService(session).grant(
        paid_user.id, now=datetime.now(UTC) - 60 * DAY, source=SubscriptionSource.ADMIN_GRANT
    )
    await session.commit()
    quote = await _get_subscription(session, paid_user.telegram_id)
    assert quote["baseline_required"] and not quote["first_pass_eligible"]
    assert "14 дней" not in quote["pricing_text_html"]
