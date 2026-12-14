from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Event


class EventRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, *, user_id: int, event_type: str, payload: dict | None = None) -> Event:
        event = Event(user_id=user_id, event_type=event_type, payload=payload or {})
        self._session.add(event)
        await self._session.flush()
        return event

    async def course_invoice(self, user_id: int, invoice_id: int) -> Event | None:
        return await self._session.scalar(
            select(Event).where(
                Event.id == invoice_id,
                Event.user_id == user_id,
                Event.event_type == "course_invoice_issued",
            )
        )

    async def course_checkout_in_progress(self, user_id: int, *, since: datetime) -> bool:
        """Check under the user lock. Another link must not start a parallel checkout."""
        checking_out = select(Event.id).where(
            Event.user_id == user_id,
            Event.event_type == "course_checkout_approved",
            Event.created_at >= since,
        )
        return bool(await self._session.scalar(select(checking_out.exists())))

    async def list_for_user(self, user_id: int, *, limit: int = 100) -> list[Event]:
        result = await self._session.execute(
            select(Event).where(Event.user_id == user_id).order_by(Event.created_at.desc()).limit(limit),
        )
        return list(result.scalars().all())

    async def list_since(self, after_id: int, *, limit: int) -> list[Event]:
        """Все события с id > after_id, по возрастанию id, ограничено limit
        (app/workers/sheets_sync.py — выгружает страницами, чтобы один
        цикл синка не пытался утащить неограниченный бэклог одним батчем)."""
        result = await self._session.execute(
            select(Event).where(Event.id > after_id).order_by(Event.id).limit(limit),
        )
        return list(result.scalars().all())
