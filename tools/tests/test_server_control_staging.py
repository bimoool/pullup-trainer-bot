"""Read-only readiness evidence from synthetic Git and actual filesystem fixtures."""

import errno
import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tools.tests.test_server_control import t
from tools.tests.test_server_control_client import c


class StagingAttestationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.root_uid = os.getuid()
        self.deploy_uid = self.root_uid or 65534
        self.home = self.root / "home"
        self.deploy = self.home / "deploy"
        self.deploy.mkdir(parents=True)
        self.set_deploy_owner(self.deploy)
        self.runner = self.deploy / "deploy-staging-guarded-run.sh"
        self.blob = b"#!/bin/sh\n# synthetic runner, never executed\nexit 0\n"
        self.runner.write_bytes(self.blob)
        self.runner.chmod(0o755)
        self.set_deploy_owner(self.runner)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "--quiet")
        self.git("config", "user.name", "Synthetic test")
        self.git("config", "user.email", "synthetic@example.invalid")
        (self.repo / "deploy").mkdir()
        (self.repo / "deploy" / self.runner.name).write_bytes(self.blob)
        self.binary = self.root / "bin"
        self.binary.mkdir()
        for name in t.RUNNERS:
            (self.binary / name).write_bytes(b"# synthetic root runner\n")
            (self.repo / "deploy" / name).write_bytes(b"# synthetic root runner\n")
        self.git("add", ".")
        self.git("commit", "--quiet", "-m", "Synthetic candidate")
        self.sha = self.git("rev-parse", "HEAD").decode().strip()

    def set_deploy_owner(self, path):
        # Root fixtures must still model a separate, nonroot deploy account.
        # Change ownership only within this test's temporary staging directory.
        self.assertTrue(path == self.deploy or path.parent == self.deploy)
        if self.root_uid == 0:
            os.chown(path, self.deploy_uid, -1, follow_symlinks=False)

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args], capture_output=True, check=True
        ).stdout

    @contextmanager
    def observation_environment(self):
        # Redirect only the fixed root descriptor into a synthetic tree. All
        # subsequent open/fstat/stat/read calls still hit the real filesystem.
        original_open = os.open

        def open_fixed(path, flags, *args, **kwargs):
            if path == "/":
                path = self.root
            return original_open(path, flags, *args, **kwargs)

        with (
            patch.object(t, "REPO", self.repo),
            patch.object(t, "BIN", self.binary),
            patch.object(t, "resources", return_value=(1000, 10000)),
            patch.object(t, "memory_snapshot", return_value=MEMORY),
            patch.object(
                t, "service", return_value=("synthetic", {"Image": "sha256:abc", "State": {}})
            ),
            patch.object(t, "query", return_value="b5d8e1f3a6c9"),
            patch.object(t.os, "open", side_effect=open_fixed),
            patch.object(t, "STAGING_ROOT_UID", self.root_uid, create=True),
            patch(
                "pwd.getpwnam",
                return_value=SimpleNamespace(
                    pw_uid=self.deploy_uid, pw_gid=os.getgid(), pw_dir="/home/deploy"
                ),
            ),
        ):
            yield

    def observe(self, sha=None):
        with self.observation_environment():
            return t.observation(sha or self.sha)

    def test_readiness_attests_fixed_staging_bytes_separately_from_root_runners(self):
        facts = self.observe()
        self.assertEqual(facts.get("memory"), MEMORY)
        expected = hashlib.sha256(self.blob).hexdigest()
        self.assertEqual(set(facts["runner_hashes"]), set(t.RUNNERS))
        self.assertTrue(all(item["match"] for item in facts["runner_hashes"].values()))
        self.assertEqual(
            facts["staging_runner_attestation"],
            {
                "installed_state": "PRESENT",
                "installed": expected,
                "candidate_state": "PRESENT",
                "candidate": expected,
                "match": True,
            },
        )

    def attestation(self, sha=None):
        return self.observe(sha)["staging_runner_attestation"]

    def assert_unknown_match(self, state):
        facts = self.attestation()
        self.assertEqual(facts["installed_state"], state)
        self.assertIsNone(facts["installed"])
        self.assertIsNone(facts["match"])
        self.assertEqual(facts["candidate_state"], "PRESENT")

    def test_byte_mismatch_is_explicit_and_does_not_change_root_matches(self):
        self.runner.write_bytes(b"# different synthetic runner\n")
        facts = self.observe()
        self.assertFalse(facts["staging_runner_attestation"]["match"])
        self.assertTrue(all(item["match"] for item in facts["runner_hashes"].values()))

    def test_absent_installed_file_keeps_observation_available(self):
        self.runner.unlink()
        self.assert_unknown_match("ABSENT")

    def test_symlink_file_is_not_followed_or_exported(self):
        secret = self.root / "private-synthetic"
        secret.write_bytes(b"synthetic-private-marker")
        self.runner.unlink()
        self.runner.symlink_to(secret)
        self.assert_unknown_match("UNTRUSTED")
        self.assertNotIn("synthetic-private-marker", json.dumps(self.observe()))

    def test_symlink_directory_is_not_followed(self):
        original = self.home / "elsewhere"
        self.deploy.rename(original)
        self.deploy.symlink_to(original, target_is_directory=True)
        self.assert_unknown_match("UNTRUSTED")

    def test_untrusted_file_modes_and_size_are_never_hashed(self):
        for mode in [0o777, 0o775, 0o4755, 0o644, 0o700]:
            with self.subTest(mode=oct(mode)):
                self.runner.chmod(mode)
                self.assert_unknown_match("UNTRUSTED")
        self.runner.chmod(0o755)
        for blob in [b"", b"x" * 262145]:
            with self.subTest(size=len(blob)):
                self.runner.write_bytes(blob)
                self.assert_unknown_match("UNTRUSTED")

    def test_directory_mode_and_file_type_and_hardlinks_are_untrusted(self):
        self.deploy.chmod(0o777)
        self.assert_unknown_match("UNTRUSTED")
        self.deploy.chmod(0o755)
        os.link(self.runner, self.root / "alias")
        self.assert_unknown_match("UNTRUSTED")
        self.runner.unlink()
        os.mkfifo(self.runner)
        self.set_deploy_owner(self.runner)
        self.assert_unknown_match("UNTRUSTED")  # Must not block on the FIFO.

    def test_fixed_deploy_identity_must_be_known_nonroot_and_have_expected_home(self):
        for owner in [
            SimpleNamespace(pw_uid=0, pw_dir="/home/deploy"),
            SimpleNamespace(pw_uid=self.deploy_uid, pw_gid=os.getgid(), pw_dir="/tmp/untrusted"),
            SimpleNamespace(pw_uid=self.deploy_uid + 1, pw_dir="/home/deploy"),
        ]:
            with (
                patch("pwd.getpwnam", return_value=owner),
                patch.object(t, "STAGING_ROOT_UID", self.root_uid),
            ):
                # This direct fixture uses the same real descriptors while
                # changing only the expected identity, not filesystem metadata.
                original_open = os.open

                def fixed_open(path, flags, *args, original_open=original_open, **kwargs):
                    return original_open(self.root if path == "/" else path, flags, *args, **kwargs)

                with patch.object(t.os, "open", side_effect=fixed_open):
                    self.assertEqual(t.staging_installed_hash(), ("UNTRUSTED", None))
        with patch("pwd.getpwnam", side_effect=KeyError("private marker")):
            self.assertEqual(t.staging_installed_hash(), ("UNKNOWN", None))

    def test_read_failures_are_fixed_unknown_without_exception_text(self):
        original_read = os.read
        expected = self.runner.stat()

        def failing_read(fd, count):
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) == (expected.st_dev, expected.st_ino):
                raise OSError(errno.EACCES, "private marker")
            return original_read(fd, count)

        with patch.object(t.os, "read", side_effect=failing_read):
            self.assert_unknown_match("UNKNOWN")

    def test_inplace_writes_replacement_and_ancestor_swap_discard_digest(self):
        original_read = os.read
        for case in ["inplace", "replace", "unlink", "ancestor"]:
            with self.subTest(case=case):
                changed = False
                expected = self.runner.stat()

                def read_and_change(fd, count, expected=expected, case=case):
                    nonlocal changed
                    result = original_read(fd, count)
                    info = os.fstat(fd)
                    if not changed and (info.st_dev, info.st_ino) == (
                        expected.st_dev,
                        expected.st_ino,
                    ):
                        changed = True
                        if case == "inplace":
                            self.runner.write_bytes(b"# concurrent synthetic modification\n")
                        elif case == "replace":
                            replacement = self.deploy / "replacement"
                            replacement.write_bytes(self.blob)
                            replacement.chmod(0o755)
                            self.set_deploy_owner(replacement)
                            replacement.replace(self.runner)
                        elif case == "unlink":
                            self.runner.unlink()
                        else:
                            self.deploy.rename(self.home / "old-deploy")
                            self.deploy.mkdir()
                            self.set_deploy_owner(self.deploy)
                            self.runner.write_bytes(self.blob)
                            self.runner.chmod(0o755)
                            self.set_deploy_owner(self.runner)
                    return result

                with patch.object(t.os, "read", side_effect=read_and_change):
                    self.assert_unknown_match("UNKNOWN")
                self.runner.write_bytes(self.blob)
                self.runner.chmod(0o755)
                self.set_deploy_owner(self.runner)

    def test_concurrent_growth_is_bounded_and_hash_is_discarded(self):
        original_read = os.read
        total = 0
        changed = False
        expected = self.runner.stat()

        def growing_read(fd, count):
            nonlocal changed, total
            result = original_read(fd, count)
            info = os.fstat(fd)
            runner = (info.st_dev, info.st_ino) == (expected.st_dev, expected.st_ino)
            if runner:
                total += len(result)
            if not changed and runner:
                changed = True
                with self.runner.open("ab") as target:
                    target.write(b"x" * 524288)
            return result

        with patch.object(t.os, "read", side_effect=growing_read):
            self.assert_unknown_match("UNKNOWN")
        self.assertLessEqual(total, 262145)

    def test_missing_commit_and_missing_candidate_blob_remain_unknown_match(self):
        for missing_commit in [True, False]:
            with self.subTest(missing_commit=missing_commit):
                if missing_commit:
                    candidate = "f" * 40
                else:
                    self.git("rm", "--quiet", "deploy/" + self.runner.name)
                    self.git("commit", "--quiet", "-m", "Candidate lacks staging runner")
                    candidate = self.git("rev-parse", "HEAD").decode().strip()
                facts = self.attestation(candidate)
                self.assertEqual(facts["candidate_state"], "ABSENT")
                self.assertIsNone(facts["candidate"])
                self.assertIsNone(facts["match"])

    def test_candidate_size_checked_before_blob_materialization(self):
        (self.repo / "deploy" / self.runner.name).write_bytes(b"x" * 262145)
        self.git("add", ".")
        self.git("commit", "--quiet", "-m", "Oversized synthetic source")
        sha = self.git("rev-parse", "HEAD").decode().strip()
        original_run = subprocess.run
        with patch.object(t.subprocess, "run", wraps=original_run) as run:
            facts = self.attestation(sha)
        self.assertEqual(facts["candidate_state"], "UNTRUSTED")
        self.assertIsNone(facts["candidate"])
        self.assertIsNone(facts["match"])
        self.assertFalse(any("blob" in call.args[0] for call in run.call_args_list))

    def test_candidate_uses_exact_commit_and_never_working_tree_bytes(self):
        (self.repo / "deploy" / self.runner.name).write_bytes(b"# uncommitted synthetic bytes\n")
        self.assertTrue(self.attestation()["match"])

    def test_candidate_git_failure_exports_no_error_text_or_false_match(self):
        original_run = subprocess.run

        def failing_git(args, **kwargs):
            if "--batch-check" in args:
                return subprocess.CompletedProcess(args, 1, stdout=b"", stderr=b"private marker")
            return original_run(args, **kwargs)

        with patch.object(t.subprocess, "run", side_effect=failing_git):
            facts = self.attestation()
        self.assertEqual(facts["candidate_state"], "UNKNOWN")
        self.assertIsNone(facts["candidate"])
        self.assertIsNone(facts["match"])
        self.assertNotIn("private marker", json.dumps(facts))

    def test_verified_readiness_receipt_does_not_assert_absent_staging_is_verified(self):
        self.runner.unlink()
        backups = self.root / "backups"
        ledger = backups / "cloud-operations"
        ledger.mkdir(parents=True)
        with (
            self.observation_environment(),
            patch.object(t, "BACKUPS", backups),
            patch.object(t, "LEDGER", ledger),
            patch.object(t.os, "geteuid", return_value=0),
            patch.object(t, "trusted_directory"),
            patch.object(t, "regular"),
            patch.object(
                t, "acquire_existing", side_effect=lambda _: os.open(self.root, os.O_RDONLY)
            ),
            patch.object(t, "no_other_operations"),
        ):
            result = t.execute("readiness", self.sha, "ops-10")
        self.assertEqual(result["state"], "VERIFIED")
        facts = result["facts"]["staging_runner_attestation"]
        self.assertEqual(facts["installed_state"], "ABSENT")
        self.assertIsNone(facts["match"])

    def test_observation_never_writes_changes_permissions_or_executes_candidate(self):
        paths = [self.runner, *(self.binary / name for name in t.RUNNERS)]
        before = [
            (p.read_bytes(), p.stat().st_mode, p.stat().st_ino, p.stat().st_mtime_ns) for p in paths
        ]
        head = self.git("rev-parse", "HEAD")
        original_run = subprocess.run
        with patch.object(t.subprocess, "run", wraps=original_run) as run:
            self.observe()
        for call in run.call_args_list:
            self.assertEqual(call.args[0][0], "git")
            self.assertNotIn(call.args[0][3], {"fetch", "checkout", "reset", "update-ref"})
        self.assertEqual(
            before,
            [
                (p.read_bytes(), p.stat().st_mode, p.stat().st_ino, p.stat().st_mtime_ns)
                for p in paths
            ],
        )
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("status", "--porcelain"), b"")

    def test_client_accepts_actual_attestation_and_rejects_malformed_or_leaky_facts(self):
        facts = self.observe()
        receipt = {
            "operation_id": "ops-10",
            "candidate": self.sha,
            "action": "readiness",
            "state": "VERIFIED",
            "facts": facts,
        }
        self.assertEqual(c.safe_receipt(json.dumps(receipt).encode(), self.sha, "ops-10"), receipt)
        attestation = facts["staging_runner_attestation"]
        for change in [
            {"path": "/private/synthetic"},
            {"installed_state": "VERIFIED"},
            {"installed_state": ["PRESENT"]},
            {"installed": "private marker"},
            {"candidate": "f" * 63},
            {"match": 1},
            {"match": False},
            {"installed_state": "UNKNOWN"},
            {"installed_state": "UNKNOWN", "installed": None, "match": False},
        ]:
            with self.subTest(change=change):
                facts["staging_runner_attestation"] = dict(attestation, **change)
                with self.assertRaises(c.Refused):
                    c.safe_receipt(json.dumps(receipt).encode(), self.sha, "ops-10")
        for state in ["ABSENT", "UNTRUSTED", "UNKNOWN"]:
            facts["staging_runner_attestation"] = dict(
                attestation, installed_state=state, installed=None, match=None
            )
            self.assertEqual(
                c.safe_receipt(json.dumps(receipt).encode(), self.sha, "ops-10"), receipt
            )


MEMORY = {
    "total_mib": 2048,
    "swap_used_mib": 128,
    "production_mib": {"app": 221, "web": 96, "redis": 1, "db": 76},
    "staging_mib": {},
}


class MemoryTests(unittest.TestCase):
    def test_scoped_read_only_snapshot(self):
        self.enterContext(patch.object(t, "host_memory", return_value=None))
        ids = [char * 64 for char in "abcd"]
        rows = [f'{cid} "{name}"' for cid, name in zip(ids, MEMORY["production_mib"])]
        stats = [
            f"{cid} {used} / 2GiB"
            for cid, used in zip(ids, ["221.4MiB", "0.09375GiB", "1024KiB", "79691776B"])
        ]
        mem = "MemTotal: 2097152 kB\nSwapTotal: 262144 kB\nSwapFree: 131072 kB\n"
        with (
            patch.object(t.Path, "read_text", return_value=mem),
            patch.object(
                t,
                "command",
                side_effect=[
                    "\n".join(rows).encode(),
                    "\n".join(reversed(stats)).encode(),
                    b"",
                ],
            ) as command,
        ):
            result = t.memory_snapshot()
        self.assertEqual(result, dict(MEMORY, host=None))
        prod, sample, staging = command.call_args_list
        for call, project in [(prod, "pullup-trainer-bot"), (staging, "pullup-staging")]:
            self.assertEqual(call.args[0][:2], ["docker", "ps"])
            self.assertIn("label=com.docker.compose.project=" + project, call.args[0])
        self.assertEqual(sample.args[0][:2], ["docker", "stats"])
        self.assertIn("--no-stream", sample.args[0])
        self.assertEqual(sample.args[0][-4:], ids)
        for call in command.call_args_list:
            # The fixtures contain full IDs even if the client would truncate them.
            self.assertIn("--no-trunc", call.args[0])
            self.assertLessEqual(call.kwargs["timeout"], 5)

    def test_unavailable_is_not_zero_or_a_partial_snapshot(self):
        self.enterContext(patch.object(t, "host_memory", return_value=None))
        row = b"a" * 64 + b' "app"\n'
        sample = b"a" * 64 + b" 5MiB / 2GiB\n"
        for responses in [
            [t.Refused("COMMAND_TIMEOUT")],
            [OSError("private marker")],
            [b'--private "app"'],
            [row.replace(b"a" * 64, b"a" * 12)],
            [row, sample.replace(b"a" * 64, b"a" * 12)],
            [row + row],
            [row + row.replace(b"a" * 64, b"b" * 64)],
            [row, b""],
            [row, sample * 2],
            [row, sample.replace(b"a" * 64, b"b" * 64)],
            [row, b"a" * 64 + b" private / 2GiB"],
            [row, t.Refused("COMMAND_TIMEOUT")],
        ]:
            with (
                self.subTest(responses=responses),
                patch.object(t.Path, "read_text", return_value="SwapFree: 4 kB"),
                patch.object(t, "command", side_effect=[*responses, b""]),
            ):
                self.assertEqual(
                    t.memory_snapshot(),
                    dict(
                        MEMORY,
                        host=None,
                        total_mib=None,
                        swap_used_mib=None,
                        production_mib=None,
                    ),
                )

    def test_scopes_and_pressure_preserve_privacy_and_totals(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        prod, stage, extra = (char * 64 for char in "abc")
        for pid, path in enumerate([
            f"0::/system.slice/docker-{prod}.scope/private",
            f"1:memory:/docker/{stage}\n0::/system.slice/private.service",
            f"0::/docker/{extra}", "0::/system.slice/docker.service",
            "0::/system.slice/private.service", "0::/user.slice/private", None,
        ], 1000):
            entry = root / str(pid)
            entry.mkdir()
            (entry / "comm").write_text("python3\n")
            (entry / "smaps_rollup").write_text("Pss: 2048 kB\nSwapPss: 3072 kB\n")
            if path:
                (entry / "cgroup").write_text(path + "\n")
        (root / "vmstat").write_text("pswpin 1\npswpout 2\n")
        (root / "pressure").mkdir()

        def counters(available, some, full):
            (root / "meminfo").write_text(f"MemAvailable: {available} kB\n")
            (root / "pressure/memory").write_text(
                f"some avg10=0.01 total={some}\nfull avg10=0.00 total={full}\n"
            )

        counters(4096, 100, 5)
        with (
            patch.object(t, "PROC", root),
            patch.object(t.time, "sleep", side_effect=lambda _: counters(3072, 112, 6)),
            patch.object(t.time, "monotonic", side_effect=[1] * 9 + [3]),
            patch.object(t, "command", side_effect=[
                f'{prod} "app"'.encode(), f"{prod} 1MiB / 2GiB".encode(),
                f'{stage} "web"'.encode(), f"{stage} 2MiB / 2GiB".encode(),
            ]),
        ):
            snapshot = t.memory_snapshot()
        host = snapshot["host"]
        self.assertEqual(host["pressure"], {
            "available_start_mib": 4, "available_end_mib": 3, "some_us": 12, "full_us": 1, "elapsed_ms": 2000,
        })
        self.assertEqual(host["groups"]["python"], {"pss_mib": 14, "swap_pss_mib": 21})
        self.assertEqual(host["by_scope"], {
            scope: {"python": {"pss_mib": 2, "swap_pss_mib": 3}}
            for scope in ("production.app", "staging.web", "unmapped_container", "other_system",
                          "docker_engine", "user_slice", "unknown")
        })
        receipt = {"operation_id": "ops-10", "candidate": "c" * 40, "action": "readiness",
                   "state": "VERIFIED", "facts": {"memory": snapshot}}
        raw = json.dumps(receipt)
        for marker in (prod, stage, extra, "private", "python3"):
            self.assertNotIn(marker, raw)
        self.assertEqual(c.safe_receipt(raw, "c" * 40, "ops-10"), receipt)
        (root / "pressure/memory").unlink()
        with patch.object(t, "PROC", root):
            self.assertEqual(t.pressure_sample(), (3, None))

    def test_ambiguous_scopes_are_never_mapped_to_a_service(self):
        cid = "a" * 64
        valid = f"0::/docker/{cid}\n".encode()
        for bad in [
            b"0::/system.slice/docker-abcdef.scope\n",
            valid[:-1], valid * 2, b"0::/\n", b"0::/docker/" + b"a" * 12 + b"\n",
            valid[:-1] + b"/../private\n", valid[:-1] + b"/" * 4096 + b"\n",
            b"2:cpu:/docker/" + cid.encode() + b"\n",
        ]:
            with self.subTest(bad=bad[:12]):
                self.assertEqual(t.memory_scope(bad, {cid: "production.app"}), "unknown")
        scopes = {}
        with patch.object(t, "command", side_effect=[f'{cid} "app"'.encode(), b""]):
            self.assertIsNone(t.project_memory_mib("pullup-trainer-bot", scopes))
        self.assertEqual(scopes, {})

    def test_synthetic_host_profile(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "meminfo").write_text("Cached: 4096 kB\nPrivate: 123 kB\n")
            for pid, label in enumerate(["python3", "python3", "private-worker", "buildkitd"], 1000):
                entry = root / str(pid)
                entry.mkdir()
                (entry / "comm").write_text(label + "\n")
                (entry / "smaps_rollup").write_text("Pss: 1536 kB\nSwapPss: 512 kB\n")
            (root / "2000").mkdir()
            vmstat = root / "vmstat"
            vmstat.write_text("pswpin 20\npswpout 30\n")
            with (
                patch.object(t, "PROC", root),
                patch.object(t.time, "sleep", side_effect=lambda _: vmstat.write_text("pswpin 22\npswpout 33\n")),
                patch.object(t.time, "monotonic", side_effect=[1] * 7 + [3]),
            ):
                host = t.host_memory()
            self.assertTrue(host["complete_scan"])
            self.assertEqual(host["unreadable"], 1)
            self.assertIsNone(host["pressure"])
            self.assertEqual(host["kernel_mib"], {"Cached": 4})
            self.assertEqual(host["groups"]["python"], {"pss_mib": 3, "swap_pss_mib": 1})
            self.assertEqual(host["groups"]["builder"]["pss_mib"], 1)
            self.assertEqual(host["groups"]["other"]["pss_mib"], 1)
            self.assertNotIn("private", json.dumps(host).lower())
            self.assertEqual(host["swap_activity"], {"in_pages": 2, "out_pages": 3, "elapsed_ms": 2000})
            with patch.object(t, "PROC", root), patch.object(t.time, "monotonic", side_effect=[1, 4]):
                self.assertFalse(t.process_memory()["complete_scan"])
            vmstat.unlink()
            with patch.object(t, "PROC", root):
                self.assertIsNone(t.host_memory()["swap_activity"])

    def test_client_legacy_and_fixed_memory_fields(self):
        def validate(facts, **changes):
            receipt = {
                "operation_id": "ops-10",
                "candidate": "c" * 40,
                "action": "readiness",
                "state": "VERIFIED",
                "facts": facts,
            }
            receipt.update(changes)
            self.assertEqual(c.safe_receipt(json.dumps(receipt), "c" * 40, "ops-10"), receipt)

        validate({})
        validate({"memory": MEMORY})
        host = {
            "complete_scan": True, "unreadable": 0, "kernel_mib": {"Cached": 2},
            "groups": {"docker": {"pss_mib": 10, "swap_pss_mib": 2}},
            "swap_activity": {"elapsed_ms": 2000, "in_pages": 1, "out_pages": 0},
        }
        validate({"memory": dict(MEMORY, host=host)})
        validate({"memory": dict(MEMORY, host=None)})
        for bad in [
            {"groups": {"private": host["groups"]["docker"]}},
            {"groups": {"docker": {"pss_mib": True, "swap_pss_mib": 1}}},
            {"kernel_mib": {"Cached": -1}}, {"kernel_mib": {"unknown": 3}},
            {"swap_activity": {"private": 1}}, {"complete_scan": 1}, {"unreadable": 4097},
            {"by_scope": {"private": host["groups"]}},
            {"by_scope": {"production.app": {"private": host["groups"]["docker"]}}},
            {"by_scope": {"staging.app": host["groups"]}},
            {"by_scope": {"unknown": {"docker": {"pss_mib": False, "swap_pss_mib": 1}}}},
            {"pressure": {"private": 1}},
            {"pressure": {"available_start_mib": 1, "available_end_mib": 1, "some_us": 5, "elapsed_ms": 2000}},
            {"pressure": {"available_start_mib": 1, "available_end_mib": 1,
                          "some_us": 5, "full_us": 6, "elapsed_ms": 2000}},
            {"command": "private"},
        ]:
            with self.subTest(bad=bad), self.assertRaises(c.Refused):
                validate({"memory": dict(MEMORY, host=host | bad)})
        validate({"memory": dict(MEMORY, staging_mib=None, swap_used_mib=0)})
        for change in [
            {"private": 5},
            {"total_mib": True},
            {"total_mib": 0},
            {"swap_used_mib": -1},
            {"production_mib": []},
            {"production_mib": {"app": "123"}},
            {"staging_mib": {"shop": False}},
            {"production_mib": {"db": 2**40}},
            {"staging_mib": {"private": 42}},
            {"staging_mib": {"web": None}},
        ]:
            with self.subTest(change=change), self.assertRaises(c.Refused):
                validate({"memory": dict(MEMORY, **change)})
        for facts, extra in [
            ({"memory": {}}, {}),
            ({"memory": MEMORY}, {"action": "prepare"}),
            ({"services": {"memory": MEMORY}}, {}),
            ({}, {"memory": MEMORY}),
        ]:
            with self.assertRaises(c.Refused):
                validate(facts, **extra)


class StagingAdoptionTests(unittest.TestCase):
    setUp = StagingAttestationTests.setUp
    set_deploy_owner = StagingAttestationTests.set_deploy_owner
    git = StagingAttestationTests.git
    observation_environment = StagingAttestationTests.observation_environment

    def candidate(self, data, mode=0o755):
        path = self.repo / "deploy" / self.runner.name
        path.write_bytes(data)
        path.chmod(mode)
        self.git("add", ".")
        self.git("commit", "-qm", "Synthetic staging release")
        self.sha = self.git("rev-parse", "HEAD").decode().strip()
        self.git("update-ref", "refs/remotes/origin/main", self.sha)

    @contextmanager
    def installation(self):
        ledger = self.root / "ledger"
        ledger.mkdir(mode=0o700, exist_ok=True)
        lock = self.deploy / ".deploy-staging.lock"
        lock.touch(mode=0o600)
        self.set_deploy_owner(lock)
        for name in [".prod-actions.lock", ".prod-guarded.lock"]:
            (self.root / name).touch(mode=0o600)
        fixed = t.command

        def offline(args, **kwargs):
            if args[:3] == ["git", "-C", str(self.repo)]:
                if args[3:] == ["remote", "get-url", "origin"]:
                    return b"https://github.com/bimoool/pullup-trainer-bot.git"
                if args[3] == "fetch":
                    self.assertEqual(args[-2:], ["origin", "main:refs/remotes/origin/main"])
                    return b""
            return fixed(args, **kwargs)

        with (
            self.observation_environment(),
            patch.object(t, "BACKUPS", self.root),
            patch.object(t, "LEDGER", ledger),
            patch.object(t, "STAGING_LOCK", lock),
            patch.object(t, "BUNDLE_RELEASES", self.binary.parent),
            patch.object(t, "INITIAL_STAGING_HASH", hashlib.sha256(self.blob).hexdigest()),
            patch.object(t, "command", side_effect=offline),
            patch.object(t, "no_other_operations"),
        ):
            yield ledger

    def adopt(self, operation="ops-101", action="adopt-staging-runner"):
        args = t.parse_args([action, self.sha, operation])
        if self.root_uid:
            with patch.object(t, "require_root"):
                return t.execute(*args)
        return t.execute(*args)

    def test_exact_promotion_backup_no_execution_and_retry_reads_receipt(self):
        sentinel = self.root / "must-not-run"
        target = f"#!/bin/bash\ntouch '{sentinel}'\n".encode()
        self.candidate(target)
        with self.installation() as ledger:
            result = self.adopt()
            self.assertEqual(result["state"], "VERIFIED", result)
            self.assertTrue(result["facts"]["staging_runner_attestation"]["match"])
            self.assertEqual(c.safe_receipt(json.dumps(result), self.sha, "ops-101"), result)
            self.assertEqual(self.runner.read_bytes(), target)
            backup = ledger / "ops-101.staging-before"
            self.assertEqual(backup.read_bytes(), self.blob)
            self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.runner.stat().st_uid, self.deploy_uid)
            self.assertEqual(self.runner.stat().st_mode & 0o777, 0o755)
            before = self.runner.stat().st_ino
            self.assertEqual(self.adopt(), result)
            self.assertEqual(self.runner.stat().st_ino, before)
            self.assertFalse(sentinel.exists())
            self.candidate(b"#!/bin/bash\nexit 42\n")
            self.assertEqual(self.adopt("ops-102")["state"], "VERIFIED")
            self.assertEqual((ledger / "ops-102.staging-before").read_bytes(), target)

    def test_unknown_content_bad_mode_and_link_refuse_without_replacement(self):
        self.candidate(b"#!/bin/bash\nexit 0\n")
        with self.installation() as ledger:
            self.runner.write_bytes(b"unknown")
            self.assertEqual(self.adopt()["state"], "BLOCKED")
            self.assertEqual(self.runner.read_bytes(), b"unknown")
            self.runner.write_bytes(self.blob)
            self.runner.chmod(0o700)
            self.assertEqual(self.adopt("ops-102")["state"], "BLOCKED")
            self.assertEqual(self.runner.stat().st_mode & 0o777, 0o700)
            self.runner.chmod(0o755)
            self.runner.rename(self.deploy / "target")
            self.runner.symlink_to("target")
            self.assertEqual(self.adopt("ops-103")["state"], "BLOCKED")
            self.assertTrue(self.runner.is_symlink())
            self.assertFalse(list(ledger.glob("*.staging-before")))

    def test_same_content_verifies_without_writing_or_creating_backup(self):
        self.candidate(self.blob)
        inode = self.runner.stat().st_ino
        with self.installation() as ledger, patch.object(t, "publish_staging") as publish:
            result = self.adopt()
            self.assertEqual(result["state"], "VERIFIED")
            self.assertEqual(inode, self.runner.stat().st_ino)
            self.assertFalse(list(ledger.glob("*.staging-before")))
            publish.assert_not_called()
            for value in [int("1" * 64), "bad", None]:
                result["facts"]["previous_sha256"] = value
                with self.assertRaises(c.Refused):
                    c.safe_receipt(json.dumps(result), self.sha, "ops-101")

    def test_interrupted_publication_refuses_unknown_backup(self):
        self.candidate(b"#!/bin/bash\nexit 0\n")
        with self.installation() as ledger:
            with (
                patch.object(t, "staging_runner_attestation", side_effect=KeyboardInterrupt),
                self.assertRaises(KeyboardInterrupt),
            ):
                self.adopt()
            (ledger / "ops-101.staging-before").write_bytes(b"unknown")
            self.assertEqual(self.adopt(action="receipt")["state"], "RUNNING")
            self.assertEqual(self.adopt("ops-102")["state"], "BLOCKED")

    def test_interruption_after_publish_receipt_reconciles_without_installing_again(self):
        target = b"#!/bin/bash\nexit 0\n"
        self.candidate(target)
        with self.installation() as ledger:
            with (
                patch.object(t, "staging_runner_attestation", side_effect=KeyboardInterrupt),
                self.assertRaises(KeyboardInterrupt),
            ):
                self.adopt()
            self.assertEqual(self.runner.read_bytes(), target)
            inode = self.runner.stat().st_ino
            with patch.object(t, "publish_staging") as publish:
                self.assertEqual(self.adopt()["state"], "RUNNING")
                reconciled = self.adopt(action="receipt")
                self.assertEqual(reconciled["state"], "VERIFIED")
                self.assertEqual(self.adopt(), reconciled)
                self.assertEqual(self.adopt(action="receipt"), reconciled)
                publish.assert_not_called()
            self.assertEqual(self.runner.stat().st_ino, inode)
            self.assertEqual((ledger / "ops-101.staging-before").read_bytes(), self.blob)

    def test_interruption_before_publish_rejects_replay_but_allows_new_owner_request(self):
        self.candidate(b"#!/bin/bash\nexit 0\n")
        with self.installation(), patch.object(t, "publish_staging", side_effect=OSError):
            self.assertEqual(self.adopt()["state"], "FAILED")
            self.assertEqual(self.adopt(action="receipt")["state"], "BLOCKED")
            self.assertEqual(self.adopt()["state"], "BLOCKED")
            self.assertEqual(self.runner.read_bytes(), self.blob)
        with self.installation():
            self.assertEqual(self.adopt("ops-102")["state"], "VERIFIED")

    def test_unknown_content_after_interruption_never_reconciles_as_success(self):
        self.candidate(b"#!/bin/bash\nexit 0\n")
        with (
            self.installation(),
            patch.object(t, "publish_staging", side_effect=OSError) as publish,
        ):
            self.assertEqual(self.adopt()["state"], "FAILED")
            self.runner.write_bytes(b"unknown")
            self.assertNotEqual(self.adopt(action="receipt")["state"], "VERIFIED")
            self.assertEqual(self.adopt("ops-102")["state"], "BLOCKED")
            publish.assert_called_once()
            self.assertEqual(self.runner.read_bytes(), b"unknown")

    def test_busy_or_swapped_lock_refuses_before_writing(self):
        self.candidate(b"#!/bin/bash\nexit 0\n")
        with self.installation() as ledger:
            with patch.object(t, "acquire_existing", side_effect=t.Refused("BUSY")):
                self.assertEqual(self.adopt()["error"], "BUSY")
            source = t.staging_source

            def swap_lock(sha):
                t.STAGING_LOCK.rename(self.deploy / "original-lock")
                t.STAGING_LOCK.touch(mode=0o600)
                return source(sha)

            with patch.object(t, "staging_source", side_effect=swap_lock):
                self.assertEqual(self.adopt("ops-102")["error"], "STAGING_LOCK")
            self.assertFalse(list(ledger.glob("*.staging-before")))
            self.assertEqual(self.runner.read_bytes(), self.blob)

    def test_wrong_tree_wrong_git_mode_and_malformed_shell_refused(self):
        old = self.sha
        self.candidate(b"#!/bin/bash\nexit 1\n")
        self.git("update-ref", "refs/remotes/origin/main", old)
        with self.installation() as ledger:
            self.assertEqual(self.adopt()["error"], "TRUSTED_MAIN_TREE")
            self.candidate(b"#!/bin/bash\nexit 2\n", 0o644)
            self.assertEqual(self.adopt("ops-102")["state"], "BLOCKED")
            self.candidate(b"#!/bin/bash\nif then\n")
            self.assertEqual(self.adopt("ops-103")["state"], "BLOCKED")
            self.assertEqual(self.runner.read_bytes(), self.blob)
            self.assertFalse(list(ledger.glob("*.staging-before")))


if __name__ == "__main__":
    unittest.main()
