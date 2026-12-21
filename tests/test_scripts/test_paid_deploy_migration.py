"""Checks on a disposable pre-course PostgreSQL database with an existing user and order."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from scripts.backfill_multi_program import verify_compatible_database
from tests.test_scripts.test_system_content_migration import (
    REPO_ROOT,
    _alembic,
    _execute,
    _run,
    _scalar,
    scratch_dsn,  # noqa: F401
)


def _rehearsal_sql(name: str):
    source = (REPO_ROOT / "deploy/rehearse-rest01-release.sh").read_text()
    return source.split(f"""cat > "$SQLD/{name}.sql" <<'SQL'\n""", 1)[1].split("\nSQL\n", 1)[0]


async def _snapshot(dsn, queries=None):
    engine = create_async_engine(dsn)
    try:
        async with AsyncSession(engine) as session:
            verification = await verify_compatible_database(session)
            assert verification["verified"] is True, verification["errors"]
            if queries is None:
                queries = list(await session.scalars(text(_rehearsal_sql("course_projection"))))
                count = await session.scalar(text("select count(*) from pg_tables where schemaname='public'"))
                assert len(queries) == count - 1
            return queries, [await session.scalar(text(query)) for query in queries]
    finally:
        await engine.dispose()


def test_additive_course_release_keeps_original_columns_and_rights(scratch_dsn):  # noqa: F811
    dsn = scratch_dsn
    _alembic(dsn, "upgrade", "b5d8e1f3a6c9")
    _run(_execute(dsn, """
        INSERT INTO users (id, telegram_id, timezone, subscription_status, subscription_expires_at)
        VALUES (1001, 9001, 'UTC', 'active', '2027-01-11 10:00+00')
    """))
    _run(_execute(dsn, """
        INSERT INTO subscriptions (user_id, status, source, started_at, ends_at)
        VALUES (1001, 'active', 'robokassa', '2026-12-12 10:00+00', '2027-01-11 10:00+00')
    """))
    _run(_execute(dsn, """
        INSERT INTO pending_payments (user_id, provider, external_order_id, days)
        VALUES (1001, 'robokassa', '123456', 30)
    """))
    projection, before = _run(_snapshot(dsn))
    _alembic(dsn, "upgrade", "head")
    assert _scalar(dsn, (REPO_ROOT / "deploy/course-upgrade-postcheck.sql").read_text()) is True
    assert _run(_snapshot(dsn, projection))[1] == before
    _run(_execute(dsn, "UPDATE users SET paid_course=true"))
    assert _scalar(dsn, (REPO_ROOT / "deploy/course-upgrade-postcheck.sql").read_text()) is False
    _run(_execute(dsn, "UPDATE pending_payments SET days=10"))
    assert _run(_snapshot(dsn, projection))[1] != before
