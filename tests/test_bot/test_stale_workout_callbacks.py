"""Expired callback buttons must not open a new workout or a trial without authorisation."""

from datetime import UTC, datetime, timedelta

import pytest
from aiogram.methods import SendMessage

from app.bot.states import FreeWorkoutStates
from app.config import settings
from app.db.models import SubscriptionSource, SubscriptionStatus
from app.db.repositories.workout_sets import WorkoutSetRepository
from app.services.course_pass import CoursePassService
from tests.test_bot.conftest import make_callback_update
from tests.test_bot.test_end_cycle import _make_active_set

pytestmark = pytest.mark.usefixtures("published_course_terms")


@pytest.mark.parametrize(
    "button",
    [
        "free_workout_back:type",
        "free_workout_back:band_list",
        "free_workout_back:new_item_name",
        "qnr_back:birth_date",
        "qnr_back:gender",
        "backdate_back:date",
        "wk_back:block_b",
        "equip_back:type",
        "equip_back:band_list",
        "equip_back:new_item_name",
    ],
)
async def test_back_button_requires_an_active_flow(session, user, bot, dispatcher, button):
    fsm = dispatcher.fsm.get_context(bot=bot, chat_id=user.telegram_id, user_id=user.telegram_id)
    await fsm.clear()
    await dispatcher.feed_update(bot, make_callback_update(telegram_id=user.telegram_id, data=button), session=session)
    assert await fsm.get_state() is None


async def test_back_button_still_works_during_started_free_workout(session, user, bot, dispatcher):
    fsm = dispatcher.fsm.get_context(bot=bot, chat_id=user.telegram_id, user_id=user.telegram_id)
    await fsm.set_state(FreeWorkoutStates.waiting_for_equipment_value)
    await dispatcher.feed_update(
        bot, make_callback_update(telegram_id=user.telegram_id, data="free_workout_back:type"), session=session
    )
    assert await fsm.get_state() == FreeWorkoutStates.waiting_for_equipment_type.state


async def test_expired_paid_course_cannot_start_a_workout_via_end_cycle(session, user, bot, dispatcher):
    user.paid_course = True
    user.subscription_status = SubscriptionStatus.ACTIVE
    user.subscription_expires_at = datetime.now(UTC) - timedelta(hours=1)
    active_id = await _make_active_set(session, user)
    fsm = dispatcher.fsm.get_context(bot=bot, chat_id=user.telegram_id, user_id=user.telegram_id)
    await fsm.clear()
    await dispatcher.feed_update(
        bot, make_callback_update(telegram_id=user.telegram_id, data="end_cycle_confirm"), session=session
    )
    assert await fsm.get_state() is None
    assert (await WorkoutSetRepository(session).get_active_for_user(user.id)).id == active_id


@pytest.mark.parametrize("button", ["show_plan", "backdate_workout", "start_workout", "free_workout_start"])
async def test_old_button_from_removed_account_does_not_open_a_workout(session, bot, dispatcher, button):
    fsm = dispatcher.fsm.get_context(bot=bot, chat_id=5555, user_id=5555)
    await fsm.clear()
    await dispatcher.feed_update(bot, make_callback_update(telegram_id=5555, data=button), session=session)
    assert await fsm.get_state() is None


@pytest.mark.parametrize("button", ["show_plan", "backdate_workout", "start_workout", "free_workout_start"])
async def test_reserved_course_redirects_old_buttons_to_measurement(session, user, bot, dispatcher, monkeypatch, button):
    monkeypatch.setattr(settings, "paid_course_enabled", True)
    user.paid_course = True
    await session.flush()
    await CoursePassService(session).grant(user.id, source=SubscriptionSource.ADMIN_GRANT, now=datetime.now(UTC))
    await dispatcher.feed_update(bot, make_callback_update(telegram_id=user.telegram_id, data=button), session=session)
    actions = {
        action.callback_data
        for method in bot.session.sent_methods
        if isinstance(method, SendMessage) and method.reply_markup
        for row in method.reply_markup.inline_keyboard
        for action in row
    }
    assert "course_measure" in actions and not {"pay_course", "course_methods"}.intersection(actions)
