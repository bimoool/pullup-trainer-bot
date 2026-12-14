"""Synthetic checkout. No external Telegram or payment provider requests."""

import hashlib
import hmac
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import settings
from app.db.models import SubscriptionSource, SubscriptionStatus
from app.db.repositories.pending_payments import PendingPaymentRepository
from app.db.repositories.subscriptions import SubscriptionRepository
from app.db.repositories.users import UserRepository
from app.services.course_pass import CoursePassService
from app.services.robokassa import RobokassaService
from app.services.stars import StarsService
from app.web.db import get_session
from app.web.shop import app
from tests.test_services.test_robokassa_service import FakeRobokassaClient

ORIGIN = "https://shop.example.org"
DAY = timedelta(days=1)


def login(uid=71555, *, age=3):
    stamp = int(datetime.now(UTC).timestamp()) - age
    secret = hashlib.sha256(settings.bot_token.encode()).digest()
    check = f"auth_date={stamp}\nfirst_name=Test\nid={uid}".encode()
    return {
        "auth_date": stamp, "first_name": "Test", "id": uid,
        "hash": hmac.new(secret, check, hashlib.sha256).hexdigest(),
    }


@pytest.fixture
async def shop(session, monkeypatch):
    monkeypatch.setattr(settings, "paid_course_enabled", True)
    monkeypatch.setattr(settings, "course_shop_origin", ORIGIN)
    monkeypatch.setattr(settings, "bot_username", "course_test_bot")
    monkeypatch.setattr(settings, "robokassa_merchant_login", "demo")
    monkeypatch.setattr(settings, "robokassa_password_1", "fixture")
    monkeypatch.setattr(settings, "robokassa_password_2", "fixture")

    async def current():
        yield session
        await session.commit()

    app.dependency_overrides[get_session] = current
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=ORIGIN, headers={"Origin": ORIGIN}
        ) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


async def test_separate_shop_requires_signed_login_and_explicit_purchase(shop, session, monkeypatch):
    page = await shop.get("/")
    assert page.status_code == 200 and "Оплатить 990 ₽" in page.text and "⭐" not in page.text
    for identity in (login(age=330), login(age=-120), {**login(), "id": 13}, {"id": 1}):
        assert (await shop.post("/checkout", json={"login": identity})).status_code == 401
    assert (await shop.post("/checkout", json={"login": login(), "amount": 1})).status_code == 400
    assert (await shop.post("/checkout", headers={"Origin": "https://other.invalid"}, json={})).status_code == 403
    assert not await PendingPaymentRepository(session).list_pending()
    monkeypatch.setattr(settings, "course_shop_origin", "")
    assert (await shop.get("/")).status_code == 404
    assert (await shop.post("/checkout", json={"login": login()})).status_code == 404


async def test_990_reuses_open_order_and_activates_from_measurement(shop, session):
    identity = login()
    quote = (await shop.post("/checkout", json={"login": identity})).json()
    assert quote["action"] == "first" and not quote["url"] and "14" in quote["terms"]
    payments = PendingPaymentRepository(session)
    assert not await payments.list_pending()
    user = await UserRepository(session).get_by_telegram_id(identity["id"])
    stars = StarsService(session)
    payload = await stars.issue(user)
    data = {"login": identity, "action": "first"}
    url = (await shop.post("/checkout", json=data)).json()["url"]
    params = parse_qs(urlsplit(url).query)
    order, = await payments.list_pending()
    assert order.amount_rub == 990 and order.days == 30
    assert params["OutSum"] == ["990.00"] and params["InvId"] == [str(order.id)]
    repeat = (await shop.post("/checkout", json=data)).json()
    assert repeat["action"] == "resume-first" and repeat["url"] is None
    data["action"] = repeat["action"]
    assert (await shop.post("/checkout", json=data)).json()["url"] == url
    assert len(await payments.list_pending()) == 1
    now = datetime.now(UTC)
    assert not await stars.approve(
        user.telegram_id, payload=payload, currency="XTR", amount=500, course_enabled=True, now=now
    )
    client = FakeRobokassaClient()
    service = RobokassaService(session, client)
    assert await service.sync_pending_payments(now=now) == 0
    assert user.subscription_status == SubscriptionStatus.NONE
    client.statuses[order.id] = "paid"
    assert await service.sync_pending_payments(now=now) == 1
    assert await service.sync_pending_payments(now=now) == 0
    assert user.activation_deadline_at == now + 14 * DAY
    history = SubscriptionRepository(session)
    period, = await history.list_for_user(user.id)
    assert period.source == SubscriptionSource.ROBOKASSA
    assert period.payment_reference == str(order.id)
    await CoursePassService(session).activate(user.id, now=now + 5 * DAY)
    assert user.subscription_expires_at == now + 35 * DAY
    assert (await shop.post("/checkout", json=data)).json()["action"] is None
    assert not await payments.list_pending()


@pytest.mark.parametrize("cohort", ["retained", "returning"])
async def test_no_sale_to_preserved_or_still_paid_accounts(shop, session, cohort):
    user = await UserRepository(session).get_or_register(77771)
    user.course_cohort = cohort
    if cohort == "returning":
        user.subscription_status = SubscriptionStatus.ACTIVE
        user.subscription_expires_at = datetime.now(UTC) + DAY
        user.return_offer_at = datetime.now(UTC) - DAY
    await session.commit()
    response = await shop.post("/checkout", json={"login": login(user.telegram_id), "action": "first"})
    assert response.status_code == 200 and not response.json()["url"]
    assert not await PendingPaymentRepository(session).list_pending()


async def test_stars_reservation_blocks_rubles(shop, session):
    user = await UserRepository(session).get_or_register(77772)
    service = StarsService(session)
    payload = await service.issue(user)
    assert await service.approve(
        user.telegram_id, payload=payload, currency="XTR", amount=500,
        course_enabled=True, now=datetime.now(UTC),
    )
    await session.commit()
    response = await shop.post("/checkout", json={"login": login(user.telegram_id), "action": "first"})
    assert response.json()["action"] is None
    assert not await PendingPaymentRepository(session).list_pending()
