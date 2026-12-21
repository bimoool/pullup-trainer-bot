"""Route an enrolled Mini App user to their plan before creating a legacy progression."""

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.repositories.training_plans import TrainingPlanRepository
from app.domain.pullups_v5 import is_v5_state


async def has_active_v56_plan(session: AsyncSession, user_id: int) -> bool:
    plans = TrainingPlanRepository(session)
    plan = await plans.get_for_user(user_id)
    if plan is None:
        return False
    return any(
        inclusion.is_active and is_v5_state(inclusion.progression_state)
        for inclusion in await plans.list_inclusions(plan.id)
    )
