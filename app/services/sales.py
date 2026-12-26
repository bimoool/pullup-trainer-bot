"""One introductory sequence per account. A pass has its own measurement / renewal dates."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.timezones import resolve_timezone
from app.config import settings
from app.db.models import SubscriptionStatus, User
from app.db.repositories.sales import SalesRepository
from app.domain.constants import SUBSCRIPTION_DAYS
from app.services.stars import CHECKOUT_RESERVATION
from app.services.subscription import entitled

GRANT_DELAY = timedelta(days=6)
DAY = timedelta(days=1)


class Action(StrEnum):
    BUY = "course_methods"
    MEASURE = "course_measure"
    GRANT = "grant_apply"


@dataclass(frozen=True)
class Notice:
    key: str
    text: str
    action: Action
    stage: int = 0


async def payment_pending(session: AsyncSession, user_id: int, *, now: datetime) -> bool:
    return await SalesRepository(session).payment_pending(user_id, stars_since=now - CHECKOUT_RESERVATION)


def local_date(user: User, value: datetime) -> str:
    local = value.astimezone(resolve_timezone(user.timezone))
    return local.strftime("%d.%m.%Y %H:%M (UTC%z)")


def access_details(user: User, *, now: datetime) -> str:
    deadline = user.activation_deadline_at
    if user.pending_days and deadline and deadline > now:
        return (
            f"У тебя {user.pending_days} дней тренировок. Сделай первый замер, когда будешь готов. "
            f"Отсчёт начнётся с замера или автоматически {local_date(user, deadline)}, что наступит раньше."
        )
    if user.subscription_expires_at:
        text = f"Доступ до {local_date(user, user.subscription_expires_at)}."
        if user.pending_days:
            text += " Срок уже идёт. Сделай замер, чтобы получить первую тренировку."
        return text
    return "Доступ уже открыт бессрочно."


def return_start(user: User) -> datetime:
    """Keep the original access, including any extension, before counting days."""
    transition = user.return_offer_at
    return max(transition, user.subscription_expires_at or transition)


def grant_available(user: User, now: datetime) -> bool:
    if (
        not user.paid_course
        or user.course_cohort == "retained"
        or not settings.admin_id_list
        or settings.is_admin(user.telegram_id)
        or entitled(user.subscription_status, user.subscription_expires_at, now=now)
    ):
        return False
    if user.return_offer_at is not None:
        return now >= return_start(user) + GRANT_DELAY
    return (
        user.subscription_status == SubscriptionStatus.NONE
        and user.subscription_expires_at is None
        and now >= user.created_at + GRANT_DELAY
    )


def purchase_start(first_pass: bool) -> str:
    if first_pass:
        return (
            "На первый замер есть 14 дней. Твои 30 дней начнутся с замера "
            "или через 14 суток после оплаты, что наступит раньше."
        )
    return "30 дней начнутся сразу после оплаты, без новой отсрочки."


def return_offer(user: User, *, first_pass: bool) -> str:
    opening = (
        "Как насчёт первой тренировки на этой неделе? Если пока ноль, можно начать с резиной."
        if user.course_cohort == "unstarted"
        else "Рад, что ты вернулся! История тренировок на месте. Не нужно сразу повторять рекорд."
    )
    return (
        f"Привет! Я автор Турникмэна. {opening}\n\n"
        "Выбери два дня для турника. Я покажу подходы, отмерю отдых и подберу "
        "следующую нагрузку по твоим результатам.\n\n"
        "Когда вкладываешь свои деньги, бывает проще придерживаться плана. "
        "Твой платёж помогает мне развивать Турникмэна.\n\n"
        f"Один платёж без автопродления. {purchase_start(first_pass)}"
    )


GRANT_INVITATION = (
    "Если сейчас сложно оплатить занятия, можно попросить 30 дней за счёт проекта. "
    "В одном коротком абзаце напиши, почему нужна поддержка. "
    "Не присылай документы и реквизиты. Мы рассмотрим заявку и напишем о решении."
)


def _winback(user: User, now: datetime) -> Notice | None:
    if entitled(user.subscription_status, user.subscription_expires_at, now=now):
        return None
    age = now - max(return_start(user), user.sales_consent_at)
    if age < DAY or age >= 10 * DAY:
        return None
    if age >= GRANT_DELAY:
        if not grant_available(user, now):
            return None
        return Notice("winback_grant", GRANT_INVITATION, Action.GRANT, stage=3)
    if age >= 3 * DAY:
        stage = 2
        text = (
            "Поставь в календарь два занятия с двумя полными днями отдыха между ними. "
            "В выбранный день откроешь план и пойдёшь по подходам.\n\n"
            "30 дней одним платежом, без автопродления."
        )
    else:
        stage = 1
        prompt = (
            "Если пока не получается подтянуться, для первых подходов можно взять резину. "
            "Я покажу, что делать у турника, и отмерю отдых."
            if user.course_cohort == "unstarted"
            else "Я сохранил твою историю тренировок. Что помогало тебе не пропускать занятия раньше? "
            "Давай вернём одно удобное время на этой неделе. Отмечай подходы, чтобы видеть прогресс."
        )
        text = f"Привет, я автор Турникмэна. {prompt}\n\nХочешь открыть программу на 30 дней?"
    return Notice(
        f"winback_{user.course_cohort}_{stage}",
        text,
        Action.BUY,
        stage=stage,
    )


def _intro(user: User, now: datetime) -> Notice | None:
    age = now - user.sales_consent_at
    if age >= 10 * DAY:
        return None
    if age >= GRANT_DELAY:
        if not grant_available(user, now):
            return None
        return Notice("grant", GRANT_INVITATION, Action.GRANT, stage=3)
    if age >= 3 * DAY:
        return Notice(
            "schedule",
            "В какие два дня тебе удобно тренироваться? Например, в понедельник и четверг. "
            "Оставь между занятиями два полных дня отдыха.\n\n"
            "Для первого доступа без замера есть до 14 суток на старт. "
            "До оплаты увидишь, когда начнутся твои 30 дней.",
            Action.BUY,
            stage=2,
        )
    if age >= DAY:
        return Notice(
            "strength",
            "На турнике не придётся угадывать, сколько повторов делать и когда отдыхать. "
            "Я покажу подходы и включу таймер. Даже если пока ноль, начать можно с резиной. "
            "Хочешь открыть программу на 30 дней?",
            Action.BUY,
            stage=1,
        )
    return None


def scheduled_notice(user: User, now: datetime) -> Notice | None:
    """Select the most recent applicable step. Missed steps never pile up."""
    if not user.paid_course or user.sales_consent_at is None or user.course_cohort == "retained":
        return None
    if not 10 <= now.astimezone(resolve_timezone(user.timezone)).hour < 20:
        return None
    if user.return_offer_at is not None:
        return _winback(user, now)
    expires = user.subscription_expires_at
    if expires is None:
        if user.subscription_status == SubscriptionStatus.NONE:
            return _intro(user, now)
        return None
    if user.subscription_status not in (SubscriptionStatus.ACTIVE, SubscriptionStatus.EXPIRED):
        return None
    deadline = user.activation_deadline_at
    if user.pending_days and deadline and now < expires:
        if now >= deadline:
            return Notice(
                f"started:{deadline.isoformat()}",
                f"Срок программы уже идёт. Доступ до {local_date(user, expires)}. "
                "Когда будешь готов, сделай замер, чтобы получить первую тренировку.",
                Action.MEASURE,
            )
        remaining = deadline - now
        prompts = (
            (
                1,
                (
                    "До начала твоего месяца осталось не больше суток. Если сегодня день отдыха, "
                    "сделай замер позже, когда восстановишься."
                ),
            ),
            (
                4,
                (
                    "Есть время выбрать день для замера. Нужен один подход на турнике "
                    "без резины и груза. Запиши только чистые повторы."
                ),
            ),
            (
                11,
                (
                    "Начнём с замера? Отметь, сколько раз получилось подтянуться за один подход. "
                    "Ноль тоже подходит. Турникмэн подберёт стартовую нагрузку."
                ),
            ),
        )
        for days, prompt in prompts:
            if remaining <= days * DAY:
                return Notice(
                    f"measure{days}:{deadline.isoformat()}",
                    f"{prompt}\n\n"
                    f"Если отложишь замер, отсчёт начнётся автоматически {local_date(user, deadline)}.",
                    Action.MEASURE,
                )
        return None
    if timedelta(0) < expires - now <= 3 * DAY:
        return Notice(
            f"renew:{expires.isoformat()}",
            f"Доступ к программе до {local_date(user, expires)}. "
            f"Хочешь продолжить тренировки? Ещё {SUBSCRIPTION_DAYS} дней. "
            "Оставшиеся дни сохранятся. Автоматических списаний нет.",
            Action.BUY,
        )
    if 2 * DAY <= now - expires < 5 * DAY:
        return Notice(
            f"return:{expires.isoformat()}",
            "Хочешь вернуться к турнику? Твои результаты на месте. "
            f"Можно открыть план ещё на {SUBSCRIPTION_DAYS} дней одним платежом. "
            "Срок начнётся сразу после оплаты.",
            Action.BUY,
        )
    return None
