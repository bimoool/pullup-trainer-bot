from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db.repositories.pending_payments import PendingPaymentRepository
from app.db.repositories.subscriptions import SubscriptionRepository
from app.services.robokassa import RobokassaService, _parse_operation_state
from app.workers import robokassa_sync
from app.workers.robokassa_sync import (
    JOB_ID,
    SYNC_INTERVAL_MINUTES,
    register,
    sync_robokassa_payments,
)
from tests.test_services.test_robokassa_service import FakeRobokassaClient


def test_register_adds_job_with_expected_interval():
    scheduler = AsyncIOScheduler()
    # add_job только сохраняет kwargs, не вызывает функцию — реальный Bot
    # (с валидным токеном, сетевыми проверками) здесь не нужен.
    dummy_bot = object()

    register(scheduler, dummy_bot)

    job = scheduler.get_job(JOB_ID)

    assert job is not None
    assert job.func is sync_robokassa_payments
    assert job.kwargs == {"bot": dummy_bot}
    assert job.trigger.interval.total_seconds() == SYNC_INTERVAL_MINUTES * 60


@pytest.fixture
def poller(session, monkeypatch):
    client = FakeRobokassaClient()
    sessions = async_sessionmaker(session.bind, expire_on_commit=False)
    monkeypatch.setattr(robokassa_sync, "async_session_factory", sessions)
    monkeypatch.setattr(robokassa_sync, "RobokassaClient", lambda **kwargs: client)
    monkeypatch.setattr(robokassa_sync.settings, "robokassa_merchant_login", "synthetic")
    monkeypatch.setattr(robokassa_sync.settings, "robokassa_password_2", "synthetic")
    monkeypatch.setattr(robokassa_sync.settings, "robokassa_password_1", "")
    monkeypatch.setattr(robokassa_sync.settings, "paid_course_enabled", False)
    return client


async def test_warn_only_about_unresolved_orders_after_two_intervals(
    session, user, monkeypatch, caplog, poller
):
    client = poller
    service = RobokassaService(session, client)
    for _ in range(3):
        await service.create_payment_link(user.id)
    await service.course_link(user.id, None)
    repo = PendingPaymentRepository(session)
    legacy, fresh, resolved, course = sorted(await repo.list_pending(), key=lambda row: row.id)
    now = datetime(2027, 1, 1, 0, 5, tzinfo=UTC)
    monkeypatch.setattr(robokassa_sync, "datetime", Mock(now=Mock(return_value=now)))
    for order in (legacy, resolved, course):
        order.created_at = now - timedelta(minutes=10)
    legacy.amount_rub = None
    fresh.created_at = now - timedelta(minutes=10) + timedelta(microseconds=1)
    client.statuses = {legacy.id: TimeoutError(), resolved.id: "failed"}
    await session.commit()
    bot = AsyncMock()
    await sync_robokassa_payments(bot)
    assert {order.id for order in await repo.list_pending()} == {legacy.id, fresh.id, course.id}
    bot.send_message.assert_not_awaited()
    assert [r.getMessage() for r in caplog.records if r.name == robokassa_sync.__name__] == [
        "robokassa_sync: overdue_pending=2 threshold_minutes=10"
    ]
    assert f"статус платежа {legacy.id}" not in caplog.text
    caplog.clear()
    client.statuses = {legacy.id: "failed", course.id: "failed"}
    await sync_robokassa_payments(bot)
    assert "overdue_pending" not in caplog.text
    assert await repo.list_pending() == [fresh]


async def test_missing_poll_config_halts_provider_requests_but_reports_pending(
    session, user, monkeypatch, caplog, poller
):
    client = poller
    await RobokassaService(session, client).course_link(user.id, None)
    await session.commit()
    client.get_operation_state = AsyncMock(return_value="pending")
    monkeypatch.setattr(robokassa_sync.settings, "robokassa_password_2", "")
    await sync_robokassa_payments(AsyncMock())
    client.get_operation_state.assert_not_awaited()
    assert "polling unavailable pending=1" in caplog.text
    assert len(await PendingPaymentRepository(session).list_pending()) == 1


async def test_amount_mismatch_stays_pending_until_verified_once_while_sales_paused(session, user, poller):
    user.paid_course = True
    await RobokassaService(session, poller).course_link(user.id, None)
    await session.commit()
    pending = PendingPaymentRepository(session)
    order, = await pending.list_pending()
    periods = SubscriptionRepository(session)
    amounts = iter(["1.00", "990.0000"])

    async def verify(inv_id, *, expected_rub):
        assert inv_id == order.id and expected_rub == 990
        return _parse_operation_state(
            "<OperationStateResponse><Result><Code>0</Code></Result>"
            "<State><Code>100</Code></State>"
            f"<Info><OutSum>{next(amounts)}</OutSum></Info></OperationStateResponse>",
            expected_rub=expected_rub,
        )

    poller.get_operation_state = verify
    bot = AsyncMock()
    await sync_robokassa_payments(bot)
    assert await pending.list_pending() == [order]
    assert not await periods.list_for_user(user.id)
    bot.send_message.assert_not_awaited()

    await sync_robokassa_payments(bot)
    await sync_robokassa_payments(bot)
    assert not await pending.list_pending()
    period, = await periods.list_for_user(user.id)
    assert period.payment_reference == str(order.id)
    assert period.ends_at - period.started_at == timedelta(days=30)
    bot.send_message.assert_awaited_once()
    confirmation = bot.send_message.await_args.args[1]
    assert "начнётся с замера" in confirmation and "UTC+" in confirmation
