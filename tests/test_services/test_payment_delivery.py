import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db.models import SubscriptionSource, SubscriptionStatus, User
from app.db.repositories.pending_payments import PendingPaymentRepository
from app.db.repositories.subscriptions import SubscriptionRepository
from app.services.robokassa import RobokassaService
from app.services.subscription import SubscriptionService
from tests.test_services.test_robokassa_service import FakeRobokassaClient

NOW = datetime(2026, 12, 31, 16, tzinfo=UTC)


@pytest.mark.parametrize(("second_charge", "periods"), [("first", 1), ("second", 2)])
async def test_parallel_deliveries_refresh_stale_user_and_credit_once(
    session, user, second_charge, periods
):
    await session.commit()
    sessions = async_sessionmaker(session.bind, expire_on_commit=False)
    both_loaded = asyncio.Barrier(2)

    async def credit(charge):
        async with sessions() as db:
            snapshot = await db.get(User, user.id)
            await both_loaded.wait()
            await SubscriptionService(db).activate_via_stars(
                snapshot.id, now=NOW, days=30, payment_reference=charge
            )
            await db.commit()

    await asyncio.wait_for(asyncio.gather(credit("first"), credit(second_charge)), timeout=10)
    await session.refresh(user)
    assert user.subscription_expires_at == NOW + timedelta(days=30 * periods)
    assert len(await SubscriptionRepository(session).list_for_user(user.id)) == periods


async def test_expiry_check_cannot_overwrite_concurrent_renewal(session, user):
    user.subscription_status = SubscriptionStatus.ACTIVE
    user.subscription_expires_at = NOW
    await session.commit()
    async with async_sessionmaker(session.bind)() as db:
        await SubscriptionService(db).activate_via_stars(
            user.id, now=NOW, days=30, payment_reference="renewal"
        )
        await db.commit()
    assert await SubscriptionService(session).has_access(user.id, now=NOW)
    assert user.subscription_expires_at == NOW + timedelta(days=30)


async def test_extension_preserves_unlimited_access(session, user):
    user.subscription_status = SubscriptionStatus.ACTIVE
    user.subscription_expires_at = None
    await SubscriptionService(session).grant_by_admin(user.id, now=NOW, days=30)
    assert user.subscription_expires_at is None
    await SubscriptionService(session).activate_via_stars(
        user.id, now=NOW, days=30, payment_reference="previously_invoiced"
    )
    assert user.subscription_expires_at is None
    assert len(await SubscriptionRepository(session).list_for_user(user.id)) == 1


async def test_deduplication_is_scoped_to_provider_and_refuses_wrong_owner(session, user):
    service = SubscriptionService(session)
    await service.activate_via_stars(user.id, now=NOW, days=30, payment_reference="12")
    await service.extend(
        user.id, now=NOW, days=30, source=SubscriptionSource.ROBOKASSA, payment_reference="12"
    )
    assert user.subscription_expires_at == NOW + timedelta(days=60)
    other = User(telegram_id=1011)
    session.add(other)
    await session.flush()
    with pytest.raises(ValueError, match="another account"):
        await service.activate_via_stars(other.id, now=NOW, days=30, payment_reference="12")
    assert other.subscription_status == SubscriptionStatus.NONE


async def test_robokassa_commits_before_notification_and_continues_after_timeout(session, user):
    client = FakeRobokassaClient()
    service = RobokassaService(session, client)
    for _ in range(3):
        await service.create_payment_link(user.id)
    await session.commit()
    paid, delayed, next_paid = await PendingPaymentRepository(session).list_pending()
    client.statuses = {paid.id: "paid", delayed.id: TimeoutError(), next_paid.id: "paid"}
    sessions = async_sessionmaker(session.bind)
    notified = []

    async def on_confirmed(order):
        async with sessions() as db:
            receipts = await SubscriptionRepository(db).list_for_user(user.id)
            assert order.external_order_id in {row.payment_reference for row in receipts}
        notified.append(order.id)

    assert await service.sync_pending_payments(now=NOW, on_confirmed=on_confirmed) == 2
    assert notified == [paid.id, next_paid.id]
    assert await PendingPaymentRepository(session).list_pending() == [delayed]
    assert user.subscription_expires_at == NOW + timedelta(days=60)


async def test_robokassa_concurrent_pollers_credit_and_notify_once(session, user):
    client = FakeRobokassaClient()
    await RobokassaService(session, client).create_payment_link(user.id)
    await session.commit()
    both_loaded = asyncio.Barrier(2)
    sessions = async_sessionmaker(session.bind, expire_on_commit=False)
    notify = AsyncMock()

    async def paid(_order, *, expected_rub):
        assert expected_rub == 990
        await both_loaded.wait()
        return "paid"

    client.get_operation_state = paid

    async def poll():
        async with sessions() as db:
            return await RobokassaService(db, client).sync_pending_payments(
                now=NOW, on_confirmed=notify
            )

    counts = await asyncio.wait_for(asyncio.gather(poll(), poll()), timeout=10)
    assert sorted(counts) == [0, 1]
    notify.assert_awaited_once()
    await session.refresh(user)
    assert user.subscription_expires_at == NOW + timedelta(days=30)


async def test_conflicting_order_cannot_block_other_paid_orders(session, user, caplog):
    client = FakeRobokassaClient()
    service = RobokassaService(session, client)
    other = User(telegram_id=1012)
    session.add(other)
    await session.flush()
    await service.create_payment_link(user.id)
    await service.create_payment_link(user.id)
    pending = PendingPaymentRepository(session)
    first, second = sorted(await pending.list_pending(), key=lambda order: order.id)
    await SubscriptionService(session).extend(
        other.id, now=NOW, days=30, source=SubscriptionSource.ROBOKASSA,
        payment_reference=first.external_order_id,
    )
    client.statuses = {first.id: "paid", second.id: "paid"}
    await session.commit()
    notify = AsyncMock()
    assert await service.sync_pending_payments(now=NOW, on_confirmed=notify) == 1
    assert await pending.list_pending() == [first]
    notify.assert_awaited_once_with(second)
    assert user.subscription_expires_at == NOW + timedelta(days=30)
    assert "payment owner conflict" in caplog.text
