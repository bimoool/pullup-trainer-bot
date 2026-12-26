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
from app.services.grants import CheckoutInProgress, GrantService
from app.services.robokassa import RobokassaService
from app.services.stars import StarsService
from app.web.db import get_session
from app.web.shop import _limiter, app
from tests.test_services.test_robokassa_service import FakeRobokassaClient

pytestmark = pytest.mark.usefixtures("published_course_terms")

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
    _limiter.reset()  # Each isolated database starts with a new buyer, often using the same ID.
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
    from app.db.repositories.events import EventRepository

    events = await EventRepository(session).list_for_user(user.id)
    assert [e.payload for e in events if e.event_type == "course_shop_quote"] == [
        {"kind": "first", "source": "direct"}
    ]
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


async def test_failure_unblocks_a_grant_without_crediting_the_order(shop, session, monkeypatch):
    monkeypatch.setattr(settings, "admin_ids", "88001")
    now = datetime.now(UTC)
    user = await UserRepository(session).get_or_register(77773)
    user.created_at = now - 8 * DAY
    await session.commit()
    grants = GrantService(session)
    application = await grants.submit(user.id, "Test", now=now)
    assert application
    data = {"login": login(user.telegram_id), "action": "first"}
    assert (await shop.post("/checkout", json=data)).json()["url"]
    with pytest.raises(CheckoutInProgress):
        await grants.decide(application.id, admin_id=88001, approve=True, now=now)
    order, = await PendingPaymentRepository(session).list_pending()
    client = FakeRobokassaClient()
    client.statuses[order.id] = "failed"
    assert await RobokassaService(session, client).sync_pending_payments(now=now) == 0
    assert not await SubscriptionRepository(session).list_for_user(user.id)
    assert await grants.decide(application.id, admin_id=88001, approve=True, now=now)
    assert user.activation_deadline_at == now + 14 * DAY


async def test_ruble_renewal_preserves_paid_days(shop, session):
    now = datetime.now(UTC)
    user = await UserRepository(session).get_or_register(77774)
    user.onboarding_completed_at = now - DAY
    user.subscription_status = SubscriptionStatus.ACTIVE
    user.subscription_expires_at = now + 2 * DAY
    await session.commit()
    identity = login(user.telegram_id)
    response = await shop.post("/checkout", json={"login": identity, "action": "first"})
    assert response.json()["action"] == "renew" and not response.json()["url"]
    response = await shop.post("/checkout", json={"login": identity, "action": "renew"})
    assert response.json()["url"]
    order, = await PendingPaymentRepository(session).list_pending()
    client = FakeRobokassaClient()
    client.statuses[order.id] = "paid"
    assert await RobokassaService(session, client).sync_pending_payments(now=now) == 1
    assert user.subscription_expires_at == now + 32 * DAY
    assert user.activation_deadline_at is None


async def test_return_is_read_only_scoped_and_works_after_sales_pause(shop, session, monkeypatch):
    from tests.test_web.test_subscription import _get_subscription

    uid = 77881
    body = {"login": login(uid)}
    await shop.post("/checkout", json={**body, "action": "first"})
    payments = PendingPaymentRepository(session)
    order, = await payments.list_pending()
    sub = await _get_subscription(session, uid)
    assert sub.get("payment_pending") and not sub["can_purchase"]
    page = await shop.get(f"/return?InvId={order.id}&success=1")
    assert page.status_code == 200 and "Проверить оплату" in page.text
    assert "https://t.me/course_test_bot" in page.text
    assert (await shop.post("/status", json={})).status_code == 401
    lookup = {**body, "invoice": str(order.id)}
    assert (await shop.post("/status", json=lookup)).json()["state"] == "pending"
    other = {**lookup, "login": login(77882)}
    assert (await shop.post("/status", json=other)).json()["state"] == "unknown"
    assert await UserRepository(session).get_by_telegram_id(77882) is None
    assert not await SubscriptionRepository(session).list_for_user(order.user_id)
    client = FakeRobokassaClient()
    client.statuses[order.id] = "paid"
    monkeypatch.setattr(settings, "paid_course_enabled", False)
    assert (await shop.post("/checkout", json=body)).status_code == 404
    assert await RobokassaService(session, client).sync_pending_payments(now=datetime.now(UTC)) == 1
    assert (await shop.get("/return")).status_code == 200
    assert (await shop.post("/status", json=lookup)).json()["state"] == "confirmed"
    assert (await shop.post("/status", json={**lookup, "invoice": "999999"})).json()["state"] == "unknown"
    assert len(await SubscriptionRepository(session).list_for_user(order.user_id)) == 1


async def test_resume_does_not_inflate_ruble_invoices(shop, session):
    from app.db.repositories.events import EventRepository

    uid = 77883
    for action in (None, "first", "resume-first"):
        await shop.post("/checkout", json={"login": login(uid), "action": action})
    order, = await PendingPaymentRepository(session).list_pending()
    client = FakeRobokassaClient()
    client.statuses[order.id] = "paid"
    await RobokassaService(session, client).sync_pending_payments(now=datetime.now(UTC))
    events = await EventRepository(session).list_for_user(order.user_id)
    invoices = [e for e in events if e.event_type == "course_rub_invoice_issued"]
    paid = [e for e in events if e.event_type == "course_invoice_paid"]
    assert len(invoices) == len(paid) == 1
    assert invoices[0].payload == paid[0].payload == {
        "provider": "robokassa", "amount_rub": 990, "order_id": order.id,
    }


async def test_sales_require_public_terms_but_service_of_existing_orders_stays_available(shop, monkeypatch):
    monkeypatch.setattr(settings, "course_offer_url", "")
    assert (await shop.get("/return")).status_code == 200
    assert (await shop.get("/")).status_code == 404
    assert (await shop.post("/checkout", json={"login": login(), "action": "first"})).status_code == 404


async def test_shop_pilot_rejects_nonmembers_before_registration(shop, session, monkeypatch):
    monkeypatch.setattr(settings, "course_pilot_ids", "71554")
    assert (await shop.post("/checkout", json={"login": login(), "action": "first"})).status_code == 403
    assert not await PendingPaymentRepository(session).list_pending()
    assert await UserRepository(session).get_by_telegram_id(71555) is None
    assert (await shop.post("/checkout", json={"login": login(71554)})).json()["action"] == "first"


async def test_storefront_discloses_seller_and_terms_before_login(shop, monkeypatch):
    monkeypatch.setattr(settings, "course_seller", "Тест & Спорт")
    page = await shop.get("/")
    assert "Тест &amp; Спорт" in page.text
    assert "https://docs.example.org/course.pdf" in page.text
    assert "https://docs.example.org/privacy.pdf" in page.text
    assert "оферт" in page.text.lower()
    assert "чек" in page.text.lower() and "возврат" in page.text.lower()
    assert "oferta.pdf" not in page.text


async def test_pilot_limits_bot_and_miniapp_before_registration(shop, session, monkeypatch):
    from tests.test_web._v2_client import v2_get
    from tests.test_web.test_subscription import _get_subscription

    monkeypatch.setattr(settings, "course_pilot_ids", "71554")
    users = UserRepository(session)
    for uid, enabled in ((71555, False), (71554, True)):
        hello = (await v2_get(session, uid, "/api/hello")).json()
        assert bool(hello.get("paid_course")) == enabled
        sub = await _get_subscription(session, uid)
        assert bool(sub.get("paid_course")) == enabled
        assert (await users.get_or_register(uid)).paid_course == enabled


@pytest.mark.parametrize(
    "key, value",
    [
        ("robokassa_password_1", "  "),
        ("robokassa_password_2", "  "),
        ("robokassa_merchant_login", "  "),
        ("course_privacy_url", "https://DOCS.example.org/course.pdf"),
        ("course_privacy_url", "https://shop.example.org./privacy.pdf"),
        ("course_privacy_url", "https://docs.example.org/a/../course.pdf"),
        ("course_shop_origin", "https://shop.example.org."),
    ],
)
async def test_bad_store_configuration_blocks_new_sales_only(shop, monkeypatch, key, value):
    monkeypatch.setattr(settings, key, value)
    assert (await shop.get("/health")).status_code == 404
    assert (await shop.post("/checkout", json={"login": login()})).status_code == 404
    expected = 404 if key == "course_shop_origin" else 200
    assert (await shop.get("/return")).status_code == expected
    assert (await shop.post("/status", json={"login": login()})).status_code == expected


async def test_store_host_case_is_ignored_but_origin_is_still_checked(shop, monkeypatch):
    monkeypatch.setattr(settings, "course_shop_origin", "HTTPS://SHOP.Example.org")
    assert (await shop.get("/health")).status_code == 200
    assert (await shop.post("/checkout", json={"login": login()})).status_code == 200
    other = {"Origin": "https://shop.example.org.evil.invalid"}
    assert (await shop.post("/checkout", json={"login": login()}, headers=other)).status_code == 403
    monkeypatch.setattr(settings, "mini_app_url", "https://shop.example.org./mini")
    assert (await shop.get("/health")).status_code == 404


@pytest.mark.parametrize("audience", ["", " ", "all,", "12,,13", "0", "123,broken", "71555,9223372036854775808"])
async def test_invalid_course_audience_fails_closed(shop, monkeypatch, audience):
    monkeypatch.setattr(settings, "course_pilot_ids", audience)
    assert (await shop.get("/health")).status_code == 404
    assert (await shop.post("/checkout", json={"login": login()})).status_code == 404


async def test_course_pilot_does_not_convert_legacy_accounts(shop, session, monkeypatch):
    from app.services.course_transition import transition_legacy_accounts

    monkeypatch.setattr(settings, "course_pilot_ids", "71554")
    cutoff = datetime.now(UTC)
    preview = await transition_legacy_accounts(session, cutoff=cutoff)
    with pytest.raises(ValueError, match="Full rollout"):
        await transition_legacy_accounts(session, cutoff=cutoff, expected_fingerprint=preview.fingerprint)


async def test_emergency_pause_keeps_paid_registration_access_and_status(shop, session, monkeypatch):
    from tests.test_web.test_subscription import _get_subscription

    body = {"login": login(), "action": "first"}
    assert (await shop.post("/checkout", json=body)).json()["url"]
    order, = await PendingPaymentRepository(session).list_pending()
    monkeypatch.setattr(settings, "course_sales_paused", True)
    assert (await shop.post("/checkout", json=body)).status_code == 404
    assert (await UserRepository(session).get_or_register(71556)).paid_course
    assert not (await _get_subscription(session, 71556)).get("can_purchase")
    client = FakeRobokassaClient()
    client.statuses[order.id] = "paid"
    assert await RobokassaService(session, client).sync_pending_payments(now=datetime.now(UTC)) == 1
    assert (await shop.post("/status", json={"login": login(), "invoice": str(order.id)})).json()["state"] == "confirmed"


@pytest.mark.parametrize("source,expected", [("video", "video"), ("profile", "profile"), ("arbitrary", "direct")])
async def test_quote_records_only_fixed_sources(shop, session, source, expected):
    from app.db.repositories.events import EventRepository

    identity = login()
    response = await shop.post(f"/checkout?source={source}", json={"login": identity})
    assert response.status_code == 200 and not response.json()["url"]
    user = await UserRepository(session).get_by_telegram_id(identity["id"])
    events = await EventRepository(session).list_for_user(user.id)
    assert [e.payload for e in events if e.event_type == "course_shop_quote"] == [
        {"kind": "first", "source": expected}
    ]
