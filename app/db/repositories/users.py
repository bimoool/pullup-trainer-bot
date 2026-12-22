from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.config import settings
from app.db.models import (
    BodyMetric,
    Gender,
    PendingPayment,
    PendingPaymentStatus,
    Subscription,
    SubscriptionSource,
    SubscriptionStatus,
    User,
)
from app.db.repositories.body_metrics import BodyMetricRepository


class UserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, *, telegram_id: int, username: str | None = None) -> User:
        user = User(telegram_id=telegram_id, username=username, paid_course=settings.course_registration_enabled(telegram_id))
        self._session.add(user)
        await self._session.flush()
        return user

    async def get_or_register(self, telegram_id: int) -> User:
        """Bot and Mini App can open simultaneously. Never overwrite an existing account's cohort."""
        user = await self.get_by_telegram_id(telegram_id)
        if user is not None:
            return user
        await self._session.execute(
            insert(User)
            .values(telegram_id=telegram_id, paid_course=settings.course_registration_enabled(telegram_id))
            .on_conflict_do_nothing(index_elements=[User.telegram_id])
        )
        return (await self._session.scalars(select(User).where(User.telegram_id == telegram_id))).one()

    async def legacy_course_accounts(
        self, *, cutoff: datetime, lock: bool
    ) -> list[tuple[User, bool, bool]]:
        """Snapshot only. Stars history is a reconciliation hint, never a contract status."""
        pending = select(PendingPayment.id).where(
            PendingPayment.user_id == User.id, PendingPayment.status == PendingPaymentStatus.PENDING,
        ).exists()
        stars_history = select(Subscription.id).where(
            Subscription.user_id == User.id, Subscription.source == SubscriptionSource.STARS,
        ).exists()
        query = (
            select(User, pending, stars_history)
            .options(load_only(
                User.id, User.paid_course, User.course_cohort, User.return_offer_at,
                User.sales_consent_at, User.subscription_status, User.subscription_expires_at,
            ))
            .where(User.paid_course.is_(False), User.course_cohort.is_(None), User.created_at <= cutoff)
            .order_by(User.id)
        )
        if lock:
            query = query.with_for_update()
        return [(user, pending, stars) for user, pending, stars in await self._session.execute(query)]

    async def get_by_id(self, user_id: int) -> User | None:
        return await self._session.get(User, user_id)

    async def get_by_id_for_update(self, user_id: int) -> User:
        """Строка пользователя под FOR UPDATE (и обновлённая из БД) — для read-modify-write кэша подписки."""
        result = await self._session.execute(
            select(User).where(User.id == user_id).with_for_update().execution_options(populate_existing=True),
        )
        return result.scalar_one()

    async def get_by_telegram_id(self, telegram_id: int) -> User | None:
        result = await self._session.execute(select(User).where(User.telegram_id == telegram_id))
        return result.scalar_one_or_none()

    async def list_onboarded(self) -> list[User]:
        """Пользователи, завершившие анкету — адресаты еженедельной рассылки
        (app/workers/weekly_report.py) и других проактивных уведомлений."""
        result = await self._session.execute(select(User).where(User.onboarding_completed_at.is_not(None)))
        return list(result.scalars().all())

    async def list_all(self) -> list[User]:
        """Для админки (Часть 7) — выборка на фокус-группу 10-20 человек,
        пагинация сознательно не нужна (см. respec)."""
        result = await self._session.execute(select(User).order_by(User.created_at))
        return list(result.scalars().all())

    async def update_profile(
        self,
        user_id: int,
        *,
        weight_kg: Decimal | None = None,
        height_cm: int | None = None,
        gender: Gender | None = None,
        birth_date: date | None = None,
        timezone: str | None = None,
    ) -> User:
        user = await self._session.get_one(User, user_id)
        # Запись веса/роста дописывает замер в историю (issue #270); если
        # значение не изменилось — не плодим дубль (форма шлёт все поля).
        history = BodyMetricRepository(self._session)
        if weight_kg is not None:
            if user.weight_kg != weight_kg:
                await history.add(user_id, BodyMetric.WEIGHT_KG, weight_kg)
            user.weight_kg = weight_kg
        if height_cm is not None:
            if user.height_cm != height_cm:
                await history.add(user_id, BodyMetric.HEIGHT_CM, Decimal(height_cm))
            user.height_cm = height_cm
        if gender is not None:
            user.gender = gender
        if birth_date is not None:
            user.birth_date = birth_date
        if timezone is not None:
            user.timezone = timezone
        await self._session.flush()
        return user

    async def complete_onboarding(self, user_id: int, completed_at: datetime) -> User:
        user = await self._session.get_one(User, user_id)
        user.onboarding_completed_at = completed_at
        await self._session.flush()
        return user

    async def update_subscription_cache(
        self, user_id: int, *, status: SubscriptionStatus, expires_at: datetime | None,
    ) -> User:
        user = await self._session.get_one(User, user_id)
        user.subscription_status = status
        user.subscription_expires_at = expires_at
        await self._session.flush()
        return user

    async def adjust_coins_balance(self, user_id: int, delta: int) -> User:
        user = await self._session.get_one(User, user_id)
        user.coins_balance += delta
        await self._session.flush()
        return user

    async def update_timer_preference(self, user_id: int, *, field: str, value: int) -> User:
        """Персистентная настройка таймера Mini App (issue #59, волна 2;
        sound_volume_percent — issue #90) — field один из
        "rest_seconds_block_a"/"rest_seconds_block_b"/"big_break_seconds"/
        "sound_volume_percent" (валидация значения — в app/web/routes.py,
        здесь только запись одного из полей на месте)."""
        user = await self._session.get_one(User, user_id)
        setattr(user, field, value)
        await self._session.flush()
        return user

    async def update_display_preferences(
        self, user_id: int, *, weight_unit: str | None = None, height_unit: str | None = None,
        theme: str | None = None,
    ) -> User:
        """Единицы/тема Mini App (issue #268); None — не менять поле
        (валидация значений — схема в app/web/schemas.py)."""
        user = await self._session.get_one(User, user_id)
        if weight_unit is not None:
            user.weight_unit = weight_unit
        if height_unit is not None:
            user.height_unit = height_unit
        if theme is not None:
            user.theme_pref = theme
        await self._session.flush()
        return user

    async def set_training_reminder(self, user_id: int, *, enabled: bool, hour: int | None) -> User:
        """Тумблер + локальный час уведомления "сегодня по плану тренировка"
        (issue #100) — оба поля пишутся вместе, не по отдельности как
        update_timer_preference: включение/выключение и смена часа задаются
        одним и тем же экраном (app/bot/handlers/training_reminder.py),
        каждое действие там уже знает актуальное значение обоих полей."""
        user = await self._session.get_one(User, user_id)
        user.training_reminder_enabled = enabled
        user.training_reminder_hour = hour
        await self._session.flush()
        return user

    async def mark_training_reminder_sent(self, user_id: int, sent_date: date | None) -> User:
        user = await self._session.get_one(User, user_id)
        user.training_reminder_last_sent_date = sent_date
        await self._session.flush()
        return user

    async def lock_training_reminder_recipient(self, user_id: int) -> User | None:
        """Refresh preferences and delivery date. A concurrent sender owns a locked row."""
        return await self._session.scalar(
            select(User)
            .where(User.id == user_id, User.onboarding_completed_at.is_not(None))
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )

    async def set_leaderboard_display_name(self, user_id: int, display_name: str | None) -> User:
        """В отличие от update_profile, None здесь валидное значение —
        "стать анонимным" (issue #67), не "пропустить поле" — поэтому
        отдельный метод, а не переиспользование update_profile с его
        семантикой частичного обновления."""
        user = await self._session.get_one(User, user_id)
        user.leaderboard_display_name = display_name
        await self._session.flush()
        return user
