from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PendingPayment, PendingPaymentProvider, PendingPaymentStatus


class PendingPaymentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self, *, user_id: int, provider: PendingPaymentProvider, external_order_id: str, days: int,
        amount_rub: int | None = None,
    ) -> PendingPayment:
        payment = PendingPayment(
            user_id=user_id, provider=provider, external_order_id=external_order_id, days=days,
            amount_rub=amount_rub,
        )
        self._session.add(payment)
        await self._session.flush()
        return payment

    async def list_pending(self, provider: PendingPaymentProvider | None = None) -> list[PendingPayment]:
        query = select(PendingPayment).where(PendingPayment.status == PendingPaymentStatus.PENDING)
        if provider is not None:
            query = query.where(PendingPayment.provider == provider)
        result = await self._session.execute(query.order_by(PendingPayment.created_at))
        return list(result.scalars().all())

    async def count_pending_robokassa(self, *, created_through: datetime | None = None) -> int:
        query = select(func.count(PendingPayment.id)).where(
            PendingPayment.provider == PendingPaymentProvider.ROBOKASSA,
            PendingPayment.status == PendingPaymentStatus.PENDING,
        )
        if created_through is not None:
            query = query.where(PendingPayment.created_at <= created_through)
        return (await self._session.execute(query)).scalar_one()

    async def open_robokassa_order(self, user_id: int) -> PendingPayment | None:
        """Caller holds the user lock. Do not lock an order in reverse order here."""
        return await self._session.scalar(
            select(PendingPayment)
            .where(
                PendingPayment.user_id == user_id,
                PendingPayment.provider == PendingPaymentProvider.ROBOKASSA,
                PendingPayment.status == PendingPaymentStatus.PENDING,
            )
            .order_by(PendingPayment.id)
            .limit(1)
            .execution_options(populate_existing=True)
        )

    async def course_order_status(
        self, user_id: int, *, prefix: str, invoice_id: int | None
    ) -> PendingPaymentStatus | None:
        query = select(PendingPayment.status).where(
            PendingPayment.user_id == user_id,
            PendingPayment.provider == PendingPaymentProvider.ROBOKASSA,
            PendingPayment.external_order_id.startswith(prefix),
        )
        if invoice_id is not None:
            query = query.where(PendingPayment.id == invoice_id)
        return await self._session.scalar(query.order_by(PendingPayment.id.desc()).limit(1))

    async def pending_for_update(self, payment_id: int) -> PendingPayment | None:
        """A concurrent poll may have resolved the same order during the network call."""
        return await self._session.scalar(
            select(PendingPayment)
            .where(PendingPayment.id == payment_id, PendingPayment.status == PendingPaymentStatus.PENDING)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    async def set_external_order_id(self, payment_id: int, external_order_id: str) -> PendingPayment:
        """Робокасса не выдаёт свой order id заранее — используем id самой
        записи pending_payments как InvId, но узнаём его только после
        создания строки (см. RobokassaService.create_payment_link)."""
        payment = await self._session.get_one(PendingPayment, payment_id)
        payment.external_order_id = external_order_id
        await self._session.flush()
        return payment

    async def mark_confirmed(self, payment_id: int, *, resolved_at: datetime) -> PendingPayment:
        payment = await self._session.get_one(PendingPayment, payment_id)
        payment.status = PendingPaymentStatus.CONFIRMED
        payment.resolved_at = resolved_at
        await self._session.flush()
        return payment

    async def mark_failed(self, payment_id: int, *, resolved_at: datetime) -> PendingPayment:
        payment = await self._session.get_one(PendingPayment, payment_id)
        payment.status = PendingPaymentStatus.FAILED
        payment.resolved_at = resolved_at
        await self._session.flush()
        return payment
