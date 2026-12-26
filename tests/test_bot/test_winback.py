from datetime import UTC, datetime, timedelta

import pytest
from aiogram.methods import EditMessageReplyMarkup, SendMessage
from aiogram.types import Chat, Message, Update
from aiogram.types import User as TgUser

from app.bot.handlers.sales import keyboard
from app.config import settings
from app.db.models import SubscriptionStatus
from app.db.models_grant import GrantStatus
from app.db.repositories.baselines import BaselineRepository
from app.db.repositories.grants import GrantRepository
from app.services.sales import Action, grant_available, scheduled_notice
from app.workers.sales import send_sales_messages
from tests.test_bot.conftest import make_callback_update

pytestmark = pytest.mark.usefixtures("published_course_terms")

START = datetime(2026, 12, 31, 10, tzinfo=UTC)
DAY = timedelta(days=1)


@pytest.fixture
async def former(session, user, monkeypatch):
    monkeypatch.setattr(settings, "paid_course_enabled", True)
    monkeypatch.setattr(settings, "admin_ids", "19202")
    user.paid_course = True
    user.course_cohort = "returning"
    user.return_offer_at = START
    user.created_at = START - 100 * DAY
    user.sales_consent_at = START - 30 * DAY
    await session.commit()
    return user


def messages(bot):
    return [method for method in bot.session.sent_methods if isinstance(method, SendMessage)]


def callbacks(method):
    if not method.reply_markup:
        return []
    return [button.callback_data for row in method.reply_markup.inline_keyboard for button in row]


async def offers(bot, dispatcher, session, user):
    await session.commit()
    message = Message(
        message_id=1,
        date=datetime.now(UTC),
        from_user=TgUser(id=user.telegram_id, is_bot=False, first_name="Тест"),
        chat=Chat(id=user.telegram_id, type="private"),
        text="/offers",
    )
    await dispatcher.feed_update(bot, Update(update_id=22, message=message), session=session)
    return messages(bot)[-1]


async def stale_consent(bot, dispatcher, session, user):
    update = make_callback_update(telegram_id=user.telegram_id, data="sales_on")
    query = update.callback_query
    markup = keyboard([Action.BUY, Action.GRANT], enabled=False)
    clicked = query.message.model_copy(update={"reply_markup": markup})
    update = update.model_copy(
        update={"callback_query": query.model_copy(update={"message": clicked})}
    )
    await dispatcher.feed_update(bot, update, session=session)
    return next(m for m in bot.session.sent_methods if isinstance(m, EditMessageReplyMarkup))


async def test_retained_never_sells_or_accepts_old_opt_in(bot, dispatcher, session, former):
    former.course_cohort = "retained"
    former.return_offer_at = None
    former.sales_consent_at = START
    note = await offers(bot, dispatcher, session, former)
    assert "бесплатный навсегда" in note.text
    assert not callbacks(note)
    assert not grant_available(former, START)
    assert scheduled_notice(former, START + DAY) is None
    await send_sales_messages(bot, session=session, now=START + DAY)
    assert messages(bot) == [note]
    former.sales_consent_at = None
    await session.commit()
    assert not callbacks(await stale_consent(bot, dispatcher, session, former))
    assert former.sales_consent_at is None


@pytest.mark.parametrize("cohort", ["unstarted", "returning"])
@pytest.mark.parametrize("history", [None, "baseline", "onboarded", "expired"])
async def test_personal_offer_and_history(bot, dispatcher, session, former, cohort, history):
    now = datetime.now(UTC)
    former.return_offer_at = now - DAY
    former.course_cohort = cohort
    former.sales_consent_at = None
    if history == "baseline":
        await BaselineRepository(session).create(user_id=former.id, performed_at=now - DAY, reps=2)
    elif history == "expired":
        former.subscription_status = SubscriptionStatus.EXPIRED
        former.subscription_expires_at = now - 2 * DAY
    elif history == "onboarded":
        former.onboarding_completed_at = now - DAY
    offer = await offers(bot, dispatcher, session, former)
    assert callbacks(offer) == ["course_methods", "sales_on"]
    expected = "первой тренировки" if cohort == "unstarted" else "История"
    assert expected in offer.text
    assert "⭐" not in offer.text and "₽" not in offer.text
    assert "30 дней" in offer.text and "без автопродления" in offer.text
    assert ("14 дней" in offer.text) == (history is None)
    assert ("сразу после оплаты" in offer.text) == (history is not None)
    assert scheduled_notice(former, now) is None


@pytest.mark.parametrize("status", [SubscriptionStatus.ACTIVE, SubscriptionStatus.TRIAL])
@pytest.mark.parametrize("permanent", [False, True])
async def test_no_buy_or_grant_during_existing_access(
    bot, dispatcher, session, former, status, permanent
):
    now = datetime.now(UTC)
    former.return_offer_at = now - 7 * DAY
    former.subscription_status = status
    former.subscription_expires_at = None if permanent else now + DAY
    former.sales_consent_at = now - 2 * DAY
    note = await offers(bot, dispatcher, session, former)
    assert not {"course_methods", "grant_apply"}.intersection(callbacks(note))
    assert "⭐" not in note.text
    assert not grant_available(former, now)
    assert scheduled_notice(former, now) is None
    assert callbacks(await stale_consent(bot, dispatcher, session, former)) == ["sales_off"]


@pytest.mark.parametrize("cohort", ["unstarted", "returning"])
@pytest.mark.parametrize("latest", ["transition", "consent", "expiry"])
async def test_winback_starts_after_latest_boundary_only_once(bot, session, former, latest, cohort):
    former.course_cohort = cohort
    former.return_offer_at = START if latest == "transition" else START - 10 * DAY
    former.sales_consent_at = START if latest == "consent" else START - 10 * DAY
    former.subscription_expires_at = START if latest == "expiry" else START - 10 * DAY
    former.subscription_status = SubscriptionStatus.TRIAL
    await session.commit()
    for day in (0, 1, 1, 2, 3, 5, 6, 6, 10):
        await send_sales_messages(bot, session=session, now=START + day * DAY)
        assert len(messages(bot)) == sum(day >= stage for stage in [1, 3, 6])
    notes = messages(bot)
    assert [callbacks(note)[0] for note in notes] == ["course_methods", "course_methods", "grant_apply"]
    assert all("14 дней" not in note.text for note in notes)
    assert ("историю" in notes[0].text) == (cohort == "returning")
    assert "автор" in notes[0].text and "30 дней" in notes[0].text
    assert all("⭐" not in n.text and "₽" not in n.text for n in notes)
    assert "абзац" in notes[2].text
    assert scheduled_notice(former, START + 10 * DAY) is None


@pytest.mark.parametrize("latest", ["transition", "expiry"])
async def test_manual_grant_after_six_days_even_without_consent(
    bot, dispatcher, session, former, latest
):
    now = datetime.now(UTC)
    boundary = now - 6 * DAY
    former.sales_consent_at = None
    former.return_offer_at = boundary if latest == "transition" else boundary - DAY
    former.subscription_status = SubscriptionStatus.EXPIRED
    former.subscription_expires_at = boundary if latest == "expiry" else boundary - DAY
    assert not grant_available(former, now - timedelta(seconds=1))
    assert grant_available(former, now)
    assert callbacks(await offers(bot, dispatcher, session, former)) == [
        "course_methods",
        "grant_apply",
        "sales_on",
    ]


@pytest.mark.parametrize("declined", [False, True])
async def test_pending_or_declined_grant_stops_expired_customers(bot, session, former, declined):
    former.subscription_status = SubscriptionStatus.EXPIRED
    former.subscription_expires_at = START - DAY
    grants = GrantRepository(session)
    application = await grants.submit(former.id, "Хочу тренироваться")
    if declined:
        await grants.close(application, GrantStatus.DECLINED, now=START + 6 * DAY)
    await session.commit()
    await send_sales_messages(bot, session=session, now=START + 7 * DAY)
    assert not messages(bot)


async def test_pending_order_supersedes_manual_sales_pitch(bot, dispatcher, session, former):
    from app.services.robokassa import RobokassaService
    from tests.test_services.test_robokassa_service import FakeRobokassaClient

    former.return_offer_at = datetime.now(UTC) - 12 * DAY
    await RobokassaService(session, FakeRobokassaClient()).create_payment_link(former.id)
    note = await offers(bot, dispatcher, session, former)
    assert "повторно" in note.text.lower() and "/paysupport" in note.text
    assert not {"course_methods", "grant_apply"}.intersection(callbacks(note))


def test_unstarted_never_told_to_return():
    from app.db.models import User

    member = User(
        paid_course=True, course_cohort="unstarted", return_offer_at=START,
        sales_consent_at=START, timezone="UTC", subscription_status=SubscriptionStatus.NONE,
    )
    first = scheduled_notice(member, START + DAY)
    assert first and "возвращайся" not in first.text.lower()
