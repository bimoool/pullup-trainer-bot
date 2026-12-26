import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import AnswerPreCheckoutQuery, SendMessage
from aiogram.types import Update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.bot.handlers.payments_stars import create_course_invoice
from app.bot.states import FeedbackStates, ProfileEditStates
from app.config import settings
from app.db.models import SubscriptionSource, SubscriptionStatus
from app.db.models_grant import GrantStatus
from app.db.repositories.events import EventRepository
from app.db.repositories.grants import GrantRepository
from app.db.repositories.subscriptions import SubscriptionRepository
from app.domain.constants import COURSE_PRICE_XTR
from app.services.course_pass import CoursePassService
from app.services.stars import StarsService
from app.services.subscription import SubscriptionService
from tests.test_bot.conftest import make_callback_update

pytestmark = pytest.mark.usefixtures("published_course_terms")


def payment_update(
    user, payload, *, amount=COURSE_PRICE_XTR, currency="XTR", charge=None, recurring=False
):
    sender = {"id": user.telegram_id, "first_name": "Test", "is_bot": False}
    payment = {"invoice_payload": payload, "total_amount": amount, "currency": currency}
    if charge is None:
        return Update.model_validate(
            {
                "update_id": 41,
                "pre_checkout_query": {"id": "test", "from": sender, **payment},
            }
        )
    return Update.model_validate(
        {
            "update_id": 42,
            "message": {
                "message_id": 11,
                "date": int(datetime.now(UTC).timestamp()),
                "chat": {"id": user.telegram_id, "type": "private"},
                "from": sender,
                "successful_payment": {
                    **payment,
                    "telegram_payment_charge_id": charge,
                    "provider_payment_charge_id": "",
                    "is_recurring": recurring,
                },
            },
        }
    )


@pytest.fixture
def invoice(monkeypatch, bot):
    monkeypatch.setattr(settings, "paid_course_enabled", True)
    method = AsyncMock(return_value="https://t.me/$test")
    monkeypatch.setattr(bot, "create_invoice_link", method)
    return method


async def test_only_explicit_stars_choice_creates_invoice(dispatcher, bot, session, user, invoice):
    user.paid_course = True
    await session.commit()
    update = make_callback_update(telegram_id=user.telegram_id, data="course_methods")
    await dispatcher.feed_update(bot, update, session=session)
    invoice.assert_not_awaited()
    message = next(method for method in bot.session.sent_methods if isinstance(method, SendMessage))
    button = message.reply_markup.inline_keyboard[0][0]
    assert button.callback_data == "pay_course" and "500 ⭐" in button.text
    assert settings.course_seller in message.text
    assert settings.course_offer_url in message.text
    assert settings.course_privacy_url in message.text
    assert "14 дней" in message.text
    events = await EventRepository(session).list_for_user(user.id)
    assert [e.payload for e in events if e.event_type == "course_payment_terms_sent"] == [{"channel": "bot"}]


@pytest.mark.parametrize("button", ["pay_course", "pay_stars"])
async def test_new_user_pays_once_before_measurement(
    dispatcher, bot, session, user, invoice, monkeypatch, button
):
    user.paid_course = True
    await GrantRepository(session).submit(user.id, "Test")
    start = datetime.now(UTC)
    callback = make_callback_update(telegram_id=user.telegram_id, data=button)
    await dispatcher.feed_update(bot, callback, session=session)
    args = invoice.await_args.kwargs
    assert args["currency"] == "XTR"
    assert "14 дней" in args["description"]
    assert args["prices"][0].amount == COURSE_PRICE_XTR
    assert "subscription_period" not in args
    payload = args["payload"]
    query = payment_update(user, payload)
    await dispatcher.feed_update(bot, query, session=session)
    assert isinstance(bot.session.sent_methods[-1], AnswerPreCheckoutQuery)
    assert bot.session.sent_methods[-1].ok
    assert user.subscription_status == SubscriptionStatus.NONE

    # A config change between checkout and delivery must not lose a real charge.
    monkeypatch.setattr(settings, "paid_course_enabled", False)
    message = payment_update(user, payload, charge="one-off")
    await dispatcher.feed_update(bot, message, session=session)
    assert user.pending_days == 30
    assert (
        start + timedelta(days=14)
        <= user.activation_deadline_at
        <= datetime.now(UTC) + timedelta(days=14)
    )
    assert user.subscription_expires_at == user.activation_deadline_at + timedelta(days=30)
    assert not SubscriptionService.is_entitled(user, now=datetime.now(UTC))
    confirmation = bot.session.sent_methods[-1]
    assert confirmation.reply_markup.inline_keyboard[0][0].callback_data == "course_measure"
    grant = await GrantRepository(session).for_user(user.id)
    assert grant.status == GrantStatus.PAID and grant.reason is None

    await dispatcher.feed_update(bot, message, session=session)
    assert user.pending_days == 30
    assert len(await SubscriptionRepository(session).list_for_user(user.id)) == 1
    assert bot.session.sent_methods[-1] is confirmation
    monkeypatch.setattr(settings, "paid_course_enabled", True)
    await dispatcher.feed_update(bot, query, session=session)
    assert not bot.session.sent_methods[-1].ok


async def test_checkout_validates_order_owner_amount_currency_and_enabled_flag(
    dispatcher, bot, session, user, invoice, monkeypatch
):
    from app.db.repositories.users import UserRepository

    user.paid_course = True
    other = await UserRepository(session).create(telegram_id=1012)
    other.paid_course = True
    await create_course_invoice(bot, user, session)
    payload = invoice.await_args.kwargs["payload"]
    for who, link, fields in [
        (user, payload, {"currency": "USD"}),
        (user, payload, {"amount": 1}),
        (other, payload, {}),
        (user, "course:9999999999999999999", {}),
        (user, "course:9999999", {}),
        (user, "subscription:other", {"amount": 900}),
        (user, f"subscription:{user.telegram_id}", {"amount": 900}),
    ]:
        for charge in (None, "bad"):
            update = payment_update(who, link, charge=charge, **fields)
            await dispatcher.feed_update(bot, update, session=session)
            if charge is None:
                assert not bot.session.sent_methods[-1].ok
            assert who.subscription_status == SubscriptionStatus.NONE
    monkeypatch.setattr(settings, "paid_course_enabled", False)
    await dispatcher.feed_update(bot, payment_update(user, payload), session=session)
    assert not bot.session.sent_methods[-1].ok
    with pytest.raises(ValueError):
        await create_course_invoice(bot, user, session)
    assert invoice.await_count == 1


async def test_invoice_timeout_does_not_record_an_open_checkout(
    dispatcher, bot, session, user, invoice
):
    user.paid_course = True
    await session.commit()
    user_id = user.id
    invoice.side_effect = TimeoutError()
    callback = make_callback_update(telegram_id=user.telegram_id, data="pay_course")
    await dispatcher.feed_update(bot, callback, session=session)
    assert bot.session.sent_methods[-1].show_alert
    assert not await EventRepository(session).list_for_user(user_id)


async def test_reject_recurring_receipt_for_one_time_course(
    dispatcher, bot, session, user, invoice
):
    user.paid_course = True
    await create_course_invoice(bot, user, session)
    payload = invoice.await_args.kwargs["payload"]
    receipt = payment_update(user, payload, charge="wrong-period", recurring=True)
    await dispatcher.feed_update(bot, receipt, session=session)
    assert user.subscription_status == SubscriptionStatus.NONE
    assert not await SubscriptionRepository(session).list_for_user(user.id)
    assert "/paysupport" in bot.session.sent_methods[-1].text


async def test_recurring_renewal_outranks_fsm_and_survives_reply_failure(
    dispatcher, bot, session, user, invoice, monkeypatch
):
    # The recurring agreement predates the cutover. Settlement must still work
    # after new legacy invoices have been disabled.
    monkeypatch.setattr(settings, "paid_course_enabled", False)
    callback = make_callback_update(telegram_id=user.telegram_id, data="pay_stars")
    await dispatcher.feed_update(bot, callback, session=session)
    args = invoice.await_args.kwargs
    assert args["subscription_period"] == 30 * 86400
    assert args["prices"][0].amount == 900
    assert args["payload"] == f"subscription:{user.telegram_id}"
    await dispatcher.feed_update(bot, payment_update(user, args["payload"], amount=900), session=session)
    assert bot.session.sent_methods[-1].ok
    monkeypatch.setattr(settings, "paid_course_enabled", True)
    state = dispatcher.fsm.get_context(bot=bot, chat_id=user.telegram_id, user_id=user.telegram_id)
    await state.set_state(ProfileEditStates.waiting_for_weight)
    await session.commit()

    async def unavailable(bot, method, **kwargs):
        assert isinstance(method, SendMessage)
        raise TelegramForbiddenError(method=method, message="test delivery failure")

    monkeypatch.setattr(bot.session, "make_request", unavailable)
    update = payment_update(user, args["payload"], amount=900, charge="renewal", recurring=True)
    await dispatcher.feed_update(bot, update, session=session)
    await session.rollback()
    await session.refresh(user)
    assert user.subscription_status == SubscriptionStatus.ACTIVE
    assert user.pending_days == 0
    assert await state.get_state() == ProfileEditStates.waiting_for_weight
    await state.clear()
    await dispatcher.feed_update(bot, update, session=session)
    assert len(await SubscriptionRepository(session).list_for_user(user.id)) == 1


async def test_paysupport_routes_to_existing_feedback(dispatcher, bot, session, user):
    original = make_callback_update(telegram_id=user.telegram_id, data="any").callback_query
    message = original.message.model_copy(
        update={"from_user": original.from_user, "text": "/paysupport"}
    )
    await dispatcher.feed_update(bot, Update(update_id=44, message=message), session=session)
    state = dispatcher.fsm.get_context(bot=bot, chat_id=user.telegram_id, user_id=user.telegram_id)
    assert await state.get_state() == FeedbackStates.waiting_for_text
    await state.clear()


@pytest.mark.parametrize("unlimited", [False, True])
async def test_grant_or_unlimited_access_blocks_open_invoice_and_new_purchase(
    dispatcher, bot, session, user, invoice, unlimited
):
    user.paid_course = True
    await create_course_invoice(bot, user, session)
    old_query = payment_update(user, invoice.await_args.kwargs["payload"])
    now = datetime.now(UTC)
    if unlimited:
        user.subscription_status = SubscriptionStatus.ACTIVE
        user.subscription_expires_at = None
    else:
        await CoursePassService(session).grant(
            user.id, now=now, source=SubscriptionSource.ADMIN_GRANT
        )
    assert not StarsService.can_purchase(user, now=now)
    await dispatcher.feed_update(bot, old_query, session=session)
    assert not bot.session.sent_methods[-1].ok
    for button in ("pay_stars", "pay_course"):
        callback = make_callback_update(telegram_id=user.telegram_id, data=button)
        await dispatcher.feed_update(bot, callback, session=session)
    assert invoice.await_count == 1
    if unlimited:
        return

    await CoursePassService(session).activate(user.id, now=now)
    assert StarsService.can_purchase(user, now=now)
    await dispatcher.feed_update(bot, old_query, session=session)
    assert not bot.session.sent_methods[-1].ok
    await create_course_invoice(bot, user, session)
    assert "14 дней" not in invoice.await_args.kwargs["description"]
    renewal = payment_update(user, invoice.await_args.kwargs["payload"])
    await dispatcher.feed_update(bot, renewal, session=session)
    assert bot.session.sent_methods[-1].ok


async def test_two_parallel_course_checkouts_only_approve_one(session, user):
    user.paid_course = True
    service = StarsService(session)
    payloads = [await service.issue(user), await service.issue(user)]
    await session.commit()
    sessions = async_sessionmaker(session.bind)
    both_loaded = asyncio.Barrier(2)

    async def checkout(payload):
        async with sessions() as db:
            await both_loaded.wait()
            approved = await StarsService(db).approve(
                user.telegram_id,
                payload=payload,
                currency="XTR",
                amount=COURSE_PRICE_XTR,
                course_enabled=True,
                now=datetime.now(UTC),
            )
            await db.commit()
            return approved

    results = await asyncio.wait_for(asyncio.gather(*(checkout(p) for p in payloads)), timeout=10)
    assert sorted(results) == [False, True]


@pytest.mark.parametrize("button", ["course_methods", "pay_course", "pay_stars"])
async def test_old_buttons_pause_during_approved_stars_checkout(
    dispatcher, bot, session, user, invoice, button
):
    from tests.test_bot.test_winback import callbacks, offers

    user.paid_course = True
    payload = await StarsService(session).issue(user)
    await dispatcher.feed_update(bot, payment_update(user, payload), session=session)
    assert bot.session.sent_methods[-1].ok
    update = make_callback_update(telegram_id=user.telegram_id, data=button)
    await dispatcher.feed_update(bot, update, session=session)
    invoice.assert_not_awaited()
    assert not any(isinstance(method, SendMessage) for method in bot.session.sent_methods)
    note = await offers(bot, dispatcher, session, user)
    assert "повторно" in note.text and "course_methods" not in callbacks(note)
    await dispatcher.feed_update(
        bot, payment_update(user, payload, charge="delivered"), session=session
    )
    assert "course_measure" in callbacks(await offers(bot, dispatcher, session, user))


async def test_miniapp_pauses_for_approved_stars_until_payment(
    dispatcher, bot, session, user, invoice
):
    from tests.test_web.test_subscription import _get_subscription

    user.paid_course = True
    payload = await StarsService(session).issue(user)
    await dispatcher.feed_update(bot, payment_update(user, payload), session=session)
    assert bot.session.sent_methods[-1].ok
    status = await _get_subscription(session, user.telegram_id)
    assert status["payment_pending"] and not status["can_purchase"]
    await dispatcher.feed_update(bot, payment_update(user, payload, charge="delivered"), session=session)
    status = await _get_subscription(session, user.telegram_id)
    assert not status.get("payment_pending")


async def test_course_pilot_pauses_outside_accounts_without_losing_receipts(
    dispatcher, bot, session, user, invoice, monkeypatch
):
    from tests.test_web.test_subscription import _get_subscription

    user.paid_course = True
    payload = await StarsService(session).issue(user)
    await session.commit()
    monkeypatch.setattr(settings, "course_pilot_ids", "71554")
    assert not (await _get_subscription(session, user.telegram_id)).get("can_purchase")
    await dispatcher.feed_update(bot, payment_update(user, payload), session=session)
    assert not bot.session.sent_methods[-1].ok
    await dispatcher.feed_update(bot, payment_update(user, payload, charge="late"), session=session)
    assert user.activation_deadline_at is not None
