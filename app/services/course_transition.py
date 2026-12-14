"""One-time classification at the approved switch instant. No notifications or billing."""

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.repositories.users import UserRepository
from app.services.course_loyalty import active_legacy_user_ids, ever_trained_legacy_user_ids


@dataclass(frozen=True)
class TransitionSummary:
    retained: int
    returning: int
    unstarted: int
    fingerprint: str


async def transition_legacy_accounts(
    session: AsyncSession,
    *,
    cutoff: datetime,
    expected_fingerprint: str | None = None,
) -> TransitionSummary:
    """Preview by default. Apply only the reviewed set, leaving all payment records intact."""
    if cutoff.utcoffset() is None or cutoff > datetime.now(UTC):
        raise ValueError("An explicit switch time in the past with a UTC offset is required")
    cutoff = cutoff.astimezone(UTC)
    apply = expected_fingerprint is not None
    if apply and not settings.paid_course_enabled:
        raise ValueError("Enable the paid course before converting existing accounts")

    users = UserRepository(session)
    eligible = await users.legacy_course_accounts(cutoff=cutoff, lock=apply)
    active = set(await active_legacy_user_ids(session, now=cutoff))
    trained = set(await ever_trained_legacy_user_ids(session, now=cutoff))
    digest = hashlib.sha256(cutoff.isoformat().encode())
    counts = {"retained": 0, "returning": 0, "unstarted": 0}
    assignments = []
    for user in eligible:
        cohort = (
            "retained" if user.id in active else "returning" if user.id in trained else "unstarted"
        )
        digest.update(f"\n{user.id}:{cohort}".encode())
        counts[cohort] += 1
        assignments.append((user, cohort))

    summary = TransitionSummary(**counts, fingerprint=digest.hexdigest())
    if apply:
        if summary.fingerprint != expected_fingerprint:
            raise ValueError("Account set changed. Review the current preview before applying")
        # Preserve billing and consent. A training reminder is not permission to send offers.
        for user, cohort in assignments:
            user.paid_course = True
            user.course_cohort = cohort
            user.return_offer_at = None if cohort == "retained" else cutoff
        await session.flush()
    return summary
