from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import SubscriptionSource, SubscriptionStatus, User
from app.db.repositories.subscriptions import SubscriptionRepository
from app.db.repositories.users import UserRepository
from app.domain.constants import TRIAL_DAYS

_ACTIVE_STATUSES = (SubscriptionStatus.TRIAL, SubscriptionStatus.ACTIVE)


def entitled(status: SubscriptionStatus | str | None, expires_at: datetime | None, *, now: datetime) -> bool:
    """THE effective entitlement predicate (#300): users.subscription_status in trial|active AND
    users.subscription_expires_at not passed. users.* is the canonical source for access — the subscriptions table
    is history only and is never read for access. One definition for the product gates (is_entitled) and the
    staging fresh reset's preserve-entitlement check (app/services/qa_fresh_reset.py)."""
    if status is None or SubscriptionStatus(status) not in _ACTIVE_STATUSES:
        return False
    return expires_at is None or expires_at > now


class PaymentOwnerConflict(ValueError):
    """The reference is already credited to a different account."""


class SubscriptionService:
    """Расчёт статуса подписки и поддержание кэша на users.subscription_*.

    users.subscription_status/_expires_at — денормализованный кэш поверх
    истории в subscriptions (решение согласовано на Этапе 2 при утверждении
    схемы). Этот сервис — единственное место, которое обновляет кэш, чтобы
    инвариант "кэш = последняя строка subscriptions" не расползался по коду.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._users = UserRepository(session)
        self._subscriptions = SubscriptionRepository(session)

    async def start_trial(self, user_id: int, *, now: datetime) -> User:
        """Пробный период при завершении онбординга — ГАРАНТИЯ МИНИМУМА, не перезапись (решение владельца
        2026-10-07). Действующий доступ не сокращается и не понижается; история пишется только при реальном
        изменении (на no-op строки в subscriptions нет):

          * нет действующего entitlement (новый / истёкший / none) -> TRIAL на TRIAL_DAYS от now;
          * TRIAL, до конца < TRIAL_DAYS -> срок доводится до now + TRIAL_DAYS (строка-продление триала);
          * TRIAL, до конца >= TRIAL_DAYS -> no-op;
          * ACTIVE (оплата / монеты / выдача админом) и не истёк -> no-op: никогда не понижается до TRIAL и
            не сокращается (даже если до конца меньше TRIAL_DAYS — триал не «доливается» поверх оплаты);
          * бессрочный (expires_at NULL при trial/active) -> no-op.

        Повторный онбординг поэтому идемпотентен относительно более длинного доступа. Строка users блокируется
        (FOR UPDATE), чтобы два параллельных завершения анкеты не записали два триала."""
        user = await self._users.get_by_id_for_update(user_id)
        status, expires_at = user.subscription_status, user.subscription_expires_at
        guaranteed_until = now + timedelta(days=TRIAL_DAYS)
        already_covered = status == SubscriptionStatus.ACTIVE or expires_at is None or expires_at >= guaranteed_until
        if entitled(status, expires_at, now=now) and already_covered:
            return user
        await self._subscriptions.create(
            user_id=user_id,
            status=SubscriptionStatus.TRIAL,
            source=SubscriptionSource.TRIAL,
            started_at=now,
            ends_at=guaranteed_until,
        )
        return await self._users.update_subscription_cache(
            user_id, status=SubscriptionStatus.TRIAL, expires_at=guaranteed_until,
        )

    async def is_processed(
        self,
        user_id: int,
        payment_reference: str,
        *,
        source: SubscriptionSource = SubscriptionSource.STARS,
    ) -> bool:
        """Lock in the same order as extend, including before course activation bookkeeping."""
        await self._users.get_by_id_for_update(user_id)
        return await self._payment_recorded(user_id, source, payment_reference)

    async def _payment_recorded(
        self, user_id: int, source: SubscriptionSource, payment_reference: str
    ) -> bool:
        if not payment_reference.strip():
            raise ValueError("Missing payment reference")
        owner = await self._subscriptions.payment_owner_for_update(source, payment_reference)
        if owner is not None and owner != user_id:
            raise PaymentOwnerConflict("Payment already belongs to another account")
        return owner is not None

    async def extend(
        self,
        user_id: int,
        *,
        now: datetime,
        days: int,
        source: SubscriptionSource,
        payment_reference: str | None = None,
        not_before: datetime | None = None,
    ) -> User:
        """Продлевает доступ — общий путь для Stars, монет и ручной выдачи
        администратором (источник различает их постфактум в истории).

        Новый период стартует от ТЕКУЩЕЙ даты окончания подписки, если она
        ещё не истекла (чтобы продление не сжигало уже оплаченные дни), и
        только иначе — от текущего момента. Это стандартное поведение для
        подписок (как и большинство SaaS), спека явно этого не описывает,
        но не описывает и альтернативы — беру это как разумный дефолт.
        """
        user = await self._users.get_by_id_for_update(user_id)
        if payment_reference is not None and await self._payment_recorded(user_id, source, payment_reference):
            return user
        unbounded = user.subscription_status in _ACTIVE_STATUSES and user.subscription_expires_at is None
        if unbounded and payment_reference is None:
            return user
        started_at = max(now, not_before or now, user.subscription_expires_at or now)
        ends_at = started_at + timedelta(days=days)
        await self._subscriptions.create(
            user_id=user_id,
            status=SubscriptionStatus.ACTIVE,
            source=source,
            started_at=started_at,
            ends_at=ends_at,
            payment_reference=payment_reference,
        )
        if unbounded:
            return user
        return await self._users.update_subscription_cache(
            user_id, status=SubscriptionStatus.ACTIVE, expires_at=ends_at,
        )

    async def activate_via_stars(
        self, user_id: int, *, now: datetime, days: int, payment_reference: str,
    ) -> User:
        return await self.extend(
            user_id, now=now, days=days, source=SubscriptionSource.STARS, payment_reference=payment_reference,
        )

    async def extend_via_coins(self, user_id: int, *, now: datetime, days: int) -> User:
        """Оплата монетами продлевает ДОСТУП, Stars при этом не списываются
        (см. спеку монетизации) — списание самих монет делает
        GamificationService.spend_coins, здесь только продление подписки."""
        return await self.extend(user_id, now=now, days=days, source=SubscriptionSource.COINS)

    async def grant_by_admin(self, user_id: int, *, now: datetime, days: int) -> User:
        return await self.extend(user_id, now=now, days=days, source=SubscriptionSource.ADMIN_GRANT)

    async def refresh_status(self, user_id: int, *, now: datetime) -> User:
        """Ничто не переводит статус в EXPIRED проактивно по истечении
        времени — кэш остаётся TRIAL/ACTIVE, пока кто-то явно не пересчитает
        его. Вызывать перед любой проверкой доступа."""
        user = await self._users.get_by_id_for_update(user_id)
        if (
            user.subscription_status in _ACTIVE_STATUSES
            and user.subscription_expires_at is not None
            and user.subscription_expires_at <= now
        ):
            return await self._users.update_subscription_cache(
                user_id, status=SubscriptionStatus.EXPIRED, expires_at=user.subscription_expires_at,
            )
        return user

    async def has_access(self, user_id: int, *, now: datetime) -> bool:
        user = await self.refresh_status(user_id, now=now)
        return self.is_entitled(user, now=now)

    @staticmethod
    def is_entitled(user: User, *, now: datetime) -> bool:
        """Право на курсовые тренировки, считается из subscription_expires_at на лету (#300), БЕЗ записи кэша и
        без доверия кэшу статуса: кэш может говорить `trial`/`active` после истечения. Единый ответ для
        серверных гейтов v2 (старт курсовой сессии); админ-обхода нет — как в legacy has_access (ADMIN_IDS
        обходят только отдых между тренировками)."""
        if getattr(user, "course_cohort", None) == "retained":
            return True
        if getattr(user, "activation_deadline_at", None) is not None:
            return False
        return entitled(user.subscription_status, user.subscription_expires_at, now=now)
