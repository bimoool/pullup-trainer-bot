import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import EditMessageReplyMarkup, SendMessage
from aiogram.types import Chat, Message, Update
from aiogram.types import User as TgUser
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import settings
from app.db.models import SubscriptionStatus
from app.db.models_grant import GrantStatus
from app.db.repositories.events import EventRepository
from app.db.repositories.grants import GrantRepository
from app.db.repositories.sales import SalesRepository
from app.db.repositories.users import UserRepository
from app.domain.constants import COURSE_PRICE_XTR
from app.workers.sales import register, send_sales_messages
from tests.test_bot.conftest import make_callback_update

pytestmark = pytest.mark.usefixtures("published_course_terms")

START = datetime(2026, 12, 31, 10, tzinfo=UTC)


@pytest.fixture
async def lead(session, user, monkeypatch):
    monkeypatch.setattr(settings, "paid_course_enabled", True)
    monkeypatch.setattr(settings, "admin_ids", "19202")
    user.paid_course = True
    user.created_at = START
    user.sales_consent_at = START
    await session.commit()
    return user


def messages(bot):
    return [method for method in bot.session.sent_methods if isinstance(method, SendMessage)]


def callbacks(method):
    return [button.callback_data for row in method.reply_markup.inline_keyboard for button in row]


async def tick(bot, session, days=0, hours=0):
    await send_sales_messages(bot, session=session, now=START + timedelta(days=days, hours=hours))


async def test_sales_requires_consent_and_can_stop_from_any_message(bot, dispatcher, session, lead):
    lead.sales_consent_at = None
    await session.commit()
    await tick(bot, session, 1)
    assert not messages(bot)
    await dispatcher.feed_update(
        bot, make_callback_update(telegram_id=lead.telegram_id, data="sales_on"), session=session
    )
    assert lead.sales_consent_at is not None
    lead.sales_consent_at = START
    await session.commit()
    await tick(bot, session, 1)
    assert callbacks(messages(bot)[-1]) == ["course_methods", "sales_off"]
    await dispatcher.feed_update(
        bot, make_callback_update(telegram_id=lead.telegram_id, data="sales_off"), session=session
    )
    assert lead.sales_consent_at is None
    count = len(messages(bot))
    await tick(bot, session, 6)
    assert len(messages(bot)) == count


async def test_sales_schedule_grant_and_no_replay(bot, session, lead):
    for day in (0, 1, 1, 2, 3, 5, 6, 6, 10):
        await tick(bot, session, day)
    notes = messages(bot)
    assert len(notes) == 3
    assert all("sales_off" in callbacks(note) for note in notes)
    assert "grant_apply" not in callbacks(notes[1])
    assert "grant_apply" in callbacks(notes[2])
    assert all(str(COURSE_PRICE_XTR) not in note.text and "⭐" not in note.text for note in notes)
    assert "абзац" in notes[2].text


async def test_worker_skips_quiet_hours_and_missed_stages(bot, session, lead):
    lead.timezone = "Asia/Yekaterinburg"
    await session.commit()
    await tick(bot, session, 3, 6)
    assert not messages(bot)
    await tick(bot, session, 4)
    assert len(messages(bot)) == 1
    assert lead.sales_stage == 2


async def test_no_message_after_flag_off_or_on_grandfathered_account(
    bot, session, lead, monkeypatch
):
    monkeypatch.setattr(settings, "paid_course_enabled", False)
    await tick(bot, session, 1)
    monkeypatch.setattr(settings, "paid_course_enabled", True)
    lead.paid_course = False
    await session.commit()
    await tick(bot, session, 3)
    assert not messages(bot)


async def test_skip_recent_invoice(bot, session, lead):
    invoice = await EventRepository(session).create(
        user_id=lead.id, event_type="course_invoice_issued"
    )
    invoice.created_at = START + timedelta(hours=12)
    await session.commit()
    await tick(bot, session, 1)
    assert not messages(bot)
    await tick(bot, session, 2)
    assert len(messages(bot)) == 1


async def test_purchase_replaces_sales_with_measurement_and_renewal(bot, session, lead):
    lead.subscription_status = SubscriptionStatus.ACTIVE
    lead.activation_deadline_at = START + timedelta(days=14)
    lead.pending_days = 30
    lead.subscription_expires_at = START + timedelta(days=44)
    await session.commit()
    for day in (1, 3, 3, 10, 13):
        await tick(bot, session, day)
    assert len(messages(bot)) == 3
    assert all(callbacks(note) == ["course_measure", "sales_off"] for note in messages(bot))
    assert len({note.text for note in messages(bot)}) == 3
    lead.pending_days = 0
    lead.activation_deadline_at = None
    lead.subscription_expires_at = START + timedelta(days=43)
    await session.commit()
    for day in (14, 30, 40, 41, 42, 43, 45, 50):
        await tick(bot, session, day)
    assert len(messages(bot)) == 5
    assert all(callbacks(note) == ["course_methods", "sales_off"] for note in messages(bot)[-2:])


@pytest.mark.parametrize("error", [TelegramNetworkError, TelegramForbiddenError])
async def test_uncertain_send_does_not_repeat_and_block_stops_chain(
    bot, session, lead, monkeypatch, error
):
    calls = []

    async def fail(*args, **kwargs):
        calls.append(1)
        raise error(method=SendMessage(chat_id=lead.telegram_id, text="stub"), message="test")

    monkeypatch.setattr(bot, "send_message", fail)
    await tick(bot, session, 1)
    await tick(bot, session, 1)
    assert calls == [1]
    assert (lead.sales_consent_at is None) == (error is TelegramForbiddenError)


def test_job_interval():
    scheduler = AsyncIOScheduler()
    register(scheduler, object())
    job = scheduler.get_job("course_sales")
    assert job.trigger.interval == timedelta(minutes=15)
    assert job.max_instances == 1


@pytest.mark.parametrize("admin_ids", ["", "1001"])
async def test_no_grant_when_ineligible(bot, session, lead, monkeypatch, admin_ids):
    monkeypatch.setattr(settings, "admin_ids", admin_ids)
    await tick(bot, session, 6)
    assert not messages(bot)


async def test_pending_grant_stops_sales(bot, session, lead):
    await GrantRepository(session).submit(lead.id, "Хочу тренироваться")
    await session.commit()
    await tick(bot, session, 6)
    assert not messages(bot)


async def test_start_offers_immediate_purchase_and_changes_keyboard(bot, dispatcher, session, lead):
    lead.created_at = datetime.now(UTC)
    lead.sales_consent_at = None
    await session.commit()
    incoming = Message(
        message_id=1,
        date=datetime.now(UTC),
        from_user=TgUser(id=lead.telegram_id, is_bot=False, first_name="Тест"),
        chat=Chat(id=lead.telegram_id, type="private"),
        text="/start",
    )
    await dispatcher.feed_update(bot, Update(update_id=22, message=incoming), session=session)
    assert len(messages(bot)) == 1
    offer = messages(bot)[0]
    assert callbacks(offer) == ["course_methods", "sales_on"]
    assert "14 дней" in offer.text and "без автопродления" in offer.text
    change = make_callback_update(telegram_id=lead.telegram_id, data="sales_on")
    callback = change.callback_query
    clicked = callback.message.model_copy(update={"reply_markup": offer.reply_markup})
    change = change.model_copy(
        update={"callback_query": callback.model_copy(update={"message": clicked})}
    )
    await dispatcher.feed_update(bot, change, session=session)
    update = next(m for m in bot.session.sent_methods if isinstance(m, EditMessageReplyMarkup))
    assert callbacks(update) == ["course_methods", "sales_off"]


async def test_rate_limit_records_outcome_stops_batch_and_preserves_claim(
    bot, session, lead, monkeypatch
):
    second = await UserRepository(session).create(telegram_id=999)
    second.created_at = START
    second.paid_course = True
    second.sales_consent_at = START
    await session.commit()
    calls = []

    async def limited(chat_id, text, **kwargs):
        calls.append(chat_id)
        raise TelegramRetryAfter(
            method=SendMessage(chat_id=chat_id, text=text), message="private detail", retry_after=3600
        )

    with monkeypatch.context() as patch:
        patch.setattr(bot, "send_message", limited)
        await tick(bot, session, 1)
    await session.refresh(lead)
    await session.refresh(second)
    assert calls == [lead.telegram_id]
    until = START + timedelta(days=1, hours=1)
    await send_sales_messages(bot, session=session, now=until - timedelta(seconds=1))
    assert not messages(bot)
    await tick(bot, session, 1, 1)
    await tick(bot, session, 2)  # The 24-hour limit alone no longer prevents a replay.
    assert [m.chat_id for m in messages(bot)] == [second.telegram_id]
    records = await EventRepository(session).list_for_user(lead.id)
    assert sorted(
        (e.event_type, e.payload) for e in records if e.event_type.startswith("course_message_")
    ) == [
        ("course_message_rate_limited", {"key": "strength", "retry_until": until.timestamp()}),
        ("course_message_reserved", {"key": "strength"}),
    ]
    assert lead.sales_consent_at == START


async def test_recheck_after_reservation_records_skip_without_delivery(
    bot, session, lead, monkeypatch
):
    checks = iter([False, True])

    async def blocked(*args, **kwargs):
        return next(checks)

    monkeypatch.setattr(SalesRepository, "blocked", blocked)
    await tick(bot, session, 1)
    await tick(bot, session, 1, 1)
    assert not messages(bot)
    records = await EventRepository(session).list_for_user(lead.id)
    assert sorted(e.event_type for e in records if e.event_type.startswith("course_message_")) == [
        "course_message_reserved",
        "course_message_skipped",
    ]


async def test_failure_does_not_stop_next_recipient(bot, session, lead, monkeypatch):
    second = await UserRepository(session).create(telegram_id=999)
    second.created_at = START
    second.paid_course = True
    second.sales_consent_at = START
    await session.commit()
    send = bot.send_message

    async def fail_first(chat_id, text, **kwargs):
        if chat_id == lead.telegram_id:
            raise TelegramForbiddenError(
                method=SendMessage(chat_id=chat_id, text=text), message="test"
            )
        return await send(chat_id, text, **kwargs)

    monkeypatch.setattr(bot, "send_message", fail_first)
    await tick(bot, session, 1)
    assert [m.chat_id for m in messages(bot)] == [second.telegram_id]
    assert lead.sales_consent_at is None


async def test_concurrent_workers_reserve_only_once(bot, session, lead):
    sessions = async_sessionmaker(session.bind, expire_on_commit=False)
    async with sessions() as first, sessions() as second:
        await asyncio.gather(tick(bot, first, 1), tick(bot, second, 1))
    assert len(messages(bot)) == 1
    records = await EventRepository(session).list_for_user(lead.id)
    assert [event.event_type for event in records].count("course_message_reserved") == 1


async def test_declined_grant_stops_offers_but_later_buyer_can_get_setup(bot, session, lead):
    grants = GrantRepository(session)
    grant = await grants.submit(lead.id, "Хочу тренироваться")
    await grants.close(grant, GrantStatus.DECLINED, now=START + timedelta(days=6))
    await session.commit()
    await tick(bot, session, 7)
    assert not messages(bot)
    lead.subscription_status = SubscriptionStatus.ACTIVE
    lead.pending_days = 30
    lead.activation_deadline_at = START + timedelta(days=22)
    lead.subscription_expires_at = START + timedelta(days=52)
    await session.commit()
    await tick(bot, session, 11)
    assert callbacks(messages(bot)[0]) == ["course_measure", "sales_off"]


async def test_access_deadline_can_pass_before_measurement(bot, session, lead):
    lead.subscription_status = SubscriptionStatus.ACTIVE
    lead.activation_deadline_at = START + timedelta(days=14)
    lead.pending_days = 30
    lead.subscription_expires_at = START + timedelta(days=44)
    await session.commit()
    for day in (10, 13, 14, 15, 20, 42, 44, 46):
        await tick(bot, session, day)
    assert len(messages(bot)) == 4
    assert "Срок программы уже идёт" in messages(bot)[2].text
    assert callbacks(messages(bot)[-1]) == ["course_methods", "sales_off"]
    assert "14 дней" not in messages(bot)[-1].text


async def test_rolling_limit_covers_multiple_stages(bot, session, lead):
    for day in (1, 3, 6):
        await tick(bot, session, day)
    lead.subscription_status = SubscriptionStatus.ACTIVE
    lead.subscription_expires_at = START + timedelta(days=10)
    await session.commit()
    await tick(bot, session, 7)
    assert len(messages(bot)) == 3
    await tick(bot, session, 8)
    assert len(messages(bot)) == 4


@pytest.mark.parametrize("command", ["/start", "/cancel", "/paysupport", "pricing_info", "course_methods", "pay_course"])
async def test_group_never_receives_private_grant_or_payment_details(
    session, dispatcher, lead, bot, command, monkeypatch
):
    from unittest.mock import AsyncMock

    await GrantRepository(session).submit(lead.id, "Test")
    await session.commit()
    create_invoice = AsyncMock(return_value="https://t.me/$test")
    monkeypatch.setattr(bot, "create_invoice_link", create_invoice)
    group = Chat(id=-12021, type="supergroup")
    if command.startswith("/"):
        update = Update(update_id=91, message=Message(
            message_id=1,
            date=datetime.now(UTC),
            from_user=TgUser(id=lead.telegram_id, is_bot=False, first_name="Test"),
            chat=group,
            text=command,
        ))
    else:
        update = make_callback_update(telegram_id=lead.telegram_id, data=command)
        query = update.callback_query
        group_message = query.message.model_copy(update={"chat": group})
        update = update.model_copy(update={"callback_query": query.model_copy(update={"message": group_message})})
    await dispatcher.feed_update(bot, update, session=session)
    assert not messages(bot)
    create_invoice.assert_not_awaited()


@pytest.mark.parametrize("kind", ["paused", "permanent", "awaiting_return"])
async def test_offers_always_allows_opt_out(bot, dispatcher, session, lead, kind, monkeypatch):
    from tests.test_bot.test_winback import offers

    if kind == "paused":
        monkeypatch.setattr(settings, "paid_course_enabled", False)
    elif kind == "permanent":
        lead.subscription_status = SubscriptionStatus.ACTIVE
        lead.subscription_expires_at = None
    else:
        lead.return_offer_at = datetime.now(UTC) + timedelta(days=1)
    note = await offers(bot, dispatcher, session, lead)
    assert note.reply_markup and callbacks(note) == ["sales_off"]
    await dispatcher.feed_update(
        bot, make_callback_update(telegram_id=lead.telegram_id, data="sales_off"), session=session
    )
    assert lead.sales_consent_at is None


async def test_stale_consent_does_not_restore_sale_or_grant_while_pending(
    bot, dispatcher, session, lead
):
    from app.db.models import PendingPaymentProvider
    from app.db.repositories.pending_payments import PendingPaymentRepository
    from tests.test_bot.test_winback import stale_consent

    lead.created_at = datetime.now(UTC) - timedelta(days=8)
    lead.sales_consent_at = None
    await PendingPaymentRepository(session).create(
        user_id=lead.id, provider=PendingPaymentProvider.ROBOKASSA,
        external_order_id="test", days=30, amount_rub=990,
    )
    await session.commit()
    edit = await stale_consent(bot, dispatcher, session, lead)
    assert callbacks(edit) == ["sales_off"]


async def test_old_stars_invoice_does_not_send_new_pitch_during_checkout(bot, session, lead):
    from app.services.stars import CHECKOUT_RESERVATION

    events = EventRepository(session)
    start = START + timedelta(days=3)
    invoice = await events.create(user_id=lead.id, event_type="course_invoice_issued")
    invoice.created_at = START
    approval = await events.create(
        user_id=lead.id, event_type="course_checkout_approved", payload={"invoice_id": invoice.id}
    )
    approval.created_at = start
    await session.commit()
    await send_sales_messages(bot, session=session, now=start + CHECKOUT_RESERVATION)
    assert not messages(bot) and lead.sales_stage == 0
    await send_sales_messages(
        bot, session=session, now=start + CHECKOUT_RESERVATION + timedelta(seconds=1)
    )
    assert len(messages(bot)) == 1 and lead.sales_stage == 2


@pytest.mark.parametrize("cohort", [None, "returning", "unstarted", "retained"])
async def test_bot_offer_delivery_event_excludes_personal_data_and_free_members(
    bot, dispatcher, session, lead, cohort
):
    from tests.test_bot.test_winback import offers

    now = datetime.now(UTC)
    lead.created_at = now - timedelta(days=4)
    lead.course_cohort = cohort
    if cohort in {"returning", "unstarted"}:
        lead.return_offer_at = now - timedelta(days=2)
    lead.sales_consent_at = None
    await offers(bot, dispatcher, session, lead)
    records = await EventRepository(session).list_for_user(lead.id)
    deliveries = [event.payload for event in records if event.event_type == "course_bot_offer_sent"]
    assert deliveries == ([] if cohort == "retained" else [{"segment": cohort or "new"}])
    assert lead.sales_consent_at is None


async def test_active_offer_is_recorded_separately_and_renewal_requires_consent(
    bot, dispatcher, session, lead
):
    from tests.test_bot.test_winback import offers

    now = datetime.now(UTC)
    lead.subscription_status = SubscriptionStatus.ACTIVE
    lead.subscription_expires_at = now + timedelta(days=1)
    lead.sales_consent_at = None
    await offers(bot, dispatcher, session, lead)
    records = await EventRepository(session).list_for_user(lead.id)
    assert [event.payload for event in records if event.event_type == "course_bot_offer_sent"] == [
        {"segment": "renewal"}
    ]
    await send_sales_messages(bot, session=session, now=now.replace(hour=10))
    assert len(messages(bot)) == 1


async def test_failed_offer_delivery_has_no_impression(
    bot, dispatcher, session, lead, monkeypatch
):
    from tests.test_bot.test_winback import offers

    async def unavailable(bot, method, **kwargs):
        raise TelegramNetworkError(method=method, message="test unavailable")

    monkeypatch.setattr(bot.session, "make_request", unavailable)
    with pytest.raises(TelegramNetworkError):
        await offers(bot, dispatcher, session, lead)
    events = await EventRepository(session).list_for_user(lead.id)
    assert not any(event.event_type == "course_bot_offer_sent" for event in events)


async def test_only_same_account_and_invoice_release_stars_sales_pause(session, lead):
    from app.services.sales import payment_pending

    other = await UserRepository(session).create(telegram_id=1012)
    events = EventRepository(session)
    await events.create(
        user_id=lead.id, event_type="course_checkout_approved", payload={"invoice_id": 41}
    )
    for owner, receipt in [
        (other, {"invoice_id": 41}),
        (lead, {"invoice_id": 40}),
        (lead, {"order_id": 41, "provider": "robokassa"}),
    ]:
        await events.create(user_id=owner.id, event_type="course_invoice_paid", payload=receipt)
    assert await payment_pending(session, lead.id, now=datetime.now(UTC))
    await events.create(
        user_id=lead.id, event_type="course_invoice_paid", payload={"invoice_id": 41}
    )
    assert not await payment_pending(session, lead.id, now=datetime.now(UTC))


@pytest.mark.parametrize("returning", [False, True])
@pytest.mark.parametrize("previous", ["none", "old_consent", "unconfirmed"])
async def test_grant_requires_a_sent_offer_in_current_sequence(bot, session, lead, returning, previous):
    if returning:
        lead.course_cohort = "returning"
        lead.return_offer_at = START
    if previous != "none":
        event = await EventRepository(session).create(
            user_id=lead.id,
            event_type="course_message_sent" if previous == "old_consent" else "course_message_unconfirmed",
            payload={"key": "winback_returning_1" if returning else "strength"},
        )
        event.created_at = START + timedelta(days=-1 if previous == "old_consent" else 1)
    await session.commit()
    await tick(bot, session, 6)
    assert not messages(bot)
    assert not lead.sales_last_sent_at


async def test_new_pause_between_selection_and_handoff_skips_claim(bot, session, lead, monkeypatch):
    second = await UserRepository(session).create(telegram_id=998)
    second.created_at = START
    second.sales_consent_at = START
    second.paid_course = True
    await session.commit()
    checks = iter([False, True, True])

    async def paused(self, now):
        return next(checks)

    monkeypatch.setattr(SalesRepository, "rate_limited", paused)
    await tick(bot, session, 1)
    assert not messages(bot)
    events = await EventRepository(session).list_for_user(lead.id)
    assert {e.event_type for e in events} >= {"course_message_reserved", "course_message_skipped"}
    assert second.sales_last_sent_at is None
