"""One introductory sequence per account. A pass has its own measurement / renewal dates."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from app.bot.timezones import resolve_timezone
from app.config import settings
from app.db.models import SubscriptionStatus, User
from app.domain.constants import COURSE_PRICE_XTR, SUBSCRIPTION_DAYS
from app.services.subscription import entitled

GRANT_DELAY = timedelta(days=6)
DAY = timedelta(days=1)


class Action(StrEnum):
    BUY = "pay_course"
    MEASURE = "course_measure"
    GRANT = "grant_apply"


@dataclass(frozen=True)
class Notice:
    key: str
    text: str
    action: Action
    stage: int = 0


def local_date(user: User, value: datetime) -> str:
    local = value.astimezone(resolve_timezone(user.timezone))
    return local.strftime("%d.%m.%Y %H:%M (UTC%z)")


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


def return_offer(user: User, *, measured: bool) -> str:
    opening = (
        "Как насчёт первой тренировки на этой неделе?"
        if user.course_cohort == "unstarted"
        else "Рад снова тебя видеть! История тренировок сохранилась."
    )
    timing = (
        "30 дней начнутся сразу после оплаты, без новой отсрочки."
        if measured
        else "Условия старта увидишь в счёте до оплаты."
    )
    return (
        f"Привет! Я автор Турникмэна. {opening}\n\n"
        "Я заметил, что бесплатную тренировку легко отложить на потом. "
        "Хочу попробовать другой подход. Когда вкладываешь свои деньги, "
        "бывает проще найти время на занятия. А твоя оплата помогает мне "
        "оплачивать сервер и развивать Турникмэна.\n\n"
        f"Для тебя сейчас <b>{COURSE_PRICE_XTR} ⭐ за 30 дней</b>, ориентир 990 ₽. "
        "Потом планирую 1 500 ⭐, около 3 000 ₽. "
        "Точная стоимость звёзд зависит от способа пополнения.\n\n"
        f"Один платёж без автопродления. {timing}"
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
        return Notice(
            "winback_grant",
            "Если сейчас сложно оплатить занятия, я хочу помочь. "
            "Подай заявку на 30 дней тренировок за счёт проекта. "
            "Напиши в одном абзаце, почему сейчас трудно оплатить программу. "
            "Документы и реквизиты не нужны. Мы рассмотрим заявку и напишем о решении.",
            Action.GRANT,
            stage=3,
        )
    new = user.course_cohort == "unstarted"
    if age >= 3 * DAY:
        prompt = (
            "Когда тебе удобно впервые подойти к турнику? Выбери день и время. "
            "На первой тренировке Турникмэн покажет подходы и отмерит отдых."
            if new
            else "Какой день оставишь для возвращения к турнику? "
            "Если была пауза, не спеши повторять старый рекорд. "
            "Можно спокойно набрать форму шаг за шагом."
        )
        stage = 2
    else:
        prompt = (
            "Я сделал Турникмэна, чтобы было проще начать подтягиваться. "
            "Даже если пока не получается ни разу, можно начать с резины."
            if new
            else "Я сохранил твою историю тренировок. Хочешь вернуться к подтягиваниям? "
            "Для начала выбери два дня в неделю для работы над силой."
        )
        stage = 1
    if stage == 1:
        text = (
            f"Привет, я автор Турникмэна. {prompt}\n\n"
            "Бесплатное занятие легко отложить. Иногда оплаченный месяц помогает придерживаться плана. "
            "А мне твоя поддержка помогает содержать сервер и развивать бота.\n\n"
            f"Для тебя 30 дней за {COURSE_PRICE_XTR} ⭐ (ориентир 990 ₽). "
            "Позже планирую 1 500 ⭐ (около 3 000 ₽). Цена пополнения зависит от способа покупки. "
            "Без автопродления."
        )
    else:
        text = f"{prompt}\n\n30 дней за {COURSE_PRICE_XTR} ⭐ одним платежом без автопродления."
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
        return Notice(
            "grant",
            "Хочешь подтягиваться, но сейчас сложно оплатить программу? "
            "Мы хотим, чтобы спорт был доступен. Опиши ситуацию в одном абзаце без документов "
            "и реквизитов. Мы рассмотрим заявку и напишем о решении.\n\n"
            "Если одобрим грант, у тебя будет до 14 дней на замер и 30 дней тренировок. "
            "Если отложишь замер дольше, отсчёт начнётся автоматически.",
            Action.GRANT,
            stage=3,
        )
    if age >= 3 * DAY:
        return Notice(
            "schedule",
            "Какие два дня на этой неделе ты мог бы выделить на турник? "
            "Поставь их в календарь с двумя полными днями отдыха между занятиями.\n\n"
            f"Месяц с Турникмэном стоит {COURSE_PRICE_XTR} ⭐. "
            "Купить можно сегодня и сделать первый замер позже. "
            "Твои 30 дней начнутся с замера или через 14 дней после оплаты, что наступит раньше.",
            Action.BUY,
            stage=2,
        )
    if age >= DAY:
        return Notice(
            "strength",
            "Хочешь сделать первое подтягивание или прибавить ещё одно? "
            "Начни с двух тренировок в неделю. Турникмэн подберёт нагрузку на силу и объём, "
            "покажет подходы и отмерит отдых. "
            "Запиши, как справился, и получишь цель на следующий раз.\n\n"
            f"30 дней за {COURSE_PRICE_XTR} ⭐ одним платежом. На первый замер есть 14 дней.",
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
                    f"Если отложишь замер, 30 дней начнутся автоматически {local_date(user, deadline)}.",
                    Action.MEASURE,
                )
        return None
    if timedelta(0) < expires - now <= 3 * DAY:
        return Notice(
            f"renew:{expires.isoformat()}",
            f"Доступ к программе до {local_date(user, expires)}. "
            f"Хочешь продолжить тренировки? Ещё {SUBSCRIPTION_DAYS} дней за {COURSE_PRICE_XTR} ⭐. "
            "Оставшиеся дни сохранятся.",
            Action.BUY,
        )
    if 2 * DAY <= now - expires < 5 * DAY:
        return Notice(
            f"return:{expires.isoformat()}",
            "Месяц закончился. Снова есть время для турника? "
            f"Открой программу ещё на {SUBSCRIPTION_DAYS} дней за {COURSE_PRICE_XTR} ⭐.",
            Action.BUY,
        )
    return None
