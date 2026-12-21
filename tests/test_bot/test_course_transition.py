"""One reviewed snapshot for both surfaces. Never convert paid customers twice."""

from datetime import UTC, datetime, timedelta

import pytest

from app.config import settings
from app.db.models import SubscriptionStatus
from app.db.repositories.users import UserRepository
from app.services.course_transition import transition_legacy_accounts
from app.services.program_access import ProgramAccessService
from app.services.sales import scheduled_notice
from app.services.stars import STARS_PRICE, StarsService
from app.services.subscription import SubscriptionService
from tests.test_bot.test_feedback import _message_update
from tests.test_bot.test_sales import callbacks, messages
from tests.test_services.test_course_loyalty import _workout
from tests.test_web._v2_client import v2_post
from tests.test_web.test_subscription import _get_subscription

pytestmark = pytest.mark.usefixtures("published_course_terms")

DAY = timedelta(days=1)
CUT = datetime(2026, 1, 5, 11, tzinfo=UTC)


@pytest.fixture
async def original(session, monkeypatch):
    monkeypatch.setattr(settings, "paid_course_enabled", False)
    users = UserRepository(session)
    active, lapsed, never, late = [await users.create(telegram_id=32000 + i) for i in range(4)]
    for member in [active, lapsed, never]:
        member.created_at = CUT - 40 * DAY
    late.created_at = CUT + DAY
    for member in [active, lapsed]:
        member.onboarding_completed_at = CUT - 32 * DAY
        member.subscription_status = SubscriptionStatus.EXPIRED
        member.subscription_expires_at = CUT - 25 * DAY
    await _workout(session, active.id, CUT - 14 * DAY)
    await _workout(session, lapsed.id, CUT - 14 * DAY - timedelta(microseconds=1))
    await session.commit()
    for member in [active, lapsed, never, late]:
        await session.refresh(member)
    monkeypatch.setattr(settings, "paid_course_enabled", True)
    return active, lapsed, never, late


async def apply(session):
    preview = await transition_legacy_accounts(session, cutoff=CUT)
    result = await transition_legacy_accounts(
        session, cutoff=CUT, expected_fingerprint=preview.fingerprint
    )
    assert result == preview
    await session.commit()
    return result


async def test_transition_snapshot_is_permanent_and_never_grants_marketing_consent(
    session, original
):
    active, lapsed, _never, late = original
    preview = await transition_legacy_accounts(session, cutoff=CUT)
    assert (preview.retained, preview.returning, preview.unstarted) == (1, 1, 1)
    assert all(not member.paid_course for member in original)
    await apply(session)
    assert [member.course_cohort for member in original] == [
        "retained",
        "returning",
        "unstarted",
        None,
    ]
    assert all(member.sales_consent_at is None for member in original)
    assert [member.return_offer_at for member in original] == [None, CUT, CUT, None]
    assert active.subscription_expires_at == lapsed.subscription_expires_at == CUT - 25 * DAY
    assert ProgramAccessService.premium_feature_allowed(active, now=CUT + 400 * DAY)
    assert not ProgramAccessService.premium_feature_allowed(lapsed, now=CUT)
    assert not StarsService.can_purchase(active, now=CUT)
    assert (await apply(session)).retained == 0
    assert not late.paid_course
    assert active.course_cohort == "retained"


async def test_transition_refuses_changed_preview_and_disabled_sales(
    session, original, monkeypatch
):
    _, lapsed, _, _ = original
    before = await transition_legacy_accounts(session, cutoff=CUT)
    await _workout(session, lapsed.id, CUT)
    with pytest.raises(ValueError, match="changed"):
        await transition_legacy_accounts(
            session, cutoff=CUT, expected_fingerprint=before.fingerprint
        )
    assert not lapsed.paid_course
    monkeypatch.setattr(settings, "paid_course_enabled", False)
    with pytest.raises(ValueError, match="Enable"):
        await transition_legacy_accounts(
            session, cutoff=CUT, expected_fingerprint=before.fingerprint
        )


async def test_retained_no_pitches_and_lapsed_get_author_offer(session, original, bot, dispatcher):
    active, lapsed, _, _ = original
    await apply(session)
    active.sales_consent_at = CUT
    assert scheduled_notice(active, CUT + DAY) is None
    data = await _get_subscription(session, active.telegram_id)
    assert data["retained_access"] and data["has_access"] and not data["can_purchase"]
    assert data["price_stars"] is None and data["price_rub"] is None
    assert data["expires_at"] is None and "Бесплатный" in data["status_label"]
    assert (
        await v2_post(session, active.telegram_id, "/api/subscription/stars", {})
    ).status_code == 409
    for member in (active, lapsed):
        bot.session.sent_methods.clear()
        update = _message_update(telegram_id=member.telegram_id, text="/start")
        await dispatcher.feed_update(bot, update, session=session)
        if member is active:
            assert messages(bot) and all("⭐" not in msg.text for msg in messages(bot))
        else:
            assert "course_methods" in callbacks(messages(bot)[0])
            assert "⭐" not in messages(bot)[0].text and "30 дней" in messages(bot)[0].text
    response = await _get_subscription(session, lapsed.telegram_id)
    assert response["returning_member"] and response["can_purchase"] and not response["has_access"]


async def test_old_renewal_credited_without_selling_a_second_pass(session, original):
    _, old, _, _ = original
    old.subscription_status = SubscriptionStatus.ACTIVE
    end = datetime.now(UTC) + DAY
    old.subscription_expires_at = end
    await apply(session)
    assert not StarsService.can_purchase(old, now=CUT)
    assert SubscriptionService.is_entitled(old, now=CUT)
    old.sales_consent_at = CUT
    assert scheduled_notice(old, CUT + DAY) is None
    receipt = {
        "payload": f"subscription:{old.telegram_id}",
        "currency": "XTR",
        "amount": STARS_PRICE,
        "charge_id": "legacy-auto-renewal",
        "recurring": True,
        "now": CUT,
    }
    stars = StarsService(session)
    assert await stars.confirm(old.telegram_id, **receipt)
    assert await stars.confirm(old.telegram_id, **receipt) is None
    assert not StarsService.can_purchase(old, now=CUT)
    assert old.return_offer_at == CUT and old.subscription_expires_at == end + 30 * DAY
    assert scheduled_notice(old, end + 28 * DAY) is None
    assert StarsService.can_purchase(old, now=end + 30 * DAY)


async def test_return_grant_keeps_baseline_and_finishes_sales(session, original, monkeypatch):
    from app.db.models_grant import GrantStatus
    from app.db.repositories.baselines import BaselineRepository
    from app.services.grants import GrantService

    monkeypatch.setattr(settings, "admin_ids", "8107")
    active, lapsed, _, _ = original
    await apply(session)
    grants = GrantService(session)
    baseline = await BaselineRepository(session).get_latest_for_user(lapsed.id)
    assert baseline
    start = CUT + 6 * DAY
    assert not await grants.submit(active.id, "Test", now=start)
    assert not await grants.submit(lapsed.id, "Test", now=start - timedelta(seconds=1))
    grant = await grants.submit(lapsed.id, "Test", now=start)
    assert grant is not None
    member, grant = await grants.decide(grant.id, admin_id=8107, approve=True, now=start)
    assert grant.status == GrantStatus.APPROVED and grant.reason is None
    assert member.return_offer_at is None and member.activation_deadline_at is None
    assert member.subscription_expires_at == start + 30 * DAY
    assert await BaselineRepository(session).get_latest_for_user(member.id) == baseline
    member.sales_consent_at = CUT
    assert scheduled_notice(member, start + DAY) is None


async def test_transition_preview_separates_reach_and_payment_holds(session, original):
    from app.db.models import SubscriptionSource
    from app.services.robokassa import RobokassaService
    from tests.test_services.test_robokassa_service import FakeRobokassaClient

    active, lapsed, _never, late = original
    for member in original:
        member.sales_consent_at = CUT
    await SubscriptionService(session).extend(
        active.id, now=CUT - DAY, days=30, source=SubscriptionSource.STARS,
        payment_reference="recurring-to-verify",
    )
    await session.commit()
    before = await transition_legacy_accounts(session, cutoff=CUT)
    service = RobokassaService(session, FakeRobokassaClient())
    await service.create_payment_link(lapsed.id)
    await service.create_payment_link(lapsed.id)
    await service.create_payment_link(late.id)
    await session.commit()
    after = await transition_legacy_accounts(session, cutoff=CUT)
    assert before.fingerprint != after.fingerprint
    assert after.pending_accounts == 1
    assert after.retained_with_stars_history == 1
    assert after.consented_without_active_access_or_order == 1
    assert not any(member.paid_course for member in original)
    with pytest.raises(ValueError, match="changed"):
        await transition_legacy_accounts(session, cutoff=CUT, expected_fingerprint=before.fingerprint)
