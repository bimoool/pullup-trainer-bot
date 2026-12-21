"""One Telegram identity across Mini App checkout, bot confirmation and first measurement."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from aiogram.methods import AnswerPreCheckoutQuery, SendMessage
from httpx import ASGITransport, AsyncClient

from app.bot import texts
from app.config import settings
from app.db.repositories.users import UserRepository
from app.domain.constants import COURSE_PRICE_XTR
from app.web.main import app
from tests.test_bot.conftest import make_callback_update
from tests.test_bot.test_stars_checkout import payment_update
from tests.test_web.test_hello import _override_dependencies
from tests.test_web.test_onboarding import _questionnaire_payload

pytestmark = pytest.mark.usefixtures("published_course_terms")


async def test_miniapp_order_bot_receipt_and_first_measurement(session, dispatcher, bot, monkeypatch):
    tg_id = 761092
    monkeypatch.setattr(settings, "paid_course_enabled", True)
    invoice = AsyncMock(return_value="https://t.me/$test")
    monkeypatch.setattr(bot, "create_invoice_link", invoice)
    monkeypatch.setattr("app.web.routes.Bot", lambda **kwargs: bot)
    _override_dependencies(session, telegram_id=tg_id, first_name="Test")
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.get("/api/hello")).json()["purchase_required"]
            offer = (await client.get("/api/subscription")).json()
            assert offer["can_purchase"] and offer["price_stars"] == COURSE_PRICE_XTR
            assert offer["price_rub"] is None and not offer["robokassa_available"]
            order = await client.post("/api/subscription/stars")
            assert order.json() == {"payment_url": invoice.return_value}
            args = invoice.await_args.kwargs
            assert args["currency"] == "XTR" and args["prices"][0].amount == COURSE_PRICE_XTR
            assert "subscription_period" not in args
            user = await UserRepository(session).get_by_telegram_id(tg_id)
            assert user.paid_course and not user.sales_consent_at
            await dispatcher.feed_update(bot, payment_update(user, args["payload"]), session=session)
            reply = bot.session.sent_methods[-1]
            assert isinstance(reply, AnswerPreCheckoutQuery) and reply.ok
            assert (await client.get("/api/hello")).json()["purchase_required"]

            receipt = payment_update(user, args["payload"], charge="synthetic-order")
            await dispatcher.feed_update(bot, receipt, session=session)
            reserved = (await client.get("/api/subscription")).json()
            assert reserved["baseline_required"] and reserved["activation_deadline_at"]
            assert not reserved["can_purchase"]
            assert not (await client.get("/api/hello")).json()["purchase_required"]
            assert (await client.post("/api/subscription/stars")).status_code == 409
            callback = make_callback_update(telegram_id=tg_id, data="course_measure")
            await dispatcher.feed_update(bot, callback, session=session)
            assert any(isinstance(m, SendMessage) and m.text == texts.BASELINE_GUIDE for m in bot.session.sent_methods)

            start = datetime.now(UTC)
            assert (await client.post("/api/onboarding/baseline", json={"reps": 5})).status_code == 200
            end = user.subscription_expires_at
            assert start + timedelta(days=30) <= end <= datetime.now(UTC) + timedelta(days=30)
            assert (await client.get("/api/hello")).json()["onboarding_step"] == "questionnaire"
            form = await client.post("/api/onboarding/questionnaire", json=_questionnaire_payload())
            assert form.json()["trial_days"] == 0
            await dispatcher.feed_update(bot, receipt, session=session)
            assert user.subscription_expires_at == end
            active = (await client.get("/api/subscription")).json()
            assert active["has_access"] and not active["baseline_required"]
            assert (await client.get("/api/hello")).json()["onboarding_step"] == "done"
    finally:
        app.dependency_overrides.clear()
