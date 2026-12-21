"""Turning on course sales must not enable an old tariff outside the pilot."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from aiogram.methods import SendDocument, SendMessage
from httpx import ASGITransport, AsyncClient

from app.bot.handlers.subscription import send_paywall, send_premium_feature_paywall
from app.config import settings
from app.db.models import SubscriptionStatus
from app.db.repositories.pending_payments import PendingPaymentRepository
from app.services.stars import STARS_PRICE
from app.web.main import app
from tests.test_bot.conftest import make_callback_update
from tests.test_bot.test_stars_checkout import payment_update
from tests.test_web._v2_client import v2_get
from tests.test_web.test_subscription import _get_subscription, _post_pay, _set_robokassa_configured


@pytest.fixture
async def legacy(user, session, monkeypatch, published_course_terms):
    monkeypatch.setattr(settings, "paid_course_enabled", True)
    monkeypatch.setattr(settings, "course_pilot_ids", "71554")
    _set_robokassa_configured(monkeypatch, configured=True)
    assert not user.paid_course
    user.subscription_status = SubscriptionStatus.ACTIVE
    user.subscription_expires_at = datetime.now(UTC) + timedelta(days=12)
    user.onboarding_completed_at = datetime.now(UTC) - timedelta(days=2)
    await session.commit()
    return user


@pytest.mark.parametrize("button", ["pricing_info", "pay_stars", "pay_robokassa"])
async def test_pilot_hides_legacy_payment_actions(bot, dispatcher, legacy, session, monkeypatch, button):
    issue = AsyncMock(return_value="https://t.me/$test")
    monkeypatch.setattr(bot, "create_invoice_link", issue)
    update = make_callback_update(telegram_id=legacy.telegram_id, data=button)
    await dispatcher.feed_update(bot, update, session=session)
    issue.assert_not_awaited()
    assert await PendingPaymentRepository(session).list_pending() == []
    assert not any(isinstance(m, SendDocument) for m in bot.session.sent_methods)
    for result in bot.session.sent_methods:
        if isinstance(result, SendMessage):
            assert "/paysupport" in result.text and result.reply_markup is None


async def test_pilot_blocks_legacy_precheckout_but_accepts_late_charge(bot, dispatcher, legacy, session):
    payload = f"subscription:{legacy.telegram_id}"
    before = legacy.subscription_expires_at
    await dispatcher.feed_update(
        bot, payment_update(legacy, payload, amount=STARS_PRICE), session=session
    )
    assert not bot.session.sent_methods[-1].ok
    late = payment_update(legacy, payload, amount=STARS_PRICE, recurring=True, charge="old-renewal")
    await dispatcher.feed_update(bot, late, session=session)
    assert legacy.subscription_expires_at == before + timedelta(days=30)
    assert not legacy.paid_course


async def test_pilot_legacy_walls_preserve_support_without_payment(bot, legacy, session):
    msg = make_callback_update(telegram_id=legacy.telegram_id, data="stub").callback_query.message.as_(bot)
    await send_paywall(msg, legacy, session)
    await send_premium_feature_paywall(msg, "Feature", legacy, session)
    replies = [m for m in bot.session.sent_methods if isinstance(m, SendMessage)]
    assert len(replies) == 2
    assert all(m.reply_markup is None and "/paysupport" in m.text for m in replies)


async def test_pilot_legacy_profile_has_no_stale_purchase(legacy, session):
    sub = await _get_subscription(session, legacy.telegram_id)
    assert not sub.get("paid_course") and sub["has_access"]
    assert sub["price_rub"] is None and not sub["robokassa_available"]
    assert "/paysupport" in sub["pricing_text_html"] and "₽" not in sub["pricing_text_html"]
    hello = await v2_get(session, legacy.telegram_id, "/api/hello")
    assert hello.json()["legacy_sales_paused"] and not hello.json().get("paid_course")


async def test_pilot_blocks_stale_card_payment(legacy, session):
    assert (await _post_pay(session, legacy.telegram_id)).status_code == 409
    assert await PendingPaymentRepository(session).list_pending() == []


async def test_pilot_does_not_publish_trial_pdf(legacy):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/api/oferta.pdf")).status_code == 404
