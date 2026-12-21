"""Synthetic manifests, CLI doubles and temporary tables on the test database."""

import hashlib
import sys

import pytest

from tests.test_scripts import test_deploy_production_guarded as prod

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux guard")
BASE = "b5d8e1f3a6c9"
PAID = "df7a9c5b3201"
CID = "acce55123456"


@pytest.fixture
def rollback(tmp_path):
    sandbox = prod.sandbox.__wrapped__(tmp_path)
    backup = tmp_path / "synthetic.dump"
    backup.write_bytes(b"synthetic only")
    digest = hashlib.sha256(backup.read_bytes()).hexdigest()
    backup.with_suffix(".dump.sha256").write_text(f"{digest}  {backup}\n")
    manifest = tmp_path / "candidate.manifest"
    rid = "prod-abcdef0-20261215T000000Z-1"
    manifest.write_text(
        f"run_id={rid}\nprevious_sha={prod.PREV_SHA}\nprevious_alembic={BASE}\n"
        f"project=pullup-trainer-bot\ndir={sandbox.prod}\ncompose_files={sandbox.prod}/docker-compose.yml\n"
        "db_name=pullup\nhealth_url=http://127.0.0.1:8001/health\n"
        "app_image_id=sha256:old-app\nweb_image_id=sha256:old-web\n"
        "app_compose_image=pullup-trainer-bot-app\nweb_compose_image=pullup-trainer-bot-web\n"
        f"backup={backup}\nbackup_sha256={digest}\nbackup_at=2026-12-15T00:00:00Z\nlegacy_counts=10/20/5/3\n"
    )

    def invoke(kind="R3", *, live=PAID, previous=BASE, check=False, **env):
        if previous != BASE:
            manifest.write_text(manifest.read_text().replace(f"previous_alembic={BASE}", f"previous_alembic={previous}"))
        sandbox.preset(rev=live, dump_rev=BASE)
        args = ["check"] if check else ["apply", f"ROLLBACK-{kind}-{rid}"]
        return sandbox(kind, str(manifest), *args, script=prod.ROLLBACK, **env)

    return invoke


@pytest.mark.parametrize(
    "env",
    [
        {"STUB_SHOP_CIDS": CID},
        {"STUB_SHOP_CIDS": CID, "STUB_SHOP_STATE": "restarting"},
        {"STUB_SHOP_CIDS": CID, "STUB_SHOP_STATE": "exited", "STUB_SHOP_POLICY": "always"},
        {"STUB_SHOP_STATUS_FAIL": "1"},
        {"STUB_SHOP_CIDS": "malformed"},
    ],
)
def test_shop_inactive_or_absent_is_mandatory_even_for_r1(rollback, env):
    proc, log, state = rollback("R1", live=BASE, **env)
    assert proc.returncode != 0 and "shop" in proc.stderr
    assert prod.idx(log, "stop app web") == -1 and state["running"]["web"]


@pytest.mark.parametrize("old_image", ["app", "web"])
def test_course_r1_rejects_images_predating_the_pilot_and_pause(rollback, old_image):
    proc, log, state = rollback("R1", previous=PAID, check=True, STUB_LEGACY_IMAGE=old_image)
    assert proc.returncode != 0 and "course sales" in proc.stderr
    assert prod.idx(log, "stop app web") == -1 and state["running"]["web"]


def test_course_r1_can_return_to_a_compatible_pair(rollback):
    proc, _, _ = rollback("R1", previous=PAID, check=True)
    assert proc.returncode == 0, proc.stderr


def test_shop_appearing_after_stop_blocks_restore(rollback):
    proc, log, state = rollback(STUB_SHOP_AFTER_STOP="1")
    assert proc.returncode != 0 and "shop" in proc.stderr
    assert prod.idx(log, "stop app web") >= 0 and prod.idx(log, "createdb") == -1
    assert not state["running"]["app"] and not state["running"]["web"]


@pytest.mark.parametrize("live", ["c9d4e5f6a712", PAID])
@pytest.mark.parametrize("value", ["1", "", "unexpected"])
def test_course_data_or_ambiguous_query_blocks_destructive_restore(rollback, live, value):
    proc, log, state = rollback(live=live, check=True, STUB_PAID_STATE=value)
    assert proc.returncode != 0 and "paid course" in proc.stderr
    assert prod.idx(log, "stop app web") == -1 and state["running"]["app"]


@pytest.mark.parametrize("value", ["0", "7", "unknown"])
def test_restore_needs_inodes_on_database_volume(rollback, value):
    proc, log, state = rollback(STUB_PG_INODES=value)
    assert proc.returncode != 0 and "inode" in proc.stderr
    assert prod.idx(log, "stop app web") == -1 and state["running"]["app"]


def test_prelaunch_rollback_can_leave_a_stopped_shop_off(rollback):
    proc, log, state = rollback(STUB_SHOP_CIDS=CID, STUB_SHOP_STATE="exited")
    assert proc.returncode == 0, proc.stderr
    assert state["swapped"] and state["rev"] == BASE
    assert not any(" up " in line and "shop" in line for line in log)
    assert sum("label=com.docker.compose.service=shop" in line for line in log) >= 4


def test_ambiguous_live_revision_cannot_bypass_course_checks(rollback):
    proc, log, _ = rollback(live=BASE + "\n" + PAID, check=True)
    assert proc.returncode != 0 and "live revision" in proc.stderr
    assert prod.idx(log, "stop app web") == -1


@pytest.fixture(params=["c9d4e5f6a712", PAID])
def paid_query(request):
    """Emit the actual guard's SQL without running any Docker or rollback operations."""
    import subprocess

    live = request.param
    helper = prod.ROLLBACK.read_text().split("require_prelaunch_state() {", 1)[1].split("\n}", 1)[0]
    sql = subprocess.run(
        [
            "bash",
            "-eu",
            "-c",
            (
                'dbq() { printf "%s" "$1" >&3; echo 0; }\n'
                "die() { exit 1; }\n"
                f"check_state() {{{helper}\n}}\n"
                "CUR_REV=$1; check_state 3>&1"
            ),
            "guard-test",
            live,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return live, sql


async def test_literal_r3_guard_query_on_course_schema(test_dsn, paid_query):
    import asyncpg

    live, sql = paid_query
    connection = await asyncpg.connect(test_dsn.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        # Only private, connection-local tables are visible to the extracted query.
        await connection.execute("""
            BEGIN;
            CREATE TEMP TABLE users AS TABLE public.users WITH NO DATA;
            CREATE TEMP TABLE course_grants AS TABLE public.course_grants WITH NO DATA;
            CREATE TEMP TABLE pending_payments AS TABLE public.pending_payments WITH NO DATA;
            SET LOCAL search_path TO pg_temp;
            INSERT INTO users (paid_course, pending_days, sales_stage) VALUES (false, 0, 0);
        """)
        if live != PAID:
            await connection.execute(
                "ALTER TABLE users DROP COLUMN course_cohort, DROP COLUMN return_offer_at"
            )
        assert await connection.fetchval(sql) == 0
        writes = [
            "UPDATE users SET paid_course = true",
            "UPDATE users SET sales_consent_at = now()",
            "INSERT INTO course_grants DEFAULT VALUES",
            "INSERT INTO pending_payments (external_order_id) VALUES ('course:1')",
            "INSERT INTO pending_payments (amount_rub) VALUES (990)",
        ]
        if live == PAID:
            writes.append("UPDATE users SET course_cohort = 'retained'")
        for write in writes:
            await connection.execute("SAVEPOINT scenario")
            await connection.execute(write)
            assert await connection.fetchval(sql) == 1, write
            await connection.execute("ROLLBACK TO SAVEPOINT scenario")
            await connection.execute("RELEASE SAVEPOINT scenario")
    finally:
        await connection.execute("ROLLBACK")
        await connection.close()
