from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db.models import (
    PendingPayment,
    PendingPaymentStatus,
    SubscriptionSource,
    SubscriptionStatus,
    User,
)
from app.db.repositories.pending_payments import PendingPaymentRepository
from app.db.repositories.subscriptions import SubscriptionRepository
from app.db.repositories.users import UserRepository
from app.services.robokassa import SUBSCRIPTION_DAYS, RobokassaAPIError, RobokassaService

NOW = datetime(2026, 1, 1, tzinfo=UTC)


class FakeRobokassaClient:
    """Тестовый двойник RobokassaClientProtocol — реальный Robokassa API в
    тестах не участвует, только наша БД-логика вокруг него.

    Статусы задаются напрямую по inv_id ("paid"/"failed"/"pending" или
    исключение) — эта подделка НЕ проверяет реальные числовые коды
    OpState (100/10), только то, что RobokassaService правильно
    реагирует на каждый из трёх исходов get_operation_state."""

    def __init__(self) -> None:
        self.statuses: dict[int, str | Exception] = {}
        self.built_urls: list[dict] = []

    def build_payment_url(self, *, out_sum: str, inv_id: int, description: str) -> str:
        self.built_urls.append({"out_sum": out_sum, "inv_id": inv_id, "description": description})
        return f"https://auth.robokassa.ru/Merchant/Index.aspx?InvId={inv_id}"

    async def get_operation_state(self, inv_id: int, *, expected_rub: int | None) -> str:
        outcome = self.statuses.get(inv_id, "pending")
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


async def test_create_payment_link_records_pending_payment(session, user: User):
    client = FakeRobokassaClient()
    service = RobokassaService(session, client)

    link = await service.create_payment_link(user.id)

    pending = await PendingPaymentRepository(session).list_pending()
    assert len(pending) == 1
    assert pending[0].external_order_id == str(pending[0].id)
    assert pending[0].days == SUBSCRIPTION_DAYS
    assert pending[0].status == PendingPaymentStatus.PENDING
    assert client.built_urls[0]["inv_id"] == pending[0].id
    assert client.built_urls[0]["out_sum"] == "990.00"
    assert str(pending[0].id) in link


async def test_sync_confirms_paid_order_and_extends_subscription(session, user: User):
    client = FakeRobokassaClient()
    service = RobokassaService(session, client)
    await service.create_payment_link(user.id)
    pending = await PendingPaymentRepository(session).list_pending()
    client.statuses[pending[0].id] = "paid"

    confirmed_count = await service.sync_pending_payments(now=NOW)

    assert confirmed_count == 1
    assert await PendingPaymentRepository(session).list_pending() == []

    updated_user = await UserRepository(session).get_by_id(user.id)
    assert updated_user.subscription_status == SubscriptionStatus.ACTIVE

    subscriptions = await SubscriptionRepository(session).list_for_user(user.id)
    assert subscriptions[0].source == SubscriptionSource.ROBOKASSA
    assert subscriptions[0].payment_reference == str(pending[0].id)


async def test_sync_leaves_still_pending_order_untouched(session, user: User):
    client = FakeRobokassaClient()
    service = RobokassaService(session, client)
    await service.create_payment_link(user.id)  # остаётся "pending" у клиента

    confirmed_count = await service.sync_pending_payments(now=NOW)

    assert confirmed_count == 0
    pending = await PendingPaymentRepository(session).list_pending()
    assert len(pending) == 1
    assert pending[0].status == PendingPaymentStatus.PENDING

    updated_user = await UserRepository(session).get_by_id(user.id)
    assert updated_user.subscription_status == SubscriptionStatus.NONE


async def test_sync_marks_failed_order_without_extending_subscription(session, user: User):
    client = FakeRobokassaClient()
    service = RobokassaService(session, client)
    await service.create_payment_link(user.id)
    pending = await PendingPaymentRepository(session).list_pending()
    client.statuses[pending[0].id] = "failed"

    confirmed_count = await service.sync_pending_payments(now=NOW)

    assert confirmed_count == 0
    assert await PendingPaymentRepository(session).list_pending() == []  # ушёл, но не через confirmed

    updated_user = await UserRepository(session).get_by_id(user.id)
    assert updated_user.subscription_status == SubscriptionStatus.NONE


async def test_sync_processes_multiple_orders_independently(session, user: User):
    client = FakeRobokassaClient()
    service = RobokassaService(session, client)
    await service.create_payment_link(user.id)
    await service.create_payment_link(user.id)
    pending_before = await PendingPaymentRepository(session).list_pending()
    paid_id, still_pending_id = pending_before[0].id, pending_before[1].id
    client.statuses[paid_id] = "paid"
    # still_pending_id остаётся "pending"

    confirmed_count = await service.sync_pending_payments(now=NOW)

    assert confirmed_count == 1
    remaining = await PendingPaymentRepository(session).list_pending()
    assert [p.id for p in remaining] == [still_pending_id]


async def test_sync_skips_payment_with_api_error_without_blocking_others(session, user: User):
    """Ошибка запроса (неверная подпись/конфигурация) по одному платежу не
    должна останавливать проверку остальных pending-заказов в этом же
    проходе — платёж с ошибкой остаётся pending для следующего цикла."""
    client = FakeRobokassaClient()
    service = RobokassaService(session, client)
    await service.create_payment_link(user.id)
    await service.create_payment_link(user.id)
    pending_before = await PendingPaymentRepository(session).list_pending()
    broken_id, paid_id = pending_before[0].id, pending_before[1].id
    client.statuses[broken_id] = RobokassaAPIError(1, "invalid signature")
    client.statuses[paid_id] = "paid"

    confirmed_count = await service.sync_pending_payments(now=NOW)

    assert confirmed_count == 1
    remaining = await PendingPaymentRepository(session).list_pending()
    assert [p.id for p in remaining] == [broken_id]


async def test_provider_error_details_stay_private_and_other_payments_continue(session, user, caplog):
    private_value = "synthetic-private-payment-detail"
    client = FakeRobokassaClient()
    service = RobokassaService(session, client)
    await service.create_payment_link(user.id)
    await service.create_payment_link(user.id)
    pending = await PendingPaymentRepository(session).list_pending()
    client.statuses[pending[0].id] = RobokassaAPIError(1, private_value)
    client.statuses[pending[1].id] = "paid"
    assert await service.sync_pending_payments(now=NOW) == 1
    assert [p.id for p in await PendingPaymentRepository(session).list_pending()] == [pending[0].id]
    assert private_value not in caplog.text
    assert "RobokassaAPIError" in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


async def test_only_matching_legacy_invoice_can_still_clear_without_stored_amount(session, user):
    client = FakeRobokassaClient()
    client.get_operation_state = AsyncMock(return_value="paid")
    service = RobokassaService(session, client)
    await service.create_payment_link(user.id)
    await service.create_payment_link(user.id)
    repo = PendingPaymentRepository(session)
    matched, broken = sorted(await repo.list_pending(), key=lambda row: row.id)
    matched.amount_rub = broken.amount_rub = None
    broken.external_order_id = str(broken.id + 100)
    await session.commit()

    assert await service.sync_pending_payments(now=NOW) == 1
    assert await service.sync_pending_payments(now=NOW) == 0
    client.get_operation_state.assert_awaited_once_with(matched.id, expected_rub=None)
    assert await repo.list_pending() == [broken]
    assert len(await SubscriptionRepository(session).list_for_user(user.id)) == 1


@pytest.mark.parametrize("provider_status", ["paid", "failed"])
async def test_stale_provider_response_cannot_resolve_a_changed_order(session, user, provider_status):
    client = FakeRobokassaClient()
    service = RobokassaService(session, client)
    await service.course_link(user.id, None)
    await session.commit()
    repo = PendingPaymentRepository(session)
    order, = await repo.list_pending()
    sessions = async_sessionmaker(session.bind)

    async def amend_during_request(inv_id, *, expected_rub):
        assert inv_id == order.id and expected_rub == 990
        async with sessions.begin() as writer:
            await writer.execute(update(PendingPayment).where(PendingPayment.id == inv_id).values(amount_rub=950))
        return provider_status

    client.get_operation_state = amend_during_request
    notify = AsyncMock()
    assert await service.sync_pending_payments(now=NOW, on_confirmed=notify) == 0
    assert await repo.list_pending() == [order]
    assert not await SubscriptionRepository(session).list_for_user(user.id)
    notify.assert_not_awaited()


async def test_invalid_nonpositive_order_is_held_without_asking_provider(session, user):
    client = FakeRobokassaClient()
    client.get_operation_state = AsyncMock(return_value="paid")
    service = RobokassaService(session, client)
    await service.course_link(user.id, None)
    repo = PendingPaymentRepository(session)
    order, = await repo.list_pending()
    order.amount_rub = -990
    await session.commit()
    assert await service.sync_pending_payments(now=NOW) == 0
    client.get_operation_state.assert_not_awaited()
    assert await repo.list_pending() == [order]
