"""Trusted-main GitHub adapter; SSH returns only validated, anonymous JSON receipts."""

import json
import os
import re
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

from guarded_comment_dispatch import (
    BOT_ID,
    REPO,
    Refused,
    command,
    green_checks,
    release_gates,
    require,
    validate_pr,
    validate_prepare_comment,
)

WORKFLOW = ".github/workflows/server-control.yml"
SAFE_KEYS = {
    "operation_id",
    "action",
    "candidate",
    "stage",
    "state",
    "observed_at",
    "next_step",
    "error",
    "facts",
    "production_checkout",
    "candidate_present",
    "available_ram_mib",
    "memory",
    "free_disk_mib",
    "restore_min_ram_mib",
    "services",
    "runner_hashes",
    "staging_runner_attestation",
    "app",
    "web",
    "db",
    "image",
    "health",
    "from_revision",
    "deploy-production-guarded-run.sh",
    "rollback-production-guarded.sh",
    "prod-guarded-dispatch.sh",
    "installed",
    "match",
    "fetched_once",
    "checkout_unchanged",
    "backup_sha256",
    "backup_timestamp",
    "schema_revision",
    "constraints_valid",
    "indexes_valid",
    "sql_readable",
    "isolated_network",
    "pg_memory_mib",
    "single_restore_worker",
    "production_reserve_mib",
    "external_recovery",
    "cleanup_verified",
    "fresh_backup_created",
    "required_ram_mib",
    "runner_adopted",
    "runner_state_unknown",
    "previous_sha256",
    "runner_sha256",
    "protected_files_unchanged",
}


def safe_receipt(raw, sha, operation):
    require(len(raw) <= 32768, "receipt too large")
    value = json.loads(raw)
    require(isinstance(value, dict), "receipt object required")
    require(
        value.get("operation_id") == operation and value.get("candidate") == sha,
        "receipt attribution",
    )

    def check_staging_attestation(item):
        require(
            isinstance(item, dict)
            and set(item)
            == {"installed_state", "installed", "candidate_state", "candidate", "match"},
            "unapproved staging attestation fields",
        )
        for prefix in ["installed", "candidate"]:
            state, digest = item[prefix + "_state"], item[prefix]
            require(
                isinstance(state, str) and state in {"PRESENT", "ABSENT", "UNTRUSTED", "UNKNOWN"},
                "unapproved staging attestation state",
            )
            require(
                isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)
                if state == "PRESENT"
                else digest is None,
                "unapproved staging attestation hash",
            )
        known = item["installed_state"] == item["candidate_state"] == "PRESENT"
        require(
            type(item["match"]) is bool
            and item["match"] == (item["installed"] == item["candidate"])
            if known
            else item["match"] is None,
            "unapproved staging attestation match",
        )

    def check_memory(snapshot):
        def mib(value, minimum=0):
            return type(value) is int and minimum <= value < 2**31

        require(
            isinstance(snapshot, dict)
            and set(snapshot) - {"host"} == {"total_mib", "swap_used_mib", "production_mib", "staging_mib"}
            and (snapshot["total_mib"] is None or mib(snapshot["total_mib"], 1))
            and (snapshot["swap_used_mib"] is None or mib(snapshot["swap_used_mib"])),
            "unapproved memory snapshot",
        )
        host = snapshot.get("host")
        if host is not None:
            require(
                isinstance(host, dict)
                and set(host) - {"by_scope", "pressure"}
                == {"kernel_mib", "groups", "complete_scan", "unreadable", "swap_activity"}
                and type(host["complete_scan"]) is bool
                and mib(host["unreadable"]) and host["unreadable"] <= 4096,
                "invalid host snapshot",
            )
            kernel, groups, swap = host["kernel_mib"], host["groups"], host["swap_activity"]
            require(
                isinstance(kernel, dict)
                and set(kernel) <= {
                    "AnonPages", "Cached", "Shmem", "SReclaimable", "SUnreclaim",
                    "Dirty", "PageTables", "KernelStack",
                }
                and all(mib(value) for value in kernel.values()),
                "invalid kernel memory",
            )

            def valid_groups(table):
                return (
                    isinstance(table, dict)
                    and set(table) <= {"docker", "builder", "database", "python", "node", "proxy", "system", "other"}
                    and all(
                        isinstance(pair, dict) and set(pair) == {"pss_mib", "swap_pss_mib"}
                        and all(mib(value) for value in pair.values())
                        for pair in table.values()
                    )
                )

            require(valid_groups(groups), "invalid process memory")
            scopes = host.get("by_scope", {})
            allowed = {"docker_engine", "user_slice", "other_system", "unmapped_container", "unknown"}
            for project in ("production", "staging"):
                usage = snapshot[project + "_mib"]
                if isinstance(usage, dict):
                    allowed.update(f"{project}.{service}" for service in usage)
            require(
                isinstance(scopes, dict) and set(scopes) <= allowed
                and all(valid_groups(table) and table.keys() <= groups.keys() for table in scopes.values()),
                "invalid memory scope",
            )
            pressure = host.get("pressure")
            require(
                pressure is None or (
                    isinstance(pressure, dict)
                    and set(pressure) - {"some_us", "full_us"} == {"available_start_mib", "available_end_mib", "elapsed_ms"}
                    and all(mib(value) for value in pressure.values()) and pressure["elapsed_ms"] > 0
                    and ("full_us" in pressure) == ("some_us" in pressure)
                    and pressure.get("full_us", 0) <= pressure.get("some_us", 0)
                ),
                "invalid memory pressure",
            )
            require(
                swap is None or (
                    isinstance(swap, dict) and set(swap) == {"in_pages", "out_pages", "elapsed_ms"}
                    and all(mib(value) for value in swap.values()) and swap["elapsed_ms"] > 0
                ),
                "invalid swap activity",
            )
        for project in ("production_mib", "staging_mib"):
            usage = snapshot[project]
            require(
                usage is None
                or (
                    isinstance(usage, dict)
                    and set(usage) <= {"app", "web", "db", "redis", "shop"}
                    and all(mib(amount) for amount in usage.values())
                ),
                "unapproved service memory",
            )

    def check(item):
        if isinstance(item, dict):
            require(set(item) <= SAFE_KEYS, "unapproved receipt field")
            for key, field in item.items():
                if key == "memory":
                    require(
                        item is value.get("facts")
                        and value.get("action") == "readiness"
                        and value.get("state") == "VERIFIED",
                        "unexpected memory snapshot",
                    )
                    check_memory(field)
                elif key == "staging_runner_attestation":
                    check_staging_attestation(field)
                else:
                    check(field)
        elif isinstance(item, str):
            require(
                len(item) <= 180 and re.fullmatch(r"[A-Za-z0-9:._/+ -]*", item),
                "unapproved receipt value",
            )
        else:
            require(item is None or type(item) in {bool, int}, "unapproved receipt type")

    check(value)
    require(value.get("state") in {"RUNNING", "VERIFIED", "BLOCKED", "FAILED"}, "receipt state")
    if value.get("action") == "restore" and value["state"] == "VERIFIED":
        require(value.get("facts", {}).get("cleanup_verified") is True, "restore cleanup required")
    if value.get("action") == "adopt-staging-runner" and value["state"] == "VERIFIED":
        facts = value.get("facts")
        require(
            isinstance(facts, dict)
            and set(facts) == {"previous_sha256", "staging_runner_attestation"},
            "staging adoption facts",
        )
        require(
            isinstance(facts["previous_sha256"], str)
            and re.fullmatch(r"[0-9a-f]{64}", facts["previous_sha256"])
            and facts["staging_runner_attestation"]["match"] is True,
            "staging verification required",
        )
    return value


def authorize(api, env):
    require(env["GITHUB_REPOSITORY"] == REPO, "repository")
    require(
        env["GITHUB_WORKFLOW_REF"] == f"{REPO}/{WORKFLOW}@refs/heads/main",
        "trusted default workflow required",
    )
    action, sha, operation = env["OPERATION"], env["CANDIDATE_SHA"], env["OPERATION_ID"]
    number, comment_id = env["PR_NUMBER"], env["REQUEST_COMMENT_ID"]
    require(
        re.fullmatch(r"[1-9][0-9]{0,19}", number) and re.fullmatch(r"[1-9][0-9]{0,19}", comment_id),
        "numeric attribution",
    )
    require(re.fullmatch(r"ops-[1-9][0-9]{0,19}", operation), "operation ID")
    live = api("GET", "")
    require(
        live.get("full_name") == REPO and live.get("default_branch") == "main", "live repository"
    )
    comment = api("GET", f"issues/comments/{comment_id}")
    owner = live["owner"]
    require(
        comment.get("user", {}).get("id") == owner["id"]
        and comment["user"].get("login") == owner["login"],
        "owner required",
    )
    require(
        comment.get("author_association") == "OWNER" and comment["user"].get("type") == "User",
        "owner association",
    )
    require(
        comment.get("issue_url") == f"https://api.github.com/repos/{REPO}/issues/{number}",
        "comment PR binding",
    )
    op, expected_sha, _, inputs = command(comment.get("body", ""))
    require(op == "server-" + action and expected_sha == sha, "command binding")
    require(operation == (inputs["operation_id"] or "ops-" + comment_id), "operation binding")
    validate_pr(api("GET", f"pulls/{number}"), int(number), sha)
    if action in {"adopt-runner", "adopt-staging-runner"}:
        release_gates(api, op, sha, inputs)
    if action in {"prepare", "restore"}:
        green_checks(api, sha)
    # A trusted dispatcher claim must exist; a direct workflow_dispatch is not an admission shortcut.
    marker = f"<!-- pullup-server-{action}-v1:{number}:{sha}:ops-{comment_id} -->"
    claim = None
    for page in range(1, 101):
        comments = api("GET", f"issues/{number}/comments?per_page=100&page={page}")
        for item in comments:
            if item.get("user", {}).get("id") == BOT_ID and marker in item.get("body", ""):
                if action == "adopt-staging-runner":
                    require(
                        claim is None and item["user"].get("login") == "github-actions[bot]",
                        "ambiguous staging claim",
                    )
                claim = item
        if len(comments) < 100:
            break
    else:
        raise Refused("claim pagination limit")
    require(claim is not None, "dispatcher claim required")
    recovery = re.search(
        r"<!-- pullup-prepare-recovery-v1:([1-9][0-9]{0,19}):([1-9][0-9]{0,19}):([1-9][0-9]*) -->",
        claim["body"],
    )
    if "pullup-prepare-recovery-v1" in claim["body"]:
        require(recovery is not None and action == "prepare", "invalid recovery provenance")
        original, recovery_id, dispatcher_id = recovery.groups()
        require(original == comment_id and recovery_id != original, "recovery original binding")
        validate_prepare_comment(comment, owner, number, sha)
        recovery_comment = api("GET", f"issues/comments/{recovery_id}")
        validate_prepare_comment(
            dict(
                recovery_comment,
                body=(
                    f"/pullup server-prepare {sha}"
                    if recovery_comment.get("body")
                    == f"/pullup server-prepare-recover {sha} {original}"
                    else ""
                ),
            ),
            owner,
            number,
            sha,
        )
    match = re.search(r"(?:dispatcher run |actions/runs/)([1-9][0-9]*)", claim["body"])
    require(match is not None, "dispatcher origin required")
    if recovery:
        require(match[1] == dispatcher_id, "recovery dispatcher binding")
    run = api("GET", "actions/runs/" + match[1])
    require(
        run.get("path") == ".github/workflows/cloud-command-dispatch.yml"
        and run.get("event") == "issue_comment"
        and run.get("head_branch") == "main",
        "untrusted dispatcher run",
    )
    if action in {"adopt-runner", "adopt-staging-runner"}:
        from rollback_r1_recovery import original_comment
        from rollback_r1_recovery_client import provenance

        require(
            env.get("GITHUB_REF") == "refs/heads/main"
            and env.get("GITHUB_RUN_ATTEMPT") == "1"
            and re.fullmatch(r"[0-9a-f]{40}", env.get("GITHUB_SHA", "")),
            "trusted first-attempt adoption required",
        )
        original_comment(comment, owner, number, f"/pullup server-{action} {sha}", require)
        require(comment.get("id") == int(comment_id), "live comment identity")
        provenance(api, env, owner, match[1], WORKFLOW)
        release_gates(api, op, sha, inputs)
    return int(number), action, sha, operation


def github_api(method, path, body=None):
    request = urllib.request.Request(
        f"https://api.github.com/repos/{REPO}" + ("/" + path if path else ""),
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Authorization": "Bearer " + os.environ["GH_TOKEN"],
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    # Never automatically retry a write, including a receipt comment.
    with urllib.request.urlopen(request, timeout=20) as response:
        raw = response.read()
        return json.loads(raw) if raw else None


def ssh_call(root, host, action, sha, operation):
    remote = f"prod-control {action} {sha} {operation}"
    result = subprocess.run(
        [
            "ssh",
            "-i",
            str(root / "key"),
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "UserKnownHostsFile=" + str(root / "known_hosts"),
            "-o",
            "ConnectTimeout=15",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=2",
            "root@" + host,
            remote,
        ],
        capture_output=True,
        timeout=150,
        check=False,
    )
    require(result.returncode == 0, "SSH outcome uncertain; query existing operation receipt")
    receipt = safe_receipt(result.stdout, sha, operation)
    require(action == "receipt" or receipt.get("action") == action, "receipt action")
    return receipt


def main():
    number, action, sha, operation = authorize(github_api, os.environ)
    host = os.environ["VPS_HOST"]
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", host), "host")
    require(
        os.environ.get("KEY") and os.environ.get("HOST_KEY_SHA256"),
        "existing key and pinned host fingerprint required",
    )
    with tempfile.TemporaryDirectory(prefix="pullup-control-") as directory:
        root = Path(directory)
        (root / "key").write_text(os.environ["KEY"] + "\n")
        (root / "key").chmod(0o600)
        scan = subprocess.run(
            ["ssh-keyscan", "-T", "15", "-t", "ed25519", host],
            capture_output=True,
            timeout=20,
            check=False,
        )
        require(scan.returncode == 0 and scan.stdout, "host key unavailable")
        (root / "known_hosts").write_bytes(scan.stdout)
        fingerprint = subprocess.run(
            ["ssh-keygen", "-lf", str(root / "known_hosts"), "-E", "sha256"],
            capture_output=True,
            text=True,
            check=True,
        )
        require(
            all(
                line.split()[1] == os.environ["HOST_KEY_SHA256"]
                for line in fingerprint.stdout.splitlines()
            ),
            "host key fingerprint mismatch",
        )
        try:
            result = ssh_call(root, host, action, sha, operation)
            deadline = time.monotonic() + 1100
            while result["state"] == "RUNNING" and time.monotonic() < deadline:
                time.sleep(10)
                result = ssh_call(root, host, "receipt", sha, operation)
        except (Refused, OSError, ValueError, subprocess.SubprocessError):
            result = {
                "operation_id": operation,
                "candidate": sha,
                "action": action,
                "stage": "transport",
                "state": "UNKNOWN",
                "next_step": "query-receipt-no-blind-retry",
            }
    print(json.dumps(result, sort_keys=True))
    run_url = f"https://github.com/{REPO}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    github_api(
        "POST",
        f"issues/{number}/comments",
        {
            "body": f"<!-- pullup-server-result:{operation}:{action} -->\nServer operation `{operation}` / `{action}` / `{sha}`.\n"
            + "```json\n"
            + json.dumps(result, sort_keys=True, indent=2)
            + "\n```\n"
            + run_url
            + "\nIf state is UNKNOWN/RUNNING, request server-receipt for the same operation ID. Never replay the changing command."
        },
    )
    if result["state"] != "VERIFIED":
        raise SystemExit(1)


if __name__ == "__main__":
    try:
        main()
    except (
        Refused,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
        subprocess.SubprocessError,
    ):
        # No exception strings: an SSH/HTTP exception may contain URLs, key data or response bodies.
        print(
            "Server control refused or interrupted; inspect durable operation and Actions. No automatic retry."
        )
        raise SystemExit(1) from None
