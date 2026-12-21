"""Preview or apply the one-time course transition under separate release approval."""

import argparse
import asyncio
import json
from dataclasses import asdict
from datetime import datetime

from app.db.base import async_session_factory
from app.services.course_transition import transition_legacy_accounts


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--cutoff", required=True, type=datetime.fromisoformat, help="ISO timestamp with UTC offset"
    )
    parser.add_argument(
        "--apply-fingerprint", help="Apply only a separately reviewed preview at the same cutoff"
    )
    args = parser.parse_args()
    async with async_session_factory.begin() as session:
        summary = await transition_legacy_accounts(
            session,
            cutoff=args.cutoff,
            expected_fingerprint=args.apply_fingerprint,
        )
    print(json.dumps({"applied": args.apply_fingerprint is not None, **asdict(summary)}))


if __name__ == "__main__":
    asyncio.run(main())
