"""Synthetic release candidates only. Run the literal installed shell guards against isolated CLI doubles."""

import sys

import pytest

from tests.test_scripts import test_deploy_production_guarded as prod
from tests.test_scripts import test_deploy_staging_guarded as stage

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux guard")
PAID = "df7a9c5b3201"
TREE = "4fd2b0cca8ba12536a7c03d7d011f64c7a431b52"
BASE = "b5d8e1f3a6c9"


@pytest.fixture(params=["staging", "production"])
def guard(request, tmp_path):
    production = request.param == "production"
    module = prod if production else stage
    sandbox = module.sandbox.__wrapped__(tmp_path)
    sandbox.preset(rev=BASE, backfill_applied=1, v2_version=1)

    def invoke(*, preflight=False, **env):
        args = ["preflight"] if preflight else ["apply", prod.TOKEN]
        if not production:
            args = ["preflight", "no"] if preflight else ["dry-run", "yes"]
        return sandbox(module.SHA, *args, **{
            "PROD_EXPECTED_FROM_REV": BASE,
            "PROD_EXPECTED_TO_REV": PAID,
            "MIGRATIONS_TREE": TREE,
            "STUB_HEADS": PAID + " (head)",
            "STUB_TO_REV": PAID,
            **env,
        })

    invoke.production = production
    invoke.sandbox = sandbox
    return invoke


def test_additive_course_upgrade_preserves_existing_data(guard):
    result, log, state = guard(STUB_SHOP_CIDS="ab1122334455", STUB_SHOP_STATE="exited")
    assert result.returncode == 0, result.stderr + result.stdout
    assert state["rev"] == PAID
    assert 0 <= prod.idx(log, "app/db/migrations") < prod.idx(log, "stop app web")
    assert prod.idx(log, "stop app web") < prod.idx(log, "alembic upgrade head")
    assert prod.idx(log, "alembic upgrade head") < prod.idx(log, "up -d --no-build app web")
    assert prod.idx_end(log, "app python scripts/backfill_multi_program.py") == -1
    assert not any("--apply" in line or "paid_course_transition" in line for line in log)
    assert state["v2_version"] == 1
    if guard.production:
        assert 0 < prod.idx(log, "--verify-compatible") < prod.idx(log, "stop app web")
        assert "backfill_mode=verify-compatible" in prod.manifest_of(guard.sandbox).read_text()


@pytest.mark.parametrize("bad", [
    {"MIGRATIONS_TREE": "a" * 40},
    {"CHANGED_COURSE_SQL": "1"},
    {"STUB_SHOP_CIDS": "ab1122334455"},
    {"STUB_SHOP_CIDS": "ab1122334455", "STUB_SHOP_STATE": "exited", "STUB_SHOP_POLICY": "always"},
    {"STUB_SHOP_STATUS_FAIL": "1"},
])
def test_preflight_refuses_unreviewed_migrations_or_unsafe_shop(guard, bad):
    proc, log, state = guard(preflight=True, **bad)
    assert proc.returncode != 0
    assert prod.idx(log, "stop app web") == -1
    assert state["rev"] == BASE


def test_inspect_error_with_partial_output_fails_closed(guard):
    result, log, _ = guard(
        preflight=True, STUB_SHOP_CIDS="ab1122334455", STUB_SHOP_STATE="exited", STUB_SHOP_INSPECT_FAIL="1",
    )
    assert result.returncode != 0 and prod.idx(log, "stop app web") == -1


def test_postcheck_error_with_partial_output_fails_closed(guard):
    result, log, _ = guard(STUB_POSTCHECK_FAIL="1")
    assert result.returncode != 0 and prod.idx(log, "up -d --no-build") == -1


def test_shop_race_stops_before_migration(guard):
    result, log, state = guard(STUB_SHOP_AFTER_STOP="1")
    assert result.returncode != 0 and "shop writer not safely stopped" in result.stderr
    assert 0 <= prod.idx(log, "stop app web")
    assert prod.idx(log, "alembic upgrade head") == -1 and state["rev"] == BASE
    assert prod.idx(log, "up -d --no-build") == -1


def test_changed_rights_after_upgrade_block_restart_and_automatic_rollback(guard):
    result, log, state = guard(STUB_COURSE_DEFAULTS="f")
    assert result.returncode != 0 and "course upgrade changed rights" in result.stderr
    assert state["rev"] == PAID
    assert prod.idx(log, "up -d --no-build") == -1
    assert not any("alembic downgrade" in line for line in log)
    if guard.production:
        assert "do not downgrade" in result.stderr
        assert "ROLLBACK-R3-" not in result.stderr


def test_paid_revisions_are_not_interchangeable(guard):
    guard.sandbox.preset(rev="c9d4e5f6a712")
    proc, log, _ = guard(PROD_EXPECTED_FROM_REV="c9d4e5f6a712")
    assert proc.returncode != 0 and prod.idx(log, "stop app web") == -1


@pytest.mark.parametrize("bad", [
    {"VERIFY_ONLY_FAIL": "1"},
    {"STUB_HEADS": PAID + " (head)\n" + BASE + " (head)"},
    {"PROD_EXPECTED_TO_REV": BASE},
])
def test_production_migration_rejects_bad_runtime_before_stop(tmp_path, bad):
    sandbox = prod.sandbox.__wrapped__(tmp_path)
    sandbox.preset(rev=BASE, backfill_applied=1)
    proc, log, _ = sandbox(
        prod.SHA, "apply", prod.TOKEN, PROD_EXPECTED_FROM_REV=BASE, MIGRATIONS_TREE=TREE, STUB_TO_REV=PAID,
        **{"PROD_EXPECTED_TO_REV": PAID, "STUB_HEADS": PAID + " (head)", **bad},
    )
    assert proc.returncode != 0 and prod.idx(log, "stop app web") == -1


def test_staging_refuses_combined_course_schema_and_data_repair(tmp_path):
    sandbox = stage.sandbox.__wrapped__(tmp_path)
    sandbox.preset(rev=BASE)
    proc, log, _ = sandbox(stage.SHA, "apply", "no", "12,57", MIGRATIONS_TREE=TREE)
    assert proc.returncode != 0 and prod.idx(log, "stop app web") == -1
