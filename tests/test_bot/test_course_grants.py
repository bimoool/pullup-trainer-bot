"""One application per account, private review and the same pass as a Stars purchase."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import settings
from app.db.models import SubscriptionSource, SubscriptionStatus
from app.db.models_grant import GrantStatus
from app.db.repositories.grants import GrantRepository
from app.db.repositories.subscriptions import SubscriptionRepository
from app.domain.constants import COURSE_PRICE_XTR
from app.services.course_pass import CoursePassService
from app.services.grants import GrantService
from app.services.sales import GRANT_DELAY
from app.services.stars import StarsService
from tests.test_bot.conftest import make_callback_update
from tests.test_bot.test_feedback import _message_update

pytestmark = pytest.mark.usefixtures("published_course_terms")

ADMIN = 801920
REASON = "Пока учусь, на подписку не хватает. <я>"


@pytest.fixture
async def applicant(user, session, monkeypatch):
    monkeypatch.setattr(settings, "admin_ids", str(ADMIN))
    monkeypatch.setattr(settings, "paid_course_enabled", True)
    user.paid_course = True
    user.created_at = datetime.now(UTC) - timedelta(days=7)
    await session.commit()
    return user


@pytest.fixture
def feed(dispatcher, bot, session):
    async def dispatch(telegram_id, *, button=None, text=None):
        bot.session.sent_methods.clear()
        if button:
            update = make_callback_update(telegram_id=telegram_id, data=button)
        else:
            update = _message_update(telegram_id=telegram_id, text=text)
        await dispatcher.feed_update(bot, update, session=session)
        return [m for m in bot.session.sent_methods if isinstance(m, SendMessage)]

    return dispatch


async def test_grant_form_private_review_and_activation(applicant, feed, session):
    [prompt] = await feed(applicant.telegram_id, button="grant_apply")
    assert "абзац" in prompt.text
    for invalid in ("Поле\nДругое", " ", "а" * 501):
        [error] = await feed(applicant.telegram_id, text=invalid)
        assert "500" in error.text
    sent = await feed(applicant.telegram_id, text=REASON)
    assert any(msg.chat_id == ADMIN for msg in sent)
    assert all(REASON not in msg.text for msg in sent)
    [pending] = await feed(applicant.telegram_id, button="grant_apply")
    assert "рассмотрении" in pending.text

    [card] = await feed(ADMIN, button="admin_grants")
    assert REASON in card.text and card.parse_mode is None
    approve = card.reply_markup.inline_keyboard[0][0].callback_data
    assert not await feed(applicant.telegram_id, button=approve)
    before = datetime.now(UTC)
    messages = await feed(ADMIN, button=approve)
    [notice] = [msg for msg in messages if msg.chat_id == applicant.telegram_id]
    assert notice.reply_markup.inline_keyboard[0][0].callback_data == "course_measure"
    assert applicant.pending_days == 30
    deadline = applicant.activation_deadline_at
    assert before + timedelta(days=14) <= deadline <= datetime.now(UTC) + timedelta(days=14)
    assert not await feed(ADMIN, button=approve)
    assert applicant.pending_days == 30 and applicant.activation_deadline_at == deadline
    grant = await GrantRepository(session).for_user(applicant.id)
    assert grant.status == GrantStatus.APPROVED and grant.reason is None
    [period] = await SubscriptionRepository(session).list_for_user(applicant.id)
    assert period.source == SubscriptionSource.ADMIN_GRANT
    assert period.started_at == deadline and period.ends_at == deadline + timedelta(days=30)
    baseline = deadline - timedelta(days=5)
    active = await CoursePassService(session).activate(applicant.id, now=baseline)
    assert active.subscription_expires_at == baseline + timedelta(days=30)


async def test_delay_and_expired_subscription_do_not_allow_early_or_repeat_grant(applicant):
    eligible_at = applicant.created_at + GRANT_DELAY
    assert not GrantService.eligible(applicant, now=eligible_at - timedelta(seconds=1))
    assert GrantService.eligible(applicant, now=eligible_at)
    applicant.subscription_status = SubscriptionStatus.EXPIRED
    assert not GrantService.eligible(applicant, now=eligible_at)
    applicant.paid_course = False
    applicant.subscription_status = SubscriptionStatus.NONE
    assert not GrantService.eligible(applicant, now=eligible_at)


async def test_admin_only_decline_clears_text_even_if_notification_fails(
    applicant, session, bot, feed, monkeypatch, caplog
):
    await feed(applicant.telegram_id, button="grant_apply")
    await feed(applicant.telegram_id, text=REASON)
    assert not await feed(applicant.telegram_id, button="admin_grants")
    [card] = await feed(ADMIN, button="admin_grants")
    decline = card.reply_markup.inline_keyboard[0][1].callback_data
    assert not await feed(applicant.telegram_id, button=decline)
    original = bot.session.make_request

    async def blocked(bot, method, timeout=None):
        if isinstance(method, SendMessage) and method.chat_id == applicant.telegram_id:
            raise TelegramForbiddenError(method=method, message=REASON)
        return await original(bot, method, timeout)

    with monkeypatch.context() as patch:
        patch.setattr(bot.session, "make_request", blocked)
        await feed(ADMIN, button=decline)
    assert REASON not in caplog.text
    grant = await GrantRepository(session).for_user(applicant.id)
    assert grant.status == GrantStatus.DECLINED and grant.reason is None
    assert applicant.pending_days == 0
    [notice] = await feed(applicant.telegram_id, button="grant_apply")
    assert "не получилось" in notice.text
    assert await GrantService(session).submit(applicant.id, REASON, now=datetime.now(UTC)) is None


async def test_double_submission_and_competing_reviewers_issue_one_pass(applicant, session):
    factory = async_sessionmaker(session.bind, expire_on_commit=False)

    async def submit():
        async with factory.begin() as db:
            return await GrantService(db).submit(applicant.id, REASON, now=datetime.now(UTC))

    submitted = await asyncio.gather(submit(), submit())
    [grant] = [item for item in submitted if item is not None]

    async def approve():
        async with factory.begin() as db:
            return await GrantService(db).decide(
                grant.id, admin_id=ADMIN, approve=True, now=datetime.now(UTC)
            )

    decisions = await asyncio.gather(approve(), approve())
    assert decisions.count(None) == 1
    [period] = await SubscriptionRepository(session).list_for_user(applicant.id)
    assert period.source == SubscriptionSource.ADMIN_GRANT


async def test_purchase_while_pending_prevents_additional_pass(applicant, session):
    now = datetime.now(UTC)
    request = await GrantService(session).submit(applicant.id, REASON, now=now)
    await CoursePassService(session).grant(
        applicant.id, now=now, source=SubscriptionSource.STARS, payment_reference="test-purchase"
    )
    await GrantService(session).decide(request.id, admin_id=ADMIN, approve=True, now=now)
    assert request.status == GrantStatus.PAID and request.reason is None
    assert applicant.pending_days == 30
    [period] = await SubscriptionRepository(session).list_for_user(applicant.id)
    assert period.source == SubscriptionSource.STARS


async def test_payment_closes_grant_from_mini_app_link_before_review(applicant, session, feed):
    [prompt] = await feed(applicant.telegram_id, text="/start grant")
    assert "абзац" in prompt.text
    await feed(applicant.telegram_id, text=REASON)
    [card] = await feed(ADMIN, button="admin_grants")
    approve = card.reply_markup.inline_keyboard[0][0].callback_data
    stars = StarsService(session)
    payload = await stars.issue(applicant)
    await stars.confirm(
        applicant.telegram_id,
        payload=payload,
        currency="XTR",
        amount=COURSE_PRICE_XTR,
        charge_id="test-payment",
        recurring=False,
        now=datetime.now(UTC),
    )
    await session.commit()
    request = await GrantRepository(session).for_user(applicant.id)
    assert request.status == GrantStatus.PAID and request.reason is None
    assert not await feed(ADMIN, button=approve)
    assert applicant.pending_days == 30


async def test_administrator_cannot_view_reason_in_group_or_after_feature_off(
    applicant, session, bot, dispatcher, monkeypatch, feed
):
    await GrantService(session).submit(applicant.id, REASON, now=datetime.now(UTC))
    update = make_callback_update(telegram_id=ADMIN, data="admin_grants")
    group = update.callback_query.message.chat.model_copy(update={"type": "group", "id": -1})
    message = update.callback_query.message.model_copy(update={"chat": group})
    query = update.callback_query.model_copy(update={"message": message})
    await dispatcher.feed_update(
        bot, update.model_copy(update={"callback_query": query}), session=session
    )
    assert not any(isinstance(msg, SendMessage) for msg in bot.session.sent_methods)
    monkeypatch.setattr(settings, "paid_course_enabled", False)
    assert not await feed(ADMIN, button="admin_grants")


async def test_checkout_in_progress_postpones_grant_until_reservation_expires(
    applicant, session, feed
):
    now = datetime.now(UTC)
    grant = await GrantService(session).submit(applicant.id, REASON, now=now)
    stars = StarsService(session)
    payload = await stars.issue(applicant)
    assert await stars.approve(
        applicant.telegram_id,
        payload=payload,
        currency="XTR",
        amount=COURSE_PRICE_XTR,
        course_enabled=True,
        now=now,
    )
    await session.commit()
    await feed(ADMIN, button=f"grant_approve:{grant.id}")
    assert grant.status == GrantStatus.PENDING and applicant.pending_days == 0
    await GrantService(session).decide(
        grant.id, admin_id=ADMIN, approve=True, now=now + timedelta(minutes=6)
    )
    assert grant.status == GrantStatus.APPROVED and applicant.pending_days == 30


async def test_old_admin_button_cannot_bypass_first_measurement(session, applicant, feed):
    await GrantRepository(session).submit(applicant.id, "Test")
    await session.commit()
    await feed(ADMIN, button=f"admin_grant_days:{applicant.id}")
    await feed(ADMIN, text="30")
    await session.refresh(applicant)
    assert applicant.subscription_status == SubscriptionStatus.NONE
    assert (await GrantRepository(session).for_user(applicant.id)).status == GrantStatus.PENDING


async def test_pending_applicant_can_still_buy_in_private_chat(session, applicant, feed):
    await GrantRepository(session).submit(applicant.id, "Test")
    await session.commit()
    [pending] = await feed(applicant.telegram_id, text="/start")
    assert "рассмотрении" in pending.text
    assert pending.reply_markup.inline_keyboard[0][0].callback_data == "course_methods"


@pytest.mark.parametrize("approve", [True, False])
async def test_excluded_applicant_keeps_pending_grant_until_readmitted(
    applicant, session, monkeypatch, approve
):
    now = datetime.now(UTC)
    grants = GrantService(session)
    application = await grants.submit(applicant.id, REASON, now=now)
    monkeypatch.setattr(settings, "course_pilot_ids", "71554")
    assert await grants.decide(application.id, admin_id=ADMIN, approve=approve, now=now) is None
    assert application.status == GrantStatus.PENDING and application.reason == REASON
    assert applicant.pending_days == 0
    monkeypatch.setattr(settings, "course_pilot_ids", str(applicant.telegram_id))
    assert await grants.decide(application.id, admin_id=ADMIN, approve=approve, now=now)
    assert application.status == (GrantStatus.APPROVED if approve else GrantStatus.DECLINED)
