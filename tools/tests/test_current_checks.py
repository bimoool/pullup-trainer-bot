"""Release gates must distinguish superseded attempts from current failing checks."""

import sys
import unittest
from copy import deepcopy
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import guarded_comment_dispatch as dispatch

from tools.tests.check_fixtures import SHA, CheckAPI


class CurrentCheckTests(unittest.TestCase):
    def carried_success(self):
        # A partial rerun exposes only the new check in filter=latest, but both
        # jobs have the original execution interval, steps and distinct IDs.
        api = CheckAPI()
        current = api.add("ruff", run_id=101, job_id=2001, attempt=2)
        original, copy = api.jobs[101]
        for job, check in zip((original, copy), (api.checks[0], current)):
            job["completed_at"] = check["completed_at"] = "2026-11-10T12:00:30Z"
            job["steps"] = [{"name": "lint", "status": "completed", "conclusion": "success"}]
        original["created_at"] = "2026-11-10T11:59:59Z"
        copy["created_at"] = "2026-11-10T12:05:00Z"
        archive = deepcopy(api.checks)
        api.checks.pop(0)

        def read(method, path):
            if "check-runs?filter=all&" in path:
                return {"total_count": len(archive), "check_runs": deepcopy(archive)}
            return api(method, path)

        return read, api, original, copy, archive

    def test_partial_rerun_retains_a_verified_success(self):
        read, *_ = self.carried_success()
        dispatch.green_checks(read, SHA)

    def test_partial_rerun_after_failed_attempt_and_successful_retry(self):
        read, api, old, new, archive = self.carried_success()
        old["run_attempt"], new["run_attempt"] = 2, 3
        api.add(
            "ruff", run_id=101, job_id=999, conclusion="failure", started="2026-11-10T11:50:00Z"
        )
        archive.append(api.checks.pop())
        api.runs[101]["run_attempt"] = 3
        dispatch.green_checks(read, SHA)

    def test_carried_success_requires_both_checks_and_matching_execution(self):
        changes = [
            lambda a, old, new, checks: checks.pop(0),
            lambda a, old, new, checks: checks.pop(),
            lambda a, old, new, checks: checks[0].update(conclusion="failure"),
            lambda a, old, new, checks: checks[-1].update(status="queued"),
            lambda a, old, new, checks: checks[0].update(check_suite={"id": 77}),
            lambda a, old, new, checks: checks[0].update(app={"id": 99}),
            lambda a, old, new, checks: checks[0].update(head_sha="b" * 40),
            lambda a, old, new, checks: checks[0].update(details_url=new["html_url"]),
            lambda a, old, new, checks: old.update(conclusion="cancelled"),
            lambda a, old, new, checks: old.update(run_id=102),
            lambda a, old, new, checks: old.update(head_sha="b" * 40),
            lambda a, old, new, checks: old.update(run_attempt=3),
            lambda a, old, new, checks: old.update(steps=[]),
            lambda a, old, new, checks: old["steps"][0].update(name="other"),
            lambda a, old, new, checks: old.update(completed_at="2026-11-10T12:00:31Z"),
            lambda a, old, new, checks: new.update(created_at=new["completed_at"]),
            lambda a, old, new, checks: old.update(check_run_url=new["check_run_url"]),
            lambda a, old, new, checks: a.checks.pop(),
            lambda a, old, new, checks: a.jobs[101].pop(0),
            lambda a, old, new, checks: old.update(started_at="2026-11-10T11:59:59Z"),
            lambda a, old, new, checks: old.update(created_at="2026-11-10T12:04:00Z"),
            lambda a, old, new, checks: a.runs[101].update(run_attempt=3),
            lambda a, old, new, checks: checks.append(
                dict(checks[-1], id=3001, conclusion="failure", started_at="2026-11-10T12:10:00Z")
            ),
        ]
        for index, change in enumerate(changes):
            with self.subTest(case=index):
                read, *args = self.carried_success()
                change(*args)
                with self.assertRaises(dispatch.Refused):
                    dispatch.green_checks(read, SHA)

    def skipped_check(self, api, name="claude", workflow="claude.yml"):
        # Observed REST check/job metadata on bf0d55fb: a skipped job has no
        # execution interval, and GitHub recorded completion before start.
        check = api.add(
            name,
            run_id=43069619207,
            job_id=130693727248,
            workflow=workflow,
            conclusion="skipped",
            started="2026-11-11T17:35:30Z",
        )
        job = api.jobs[43069619207][0]
        check["completed_at"] = job["completed_at"] = "2026-11-11T17:35:21Z"
        return check, job

    def test_observed_skipped_job_with_completion_before_start_allows_rehearsal_gate(self):
        api = CheckAPI()
        self.skipped_check(api)
        dispatch.green_checks(api, SHA, rehearsal=False)

    def test_only_skipped_jobs_can_have_completion_before_start(self):
        for conclusion in ("success", "failure", "neutral", "cancelled", "timed_out"):
            with self.subTest(conclusion=conclusion):
                api = CheckAPI()
                check, job = self.skipped_check(api)
                check["conclusion"] = job["conclusion"] = conclusion
                with self.assertRaisesRegex(dispatch.Refused, "completion time mismatch"):
                    dispatch.green_checks(api, SHA, rehearsal=False)

    def test_skipped_required_context_still_cannot_satisfy_success_requirement(self):
        api = CheckAPI()
        self.skipped_check(api, "codex-review", "claude-code-review.yml")
        with self.assertRaisesRegex(dispatch.Refused, "required current checks not green"):
            dispatch.green_checks(api, SHA, rehearsal=False)

    def test_skipped_job_retains_timestamp_and_provenance_guards(self):
        changes = [
            lambda c, j: c.update(completed_at="2026-11-11T17:35:22Z"),
            lambda c, j: c.update(started_at="2026-11-11T17:35:31Z"),
            lambda c, j: c.update(head_sha="b" * 40),
            lambda c, j: j.update(head_sha="b" * 40),
            lambda c, j: c.update(check_suite={"id": 99}),
            lambda c, j: j.update(check_run_url="https://other.example/1"),
            lambda c, j: j.update(conclusion="failure"),
        ]
        for change in changes:
            with self.subTest(change=change):
                api = CheckAPI()
                change(*self.skipped_check(api))
                with self.assertRaises(dispatch.Refused):
                    dispatch.green_checks(api, SHA, rehearsal=False)

    def test_newer_optional_failure_is_not_hidden_by_skipped_job(self):
        api = CheckAPI()
        self.skipped_check(api)
        api.add(
            "claude",
            workflow="claude.yml",
            run_id=43069619207,
            job_id=130693727249,
            attempt=2,
            conclusion="failure",
            started="2026-11-11T17:36:00Z",
        )
        with self.assertRaisesRegex(dispatch.Refused, "current non-green check exists"):
            dispatch.green_checks(api, SHA, rehearsal=False)

    def test_superseded_cancelled_draft_review_does_not_block_new_success(self):
        api = CheckAPI()
        current = next(c for c in api.checks if c["name"] == "codex-review")
        current["started_at"] = "2026-11-10T12:29:31Z"
        api.jobs[105][0]["started_at"] = current["started_at"]
        current["completed_at"] = current["started_at"]
        api.jobs[105][0]["completed_at"] = current["started_at"]
        api.add(
            "codex-review",
            run_id=42815992838,
            job_id=129829110546,
            conclusion="cancelled",
            started="2026-11-10T12:28:08Z",
        )
        dispatch.green_checks(api, SHA)

    def test_new_failure_pending_or_cancelled_never_uses_old_success(self):
        for status, result in (
            ("completed", "failure"),
            ("in_progress", None),
            ("queued", None),
            ("completed", "cancelled"),
        ):
            with self.subTest(status=status, result=result):
                api = CheckAPI()
                api.add(
                    "codex-review",
                    run_id=200,
                    job_id=2000,
                    status=status,
                    conclusion=result,
                    started="2026-11-10T12:02:00Z",
                )
                with self.assertRaises(dispatch.Refused):
                    dispatch.green_checks(api, SHA)

    def test_rerun_of_older_run_is_ordered_by_actual_execution(self):
        api = CheckAPI()
        api.add("codex-review", run_id=200, job_id=2000, started="2026-11-10T12:02:00Z")
        api.add(
            "codex-review",
            run_id=105,
            job_id=2001,
            attempt=2,
            conclusion="failure",
            started="2026-11-10T12:03:00Z",
        )
        with self.assertRaises(dispatch.Refused):
            dispatch.green_checks(api, SHA)
        # A later successful execution of that same older run is also current.
        api.checks[-1]["conclusion"] = "success"
        api.jobs[105][-1]["conclusion"] = "success"
        dispatch.green_checks(api, SHA)

    def test_different_app_or_workflow_cannot_mask_failure(self):
        for app, workflow in ((99, "claude-code-review.yml"), (15368, "other.yml")):
            with self.subTest(app=app, workflow=workflow):
                api = CheckAPI()
                api.checks[4]["conclusion"] = "failure"
                api.jobs[105][0]["conclusion"] = "failure"
                api.add(
                    "codex-review",
                    run_id=200,
                    job_id=2000,
                    app=app,
                    workflow=workflow,
                    started="2026-11-10T12:02:00Z",
                )
                with self.assertRaises(dispatch.Refused):
                    dispatch.green_checks(api, SHA)

    def test_foreign_failure_is_not_hidden_by_required_success(self):
        for app, workflow in ((99, "claude-code-review.yml"), (15368, "other.yml")):
            with self.subTest(app=app, workflow=workflow):
                api = CheckAPI()
                api.add(
                    "codex-review",
                    run_id=200,
                    job_id=2000,
                    app=app,
                    workflow=workflow,
                    conclusion="failure",
                    started="2026-11-10T12:02:00Z",
                )
                with self.assertRaises(dispatch.Refused):
                    dispatch.green_checks(api, SHA)

    def test_required_context_must_come_from_its_expected_workflow(self):
        api = CheckAPI()
        api.checks.pop(4)
        api.add("codex-review", run_id=200, job_id=2000, workflow="other.yml")
        with self.assertRaises(dispatch.Refused):
            dispatch.green_checks(api, SHA)

    def test_missing_wrong_or_untrusted_provenance_refuses(self):
        changes = [
            lambda a: a.checks[0].pop("app"),
            lambda a: a.checks[0].update(app=None),
            lambda a: a.checks[0].update(check_suite=None),
            lambda a: a.runs[101].update(repository=None),
            lambda a: a.checks[0].update(head_sha="b" * 40),
            lambda a: a.checks[0].update(details_url="https://other.example/token"),
            lambda a: a.runs[101].update(head_sha="b" * 40),
            lambda a: a.runs[101]["repository"].update(full_name="other/repo"),
            lambda a: a.runs[101].update(path=".github/workflows/other.yml"),
            lambda a: a.checks[0].update(check_suite={"id": 99}),
            lambda a: a.jobs[101][0].update(check_run_url="https://other.example/1"),
            lambda a: a.jobs[101][0].update(started_at=None),
            lambda a: a.jobs[101][0].update(run_attempt=None),
            lambda a: a.workflows[10].update(path=".github/workflows/tests.yml@evil"),
        ]
        for change in changes:
            with self.subTest(change=change):
                api = CheckAPI()
                change(api)
                with self.assertRaises(dispatch.Refused):
                    dispatch.green_checks(api, SHA)

    def test_new_job_missing_from_check_snapshot_refuses(self):
        api = CheckAPI()
        api.add("codex-review", run_id=105, job_id=2000, attempt=2, started="2026-11-10T12:02:00Z")
        api.checks.pop()  # job metadata already sees the rerun; check listing is stale
        with self.assertRaises(dispatch.Refused):
            dispatch.green_checks(api, SHA)

    def test_two_jobs_with_same_context_in_one_attempt_are_ambiguous(self):
        api = CheckAPI()
        api.add("codex-review", run_id=105, job_id=2000, started="2026-11-10T12:02:00Z")
        with self.assertRaises(dispatch.Refused):
            dispatch.green_checks(api, SHA)

    def test_multiple_workflows_classify_contexts_remain_separate(self):
        api = CheckAPI()
        api.add("changes / classify", run_id=201, job_id=2001, workflow="tests.yml")
        api.add(
            "changes / classify", run_id=202, job_id=2002, workflow="e2e.yml", conclusion="failure"
        )
        with self.assertRaises(dispatch.Refused):
            dispatch.green_checks(api, SHA)

    def test_full_pagination_and_cached_run_lookup(self):
        api = CheckAPI(defaults=False)
        for index in range(105):
            api.add(f"extra-{index}", run_id=100, job_id=1000 + index, workflow="tests.yml")
        from current_checks import ensure_green

        ensure_green(api, SHA, set())
        self.assertIn(
            ("GET", f"commits/{SHA}/check-runs?filter=latest&per_page=100&page=2"), api.calls
        )
        self.assertIn(("GET", "actions/runs/100/jobs?filter=all&per_page=100&page=2"), api.calls)
        self.assertEqual(api.calls.count(("GET", "actions/runs/100")), 1)

    def test_missing_or_incomplete_pagination_refuses(self):
        from current_checks import CheckRefused, ensure_green

        base = CheckAPI()
        for field in ("check_runs", "jobs"):
            with self.subTest(field=field):

                def api(method, path, field=field):
                    result = base(method, path)
                    if field in result:
                        result["total_count"] += 1
                    return result

                with self.assertRaises(CheckRefused):
                    ensure_green(api, SHA, set())
