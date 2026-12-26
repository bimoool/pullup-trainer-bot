#!/usr/bin/env python3
"""Installed root-only, exact allowlist. No candidate code execution or user output."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

REPO = Path("/root/pullup-trainer-bot")
BIN = Path(__file__).resolve().parent
BACKUPS = Path("/root/backups")
LEDGER = BACKUPS / "cloud-operations"
STAGING_LOCK = Path("/home/deploy/.deploy-staging.lock")
ACTIONS = {"readiness", "prepare", "restore", "receipt", "adopt-runner", "adopt-staging-runner"}
AUTHORIZED_KEYS = Path("/root/.ssh/authorized_keys")
INITIAL_RUNNER_HASH = "7a1d42c1653fc443095b28809b888f110a3110b875eed58ecd5affc4f70d0dde"
SHA_RE = r"[0-9a-f]{40}"
OP_RE = r"ops-[1-9][0-9]{0,19}"
RUNNERS = (
    "deploy-production-guarded-run.sh",
    "rollback-production-guarded.sh",
    "prod-guarded-dispatch.sh",
)
BUNDLE_RELEASES = Path("/root/bin/control-plane/releases")
STAGING_RUNNER = "deploy-staging-guarded-run.sh"
# Reviewed staging baseline from #515. Later updates use only the last verified receipt.
INITIAL_STAGING_HASH = "dc6a5b3bc1ee59e74a39da68e4602135519e8425f2ebe3b6862e7cf2542d7af0"
STAGING_ROOT_UID = 0
STAGING_RUNNER_LIMIT = 262144


class Refused(Exception):
    """Only fixed codes are exported. Subprocess output is never exception text."""


def require(value, code):
    if not value:
        raise Refused(code)


def parse_args(args):
    require(len(args) == 3, "ARGUMENTS")
    action, sha, operation = args
    require(action in ACTIONS, "ACTION")
    require(re.fullmatch(SHA_RE, sha) is not None, "SHA")
    require(re.fullmatch(OP_RE, operation) is not None, "OPERATION_ID")
    return action, sha, operation


def now():
    return datetime.now(UTC).isoformat()


def regular(path):
    st = path.lstat()
    require(
        stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid() and not st.st_mode & 0o022,
        "UNTRUSTED_FILE",
    )
    return st


def trusted_directory(path):
    st = path.lstat()
    require(
        stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid() and not st.st_mode & 0o022,
        "UNTRUSTED_DIRECTORY",
    )


class Receipts:
    def __init__(self, root):
        self.root = root
        trusted_directory(root)

    def path(self, operation):
        require(re.fullmatch(OP_RE, operation) is not None, "OPERATION_ID")
        return self.root / (operation + ".json")

    def read(self, operation):
        path = self.path(operation)
        regular(path)
        require(path.stat().st_size <= 32768, "RECEIPT_SIZE")
        return json.loads(path.read_text())

    def claim(self, operation, action, sha):
        path = self.path(operation)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            old = self.read(operation)
            require(old.get("candidate") == sha and old.get("action") == action, "RECEIPT_BINDING")
            return old  # RUNNING/FAILED/UNKNOWN is never automatically replayed.
        with os.fdopen(fd, "w") as target:
            json.dump(
                {
                    "operation_id": operation,
                    "action": action,
                    "candidate": sha,
                    "stage": "claimed",
                    "state": "RUNNING",
                    "observed_at": now(),
                    "next_step": "query-receipt",
                },
                target,
            )
            target.flush()
            os.fsync(target.fileno())
        sync_directory(self.root)
        return None

    def write(self, operation, data):
        path = self.path(operation)
        regular(path)
        fd, name = tempfile.mkstemp(prefix=".receipt-", dir=self.root)
        try:
            with os.fdopen(fd, "w") as target:
                os.fchmod(target.fileno(), 0o600)
                json.dump(data, target, sort_keys=True)
                target.flush()
                os.fsync(target.fileno())
            regular(path)
            os.replace(name, path)
            sync_directory(self.root)
        finally:
            if os.path.exists(name):
                os.unlink(name)


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def private_file(path):
    info = regular(path)
    require(not info.st_mode & 0o077, "PRIVATE_FILE_REQUIRED")
    return info


def atomic_private(path, blob, mode=0o600):
    fd, name = tempfile.mkstemp(prefix=".runner-adopt-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as target:
            os.fchmod(target.fileno(), mode)
            target.write(blob)
            target.flush()
            os.fsync(target.fileno())
        os.replace(name, path)
        sync_directory(path.parent)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def trusted_main(sha):
    origin = command(["git", "-C", str(REPO), "remote", "get-url", "origin"]).decode().strip()
    require(
        origin
        in {
            "https://github.com/bimoool/pullup-trainer-bot.git",
            "git@github.com:bimoool/pullup-trainer-bot.git",
        },
        "ORIGIN",
    )
    # Candidate must already exist (execute checks this). Fetch only the fixed trusted
    # main ref, never a caller-controlled object/ref/URL; no checkout or service change.
    command(
        [
            "git",
            "-C",
            str(REPO),
            "fetch",
            "--no-tags",
            "--no-write-fetch-head",
            "origin",
            "main:refs/remotes/origin/main",
        ],
        timeout=60,
    )
    candidate_tree = command(["git", "-C", str(REPO), "rev-parse", sha + "^{tree}"]).strip()
    trusted_tree = command(
        ["git", "-C", str(REPO), "rev-parse", "refs/remotes/origin/main^{tree}"]
    ).strip()
    require(
        candidate_tree == trusted_tree and re.fullmatch(rb"[0-9a-f]{40}", candidate_tree),
        "TRUSTED_MAIN_TREE",
    )


def adopt_runner(sha, operation):
    # Versioned bundles activate together through the independent stable supervisor.
    require(BIN.parent != BUNDLE_RELEASES, "CONTROLLER_BUNDLE_REQUIRED")
    # Called only after the durable operation claim, all three locks and busy checks.
    # Fixed source and destination; no candidate program is executed (bash -n only).
    runner = BIN / "deploy-production-guarded-run.sh"
    protected = [
        BIN / name
        for name in [
            "server-control.py",
            "prod-guarded-dispatch.sh",
            "rollback-production-guarded.sh",
        ]
    ] + [AUTHORIZED_KEYS]
    before = {}
    for path in [runner, *protected]:
        info = private_file(path)
        before[path] = (info.st_dev, info.st_ino, sha256(path))
    state_path = LEDGER / "runner-adopted.json"
    expected = INITIAL_RUNNER_HASH
    if state_path.exists() or state_path.is_symlink():
        private_file(state_path)
        state = json.loads(state_path.read_text())
        require(state.get("state") == "VERIFIED", "ADOPTION_UNCERTAIN")
        expected = state.get("runner_sha256")
        require(
            isinstance(expected, str) and re.fullmatch(r"[0-9a-f]{64}", expected), "ADOPTION_STATE"
        )
    trusted_main(sha)
    blob = command(
        ["git", "-C", str(REPO), "show", sha + ":deploy/deploy-production-guarded-run.sh"]
    )
    require(0 < len(blob) <= 262144, "RUNNER_SIZE")
    candidate = hashlib.sha256(blob).hexdigest()
    old = runner.read_bytes()
    actual = hashlib.sha256(old).hexdigest()
    require(actual in {expected, candidate}, "UNKNOWN_RUNNER")
    # The temp is root-only and discarded without execution.
    with tempfile.NamedTemporaryFile(prefix=".runner-syntax-", dir=LEDGER) as syntax:
        syntax.write(blob)
        syntax.flush()
        command(["bash", "-n", syntax.name])
    backup = LEDGER / (operation + ".runner-before")
    fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as target:
        target.write(old)
        target.flush()
        os.fsync(target.fileno())
    sync_directory(LEDGER)
    state = {
        "state": "RUNNING",
        "operation_id": operation,
        "candidate": sha,
        "runner_sha256": candidate,
        "previous_sha256": actual,
    }
    atomic_private(state_path, json.dumps(state, sort_keys=True).encode())
    # Refuse intervening file changes; locks also serialize every supported entry point.
    for path, identity in before.items():
        info = private_file(path)
        require((info.st_dev, info.st_ino, sha256(path)) == identity, "INSTALLATION_CHANGED")
    if actual != candidate:
        atomic_private(runner, blob, 0o700)
    require(sha256(runner) == candidate, "RUNNER_VERIFY")
    private_file(runner)
    for path in protected:
        info = private_file(path)
        require((info.st_dev, info.st_ino, sha256(path)) == before[path], "PROTECTED_FILE_CHANGED")
    state["state"] = "VERIFIED"
    atomic_private(state_path, json.dumps(state, sort_keys=True).encode())
    return {
        "runner_adopted": True,
        "previous_sha256": actual,
        "runner_sha256": candidate,
        "protected_files_unchanged": True,
    }


def restore_budget(available_ram_mib, free_disk_mib, database_mib):
    require(0 < database_mib <= 1024, "DATABASE_BUDGET")
    # tmpfs is capped and charged to the isolated container's memory cgroup.
    data_mib = max(256, database_mib * 4 + 128)
    require(data_mib <= 1024, "RESTORE_DISK_BUDGET")
    required_disk = 3072 + data_mib + max(256, database_mib * 2)
    require(available_ram_mib >= 784, "RAM_RESERVE")
    require(free_disk_mib >= required_disk, "DISK_RESERVE")
    return {
        "required_ram_mib": 784,
        "required_disk_mib": required_disk,
        "pg_memory_mib": 256,
        "data_limit_mib": data_mib,
    }


def restore_container_args(name, image, data_mib):
    require(
        re.fullmatch(r"pullup-restore-ops-[1-9][0-9]{0,19}", name) is not None, "CONTAINER_NAME"
    )
    require(re.fullmatch(r"sha256:[0-9a-f]{64}", image) is not None, "IMAGE_ID")
    require(256 <= data_mib <= 1024, "DATA_LIMIT")
    return [
        "docker",
        "run",
        "-d",
        "--name",
        name,
        "--label",
        "pullup.control.operation=" + name.removeprefix("pullup-restore-"),
        "--network",
        "none",
        "--memory",
        "256m",
        "--memory-swap",
        "256m",
        "--cpus",
        "0.5",
        "--pids-limit",
        "128",
        "--restart",
        "no",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--user",
        "999:999",
        "--tmpfs",
        f"/var/lib/postgresql/data:rw,nosuid,nodev,noexec,size={data_mib}m,uid=999,gid=999,mode=0700",
        "--tmpfs",
        "/var/run/postgresql:rw,nosuid,nodev,noexec,size=8m,uid=999,gid=999,mode=0700",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,noexec,size=16m,mode=1777",
        "-e",
        "POSTGRES_HOST_AUTH_METHOD=trust",
        "-e",
        "POSTGRES_DB=verify",
        image,
        "postgres",
        "-c",
        "shared_buffers=32MB",
        "-c",
        "max_connections=8",
        "-c",
        "maintenance_work_mem=16MB",
        "-c",
        "work_mem=2MB",
        "-c",
        "max_wal_size=128MB",
        "-c",
        "min_wal_size=32MB",
        "-c",
        "temp_file_limit=65536",
    ]


def command(args, timeout=25):
    try:
        result = subprocess.run(args, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise Refused("COMMAND_TIMEOUT") from None
    require(result.returncode == 0, "COMMAND_FAILED")
    return result.stdout


def sha256(path):
    regular(path)
    h = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1048576), b""):
            h.update(chunk)
    return h.hexdigest()


def resources():
    mem = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
    return int(mem["MemAvailable"].split()[0]) // 1024, shutil.disk_usage(REPO).free // 1048576


def project_memory_mib(project, scopes):
    """Best-effort working sets for this Compose project only. Never sample all of Docker."""
    try:
        rows = (
            command(
                [
                    "docker",
                    "ps",
                    "--no-trunc",
                    "--filter",
                    "label=com.docker.compose.project=" + project,
                    "--format",
                    '{{.ID}} {{json (.Label "com.docker.compose.service")}}',
                ],
                timeout=5,
            )
            .decode()
            .splitlines()
        )
        services = {}
        for row in rows:
            match = re.fullmatch(r'([a-f0-9]{64}) "(app|web|db|redis|shop)"', row)
            if not match or match[1] in services or match[2] in services.values():
                return None
            services[match[1]] = match[2]
        if not services:
            return {}

        rows = (
            command(
                [
                    "docker",
                    "stats",
                    "--no-stream",
                    "--no-trunc",
                    "--format",
                    "{{.ID}} {{.MemUsage}}",
                    *services,
                ],
                timeout=5,
            )
            .decode()
            .splitlines()
        )
        remaining = services.copy()
        usage = {}
        for row in rows:
            match = re.fullmatch(
                r"([a-f0-9]{64}) ([0-9]{1,12}(?:[.][0-9]{1,9})?)(B|KiB|MiB|GiB|TiB)"
                r" / [1-9][0-9]*(?:[.][0-9]+)?(?:B|KiB|MiB|GiB|TiB)",
                row,
            )
            if not match or match[1] not in remaining:
                return None
            multiplier = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4}
            mib = int(Decimal(match[2]) * multiplier[match[3]] / 1048576)
            if mib > 2**31 - 1:
                return None
            usage[remaining.pop(match[1])] = mib
        if remaining:
            return None
        prefix = "production" if project == "pullup-trainer-bot" else "staging"
        for cid, name in services.items():
            scopes[cid] = "unknown" if cid in scopes else f"{prefix}.{name}"
        return usage
    except (OSError, Refused, UnicodeError):
        return None


# Fixed buckets only. Process labels are untrusted hints, never cleanup targets.
PROC = Path("/proc")
MEMORY_GROUPS = {
    "docker": {"dockerd", "docker-proxy", "containerd", "containerd-shim", "runc"},
    "builder": {"buildkitd", "buildkit-runc", "buildctl", "docker-buildx"},
    "database": {"postgres", "redis-server", "mysqld", "mariadbd"},
    "python": {"python", "python3", "python3.12", "uvicorn", "gunicorn"},
    "node": {"node", "nodejs", "npm"},
    "proxy": {"nginx", "caddy", "traefik", "apache2"},
    "system": {"systemd", "systemd-journal", "sshd", "rsyslogd", "snapd"},
}


def proc_field(fd, name):
    with open(name, "rb", opener=lambda path, flags: os.open(path, flags, dir_fd=fd)) as f:
        return f.read(4096)


def memory_scope(raw, scopes):
    """Use the memory controller's hierarchy, never a partial ID or a process label."""
    if len(raw) >= 4096 or not raw.endswith(b"\n"):
        return "unknown"
    legacy, unified = [], []
    for line in raw[:-1].split(b"\n"):
        parts = line.split(b":", 2)
        if len(parts) != 3 or not parts[0].isdigit():
            return "unknown"
        hierarchy, controllers, path = parts
        if not path.startswith(b"/") or any(p in (b".", b"..") for p in path.split(b"/")):
            return "unknown"
        if hierarchy == b"0" and not controllers:
            unified.append(path)
        elif hierarchy != b"0" and b"memory" in controllers.split(b","):
            legacy.append(path)
    paths = legacy or unified
    if len(paths) != 1 or len(unified) > 1:
        return "unknown"
    path = paths[0]
    container = re.fullmatch(
        rb"/(?:system\.slice/docker-([0-9a-f]{64})\.scope|docker/([0-9a-f]{64}))(?:/[^/]+)*", path
    )
    if container:
        cid = (container[1] or container[2]).decode("ascii")
        return scopes.get(cid, "unmapped_container")
    if path in (b"/system.slice/docker.service", b"/system.slice/containerd.service"):
        return "docker_engine"
    if path.startswith(b"/system.slice/docker-"):
        return "unknown"
    if path.startswith(b"/system.slice/"):
        return "other_system"
    if path.startswith(b"/user.slice/"):
        return "user_slice"
    return "unknown"


def memory_pairs(totals):
    return {
        group: {"pss_mib": ram // 1024, "swap_pss_mib": swap // 1024}
        for group, (ram, swap) in totals.items()
    }


def process_memory(scopes=None):
    """Aggregate proportional resident and swapped pages, without double-counting shared RAM."""
    deadline = time.monotonic() + 2
    totals = {}
    by_scope = {}
    skipped = scanned = 0
    complete = True
    for entry in PROC.iterdir():
        if not entry.name.isdecimal():
            continue
        if scanned >= 4096 or time.monotonic() >= deadline:
            complete = False
            break
        scanned += 1
        try:
            # Pin the proc directory across reads so PID reuse cannot mix two processes.
            fd = os.open(entry, os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                label = proc_field(fd, "comm").rstrip(b"\n").decode("ascii", errors="replace")
                rollup = proc_field(fd, "smaps_rollup")
                try:
                    scope = memory_scope(proc_field(fd, "cgroup"), scopes or {})
                except OSError:
                    scope = "unknown"
            finally:
                os.close(fd)
            fields = dict(re.findall(rb"^(Pss|SwapPss):[ ]+([0-9]{1,13}) kB$", rollup, re.MULTILINE))
            ram, swap = int(fields[b"Pss"]), int(fields[b"SwapPss"])
        except (OSError, KeyError):
            skipped += 1
            continue
        group = next((k for k, labels in MEMORY_GROUPS.items() if label in labels), "other")
        for table in (totals, by_scope.setdefault(scope, {})):
            amounts = table.setdefault(group, [0, 0])
            amounts[0] += ram
            amounts[1] += swap
    return {
        "complete_scan": complete,
        "unreadable": skipped,
        "groups": memory_pairs(totals),
        "by_scope": {scope: memory_pairs(table) for scope, table in by_scope.items()},
    }


def swap_counters():
    values = dict(re.findall(r"^(pswpin|pswpout) ([0-9]{1,20})$", (PROC / "vmstat").read_text(), re.MULTILINE))
    return int(values["pswpin"]), int(values["pswpout"])


def pressure_sample():
    """Optional Linux PSI totals in microseconds and available memory at this instant."""
    try:
        available = re.search(r"^MemAvailable: +([0-9]{1,13}) kB$", (PROC / "meminfo").read_text(), re.MULTILINE)
        if available and int(available[1]) // 1024 < 2**31:
            mib = int(available[1]) // 1024
        else:
            return None
    except (OSError, UnicodeError):
        return None
    try:
        psi = (PROC / "pressure/memory").read_text()
        totals = dict(re.findall(r"^(some|full) .* total=([0-9]{1,20})$", psi, re.MULTILINE))
        return mib, (int(totals["some"]), int(totals["full"]))
    except (OSError, KeyError, UnicodeError):
        return mib, None


def host_memory(scopes=None):
    try:
        fields = dict(re.findall(
            r"^(AnonPages|Cached|Shmem|SReclaimable|SUnreclaim|Dirty|PageTables|KernelStack): +([0-9]{1,13}) kB$",
            (PROC / "meminfo").read_text(), re.MULTILINE,
        ))
        result = process_memory(scopes)
        result["kernel_mib"] = {name: int(value) // 1024 for name, value in fields.items()}
    except (OSError, UnicodeError):
        return None
    result["swap_activity"] = None
    result["pressure"] = None
    try:
        before = swap_counters()
        first = pressure_sample()
        start = time.monotonic()
        time.sleep(2)
        last = pressure_sample()
        after = swap_counters()
        elapsed = int((time.monotonic() - start) * 1000)
        if first and last and 0 < elapsed < 2**31:
            pressure = {"available_start_mib": first[0], "available_end_mib": last[0], "elapsed_ms": elapsed}
            if first[1] and last[1]:
                some, full = (b - a for a, b in zip(first[1], last[1]))
                if 0 <= full <= some < 2**31:
                    pressure.update(some_us=some, full_us=full)
            result["pressure"] = pressure
        incoming, outgoing = (b - a for a, b in zip(before, after))
        if 0 <= incoming < 2**31 and 0 <= outgoing < 2**31 and 0 < elapsed < 2**31:
            result["swap_activity"] = {
                "in_pages": incoming, "out_pages": outgoing, "elapsed_ms": elapsed,
            }
    except (OSError, KeyError, UnicodeError):
        pass
    return result


def memory_snapshot():
    # Keep optional diagnostics out of resources(), especially the live restore monitor.
    total = swap_used = None
    try:
        fields = dict(
            re.findall(
                r"^(MemTotal|SwapTotal|SwapFree):\s*([0-9]{1,13}) kB$",
                Path("/proc/meminfo").read_text(),
                re.MULTILINE,
            )
        )
        if 0 < int(fields["MemTotal"]) // 1024 < 2**31:
            total = int(fields["MemTotal"]) // 1024
        swap = int(fields["SwapTotal"]) - int(fields["SwapFree"])
        if 0 <= swap // 1024 < 2**31:
            swap_used = swap // 1024
    except (OSError, KeyError, UnicodeError):
        pass
    scopes = {}
    production = project_memory_mib("pullup-trainer-bot", scopes)
    staging = project_memory_mib("pullup-staging", scopes)
    return {
        "host": host_memory(scopes),
        "total_mib": total,
        "swap_used_mib": swap_used,
        "production_mib": production,
        "staging_mib": staging,
    }


def acquire_existing(path):
    expected = path.stat()
    require(not path.is_symlink() and stat.S_ISREG(expected.st_mode), "LOCK_PATH")
    # Reuse the dispatcher's inherited open-file description; opening again would self-deadlock.
    for item in Path("/proc/self/fd").iterdir():
        try:
            current = os.fstat(int(item.name))
            if (current.st_dev, current.st_ino) == (expected.st_dev, expected.st_ino):
                fd = os.dup(int(item.name))
                break
        except OSError:
            continue
    else:
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    require(
        (os.fstat(fd).st_dev, os.fstat(fd).st_ino) == (expected.st_dev, expected.st_ino),
        "LOCK_CHANGED",
    )
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise Refused("BUSY") from None
    return fd


def no_other_operations():
    for pattern in [
        "deploy-production-guarded-run[.]sh",
        "rollback-production-guarded[.]sh",
        "deploy-staging(-guarded)?-run[.]sh",
        "deploy-run[.]sh",
        "pg_restore",
        "pg_dump",
    ]:
        require(
            subprocess.run(
                ["pgrep", "-f", pattern],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            ).returncode
            == 1,
            "CONCURRENT_OPERATION",
        )
    require(
        not command(["docker", "ps", "-aq", "--filter", "label=guarded.run"]).strip(),
        "GUARDED_ONEOFF",
    )


def object_present(sha):
    return (
        subprocess.run(
            ["git", "-C", str(REPO), "cat-file", "-e", sha + "^{commit}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        ).returncode
        == 0
    )


def service(name):
    ids = (
        command(
            [
                "docker",
                "ps",
                "-aq",
                "--filter",
                "label=com.docker.compose.project=pullup-trainer-bot",
                "--filter",
                "label=com.docker.compose.service=" + name,
            ]
        )
        .decode()
        .splitlines()
    )
    require(len(ids) == 1, "SERVICE_COUNT")
    item = json.loads(command(["docker", "inspect", "--format", "{{json .}}", ids[0]]))
    labels = item["Config"]["Labels"]
    require(labels.get("com.docker.compose.project.working_dir") == str(REPO), "PROJECT_PATH")
    require(
        labels.get("com.docker.compose.project.config_files") == str(REPO / "docker-compose.yml"),
        "COMPOSE_PATH",
    )
    require(item["State"]["Running"], "SERVICE_STOPPED")
    return ids[0], item


def query(db, sql):
    # sql is always a literal in installed trusted code, never a client-supplied query.
    return (
        command(
            [
                "docker",
                "exec",
                db,
                "sh",
                "-c",
                'exec psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atqc "$1"',
                "sh",
                sql,
            ]
        )
        .decode()
        .strip()
    )


@contextmanager
def staging_file():
    """Observe only the dispatcher's fixed deploy-owned executable, without following links."""
    fds = []
    try:
        owner = pwd.getpwnam("deploy")
        require(owner.pw_uid > 0 and owner.pw_dir == "/home/deploy", "UNTRUSTED")
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        root = os.open("/", directory_flags)
        fds.append(root)
        chain = []
        for name, uid in [
            (None, STAGING_ROOT_UID),
            ("home", STAGING_ROOT_UID),
            ("deploy", owner.pw_uid),
        ]:
            if name is not None:
                fds.append(os.open(name, directory_flags, dir_fd=fds[-1]))
            info = os.fstat(fds[-1])
            require(
                stat.S_ISDIR(info.st_mode) and info.st_uid == uid and not info.st_mode & 0o7022,
                "UNTRUSTED",
            )
            chain.append((name, info))

        name = STAGING_RUNNER
        fd = os.open(
            name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=fds[-1],
        )
        fds.append(fd)
        before = os.fstat(fd)
        require(
            stat.S_ISREG(before.st_mode)
            and before.st_uid == owner.pw_uid
            and stat.S_IMODE(before.st_mode) == 0o755
            and before.st_nlink == 1
            and 0 < before.st_size <= STAGING_RUNNER_LIMIT,
            "UNTRUSTED",
        )
        # A growing file cannot cause an unbounded read. Metadata/identity checks
        # below discard the digest on in-place writes, renames or path replacement.
        blob = bytearray()
        while len(blob) <= STAGING_RUNNER_LIMIT:
            chunk = os.read(fd, min(65536, STAGING_RUNNER_LIMIT + 1 - len(blob)))
            if not chunk:
                break
            blob.extend(chunk)
        require(len(blob) == before.st_size, "UNKNOWN")

        def identity(info):
            return (
                info.st_dev,
                info.st_ino,
                info.st_mode,
                info.st_uid,
                info.st_gid,
                info.st_nlink,
                info.st_size,
                info.st_mtime_ns,
                info.st_ctime_ns,
            )

        require(identity(os.fstat(fd)) == identity(before), "UNKNOWN")
        require(
            identity(os.stat(name, dir_fd=fds[-2], follow_symlinks=False)) == identity(before),
            "UNKNOWN",
        )
        for index, (entry, info) in enumerate(chain):
            require(identity(os.fstat(fds[index])) == identity(info), "UNKNOWN")
            if entry is not None:
                require(
                    identity(os.stat(entry, dir_fd=fds[index - 1], follow_symlinks=False))
                    == identity(info),
                    "UNKNOWN",
                )
        yield fds[-2], before, bytes(blob)
    except FileNotFoundError as exc:
        raise Refused("UNKNOWN" if len(fds) == 4 else "ABSENT") from exc
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise Refused("UNTRUSTED") from exc
        raise
    finally:
        for fd in reversed(fds):
            os.close(fd)


def staging_installed_hash():
    try:
        with staging_file() as (_, _, blob):
            return "PRESENT", hashlib.sha256(blob).hexdigest()
    except KeyError:
        return "UNKNOWN", None
    except Refused as exc:
        return str(exc), None
    except OSError:
        return "UNKNOWN", None


def staging_candidate_hash(sha, found):
    if not found:
        return "ABSENT", None
    expression = sha + ":deploy/deploy-staging-guarded-run.sh"
    try:
        # Check immutable Git object size before materializing its bytes. This
        # reads metadata only; no checkout, fetch or candidate code execution.
        result = subprocess.run(
            ["git", "-C", str(REPO), "cat-file", "--batch-check"],
            input=(expression + "\n").encode(),
            capture_output=True,
            timeout=25,
            check=False,
        )
        require(result.returncode == 0, "UNKNOWN")
        if result.stdout == (expression + " missing\n").encode():
            return "ABSENT", None
        metadata = re.fullmatch(rb"([0-9a-f]{40}) blob ([0-9]+)\n", result.stdout)
        require(metadata is not None, "UNTRUSTED")
        size = int(metadata[2])
        require(0 < size <= STAGING_RUNNER_LIMIT, "UNTRUSTED")
        blob = command(["git", "-C", str(REPO), "cat-file", "blob", metadata[1].decode()])
        require(len(blob) == size, "UNKNOWN")
        return "PRESENT", hashlib.sha256(blob).hexdigest()
    except Refused as exc:
        return ("UNTRUSTED" if str(exc) == "UNTRUSTED" else "UNKNOWN"), None
    except (OSError, subprocess.SubprocessError):
        return "UNKNOWN", None


def staging_runner_attestation(sha, found):
    installed_state, installed = staging_installed_hash()
    candidate_state, candidate = staging_candidate_hash(sha, found)
    return {
        "installed_state": installed_state,
        "installed": installed,
        "candidate_state": candidate_state,
        "candidate": candidate,
        "match": installed == candidate
        if installed_state == candidate_state == "PRESENT"
        else None,
    }


def staging_source(sha):
    trusted_main(sha)
    path = "deploy/" + STAGING_RUNNER
    entry = command(["git", "-C", str(REPO), "ls-tree", sha, "--", path])
    require(
        re.fullmatch(rb"100755 blob [0-9a-f]{40}\t" + re.escape(path.encode()) + rb"\n", entry),
        "STAGING_SOURCE_MODE",
    )
    state, expected = staging_candidate_hash(sha, True)
    require(state == "PRESENT", "STAGING_SOURCE")
    blob = command(["git", "-C", str(REPO), "cat-file", "blob", sha + ":" + path])
    require(hashlib.sha256(blob).hexdigest() == expected, "STAGING_SOURCE_CHANGED")
    syntax = subprocess.run(
        ["bash", "-n"], input=blob, capture_output=True, timeout=15, check=False
    )
    require(syntax.returncode == 0, "STAGING_SOURCE_SYNTAX")
    return blob


def verify_staging_lock(directory, lock_fd, uid):
    info = os.stat(STAGING_LOCK.name, dir_fd=directory, follow_symlinks=False)
    require(
        os.path.samestat(info, os.fstat(lock_fd))
        and stat.S_ISREG(info.st_mode)
        and info.st_uid == uid
        and info.st_gid == pwd.getpwnam("deploy").pw_gid
        and info.st_nlink == 1
        and not info.st_mode & 0o7113
        and info.st_mode & 0o600 == 0o600,
        "STAGING_LOCK",
    )


def publish_staging(directory, lock_fd, before, previous, blob):
    # Only the already-open, verified deploy directory. No path-based chmod/chown.
    temp = ".staging-runner-" + os.urandom(16).hex()
    fd = os.open(
        temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=directory
    )
    try:
        with os.fdopen(fd, "wb") as target:
            target.write(blob)
            target.flush()
            os.fchmod(fd, 0o755)
            os.fchown(fd, before.st_uid, before.st_gid)
            os.fsync(fd)
            created = os.fstat(fd)
            with staging_file() as (current_dir, current, contents):
                require(
                    os.path.samestat(os.fstat(current_dir), os.fstat(directory))
                    and os.path.samestat(before, current)
                    and contents == previous,
                    "STAGING_CHANGED",
                )
                verify_staging_lock(current_dir, lock_fd, current.st_uid)
                pending = os.stat(temp, dir_fd=directory, follow_symlinks=False)
                require(
                    pending == created
                    and pending.st_ctime_ns == created.st_ctime_ns
                    and pending.st_mtime_ns == created.st_mtime_ns
                    and pending.st_nlink == 1
                    and pending.st_size == len(blob),
                    "STAGING_TEMP",
                )
                os.replace(temp, STAGING_RUNNER, src_dir_fd=directory, dst_dir_fd=directory)
                temp = None
                os.fsync(directory)
    finally:
        if temp is not None:
            os.unlink(temp, dir_fd=directory)


def adopt_staging_runner(sha, operation, lock_fd):
    """Replace one known staging script, never execute it or change the SSH dispatcher."""
    require(BIN.parent == BUNDLE_RELEASES, "CONTROLLER_BUNDLE_REQUIRED")
    blob = staging_source(sha)
    candidate = hashlib.sha256(blob).hexdigest()
    record = LEDGER / "staging-runner-adopted.json"
    expected = INITIAL_STAGING_HASH
    if record.exists() or record.is_symlink():
        private_file(record)
        state = json.loads(record.read_text())
        require(state.get("state") in {"VERIFIED", "UNCHANGED"}, "STAGING_ADOPTION_UNCERTAIN")
        expected = state["previous_sha256" if state["state"] == "UNCHANGED" else "runner_sha256"]

    with staging_file() as (directory, before, previous):
        verify_staging_lock(directory, lock_fd, before.st_uid)
        actual = hashlib.sha256(previous).hexdigest()
        require(actual == expected, "UNKNOWN_STAGING_RUNNER")
        if candidate != actual:
            backup = LEDGER / (operation + ".staging-before")
            fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as target:
                target.write(previous)
                target.flush()
                os.fsync(fd)
            sync_directory(LEDGER)
            require(sha256(backup) == actual, "STAGING_BACKUP")
            state = {
                "operation_id": operation,
                "candidate": sha,
                "previous_sha256": actual,
                "runner_sha256": candidate,
                "state": "RUNNING",
            }
            atomic_private(record, json.dumps(state, sort_keys=True).encode())
            publish_staging(directory, lock_fd, before, previous, blob)
    attestation = staging_runner_attestation(sha, True)
    require(
        attestation["match"] is True and attestation["installed"] == candidate,
        "STAGING_VERIFY",
    )
    if candidate != actual:
        state["state"] = "VERIFIED"
        atomic_private(record, json.dumps(state, sort_keys=True).encode())
    return {"previous_sha256": actual, "staging_runner_attestation": attestation}


def reconcile_staging(store, sha, operation, result):
    """Finish only this receipt/journal after a disconnect. Never republish a runner."""
    record = LEDGER / "staging-runner-adopted.json"
    if result["state"] == "VERIFIED" or not record.exists():
        return result
    locks = []
    try:
        # Receipt SSH calls bypass the outer dispatcher lock. Never race an active writer.
        for path in [BACKUPS / ".prod-actions.lock", BACKUPS / ".prod-guarded.lock", STAGING_LOCK]:
            locks.append(acquire_existing(path))
        result = store.read(operation)
        private_file(record)
        state = json.loads(record.read_text())
        if (
            result["state"] == "VERIFIED"
            or state.get("operation_id") != operation
            or state.get("candidate") != sha
            or result["stage"] == "unchanged"
            or state.get("state") not in {"RUNNING", "VERIFIED", "UNCHANGED"}
        ):
            return result
        backup = LEDGER / (operation + ".staging-before")
        private_file(backup)
        previous = sha256(backup)
        require(previous == state["previous_sha256"], "STAGING_BACKUP")
        with staging_file() as (directory, before, _):
            verify_staging_lock(directory, locks[-1], before.st_uid)
            seen = staging_runner_attestation(sha, True)
            require(seen["candidate"] == state["runner_sha256"], "STAGING_SOURCE_CHANGED")
            require(seen["installed"] in {previous, state["runner_sha256"]}, "STAGING_CHANGED")
            os.fsync(directory)
        if seen["match"] is not True:
            require(state["state"] in {"RUNNING", "UNCHANGED"}, "STAGING_CHANGED")
            # Only the previous known file survived. Retire this attempt without replay.
            state["state"] = "UNCHANGED"
            atomic_private(record, json.dumps(state, sort_keys=True).encode())
            return finish(
                store,
                operation,
                result["action"],
                sha,
                "unchanged",
                "BLOCKED",
                error="STAGING_NOT_PUBLISHED",
            )
        require(state["state"] != "UNCHANGED", "STAGING_CHANGED")
        state["state"] = "VERIFIED"
        atomic_private(record, json.dumps(state, sort_keys=True).encode())
        return finish(
            store,
            operation,
            result["action"],
            sha,
            "reconciled",
            "VERIFIED",
            {"previous_sha256": previous, "staging_runner_attestation": seen},
        )
    except (Refused, KeyError, OSError, ValueError):
        return result
    finally:
        for fd in locks:
            os.close(fd)


def observation(sha):
    available, disk = resources()
    found = object_present(sha)
    result = {
        "production_checkout": command(["git", "-C", str(REPO), "rev-parse", "HEAD"])
        .decode()
        .strip(),
        "candidate_present": found,
        "available_ram_mib": available,
        "free_disk_mib": disk,
        "restore_min_ram_mib": 784,
        "services": {},
        "runner_hashes": {},
    }
    for name in ["app", "web", "db"]:
        db, item = service(name)
        result["services"][name] = {
            "image": item["Image"],
            "health": item["State"].get("Health", {}).get("Status"),
        }
        if name == "db":
            revision = query(db, "select version_num from alembic_version")
            require(re.fullmatch(r"[0-9a-f]{12}", revision) is not None, "ALEMBIC_REVISION")
            result["from_revision"] = revision
    for name in RUNNERS:
        actual = sha256(BIN / name)
        expected = (
            hashlib.sha256(
                command(["git", "-C", str(REPO), "show", sha + ":deploy/" + name])
            ).hexdigest()
            if found
            else None
        )
        result["runner_hashes"][name] = {
            "installed": actual,
            "candidate": expected,
            "match": actual == expected if found else False,
        }
    result["staging_runner_attestation"] = staging_runner_attestation(sha, found)
    result["memory"] = memory_snapshot()
    return result


def finish(store, operation, action, sha, stage, state, facts=None, error=None):
    result = {
        "operation_id": operation,
        "action": action,
        "candidate": sha,
        "stage": stage,
        "state": state,
        "observed_at": now(),
        "facts": facts or {},
        "next_step": "read-result" if state == "VERIFIED" else "operator-review-no-blind-retry",
    }
    if error:
        result["error"] = error
    store.write(operation, result)
    return result


def prepare(sha):
    before = command(["git", "-C", str(REPO), "rev-parse", "HEAD"])
    origin = command(["git", "-C", str(REPO), "remote", "get-url", "origin"]).decode().strip()
    require(
        origin
        in {
            "https://github.com/bimoool/pullup-trainer-bot.git",
            "https://github.com/bimoool/pullup-trainer-bot",
            "git@github.com:bimoool/pullup-trainer-bot.git",
        },
        "ORIGIN_MISMATCH",
    )
    fetched = False
    if not object_present(sha):
        # Literal existing repository and origin; no refspec/URL from a caller.
        try:
            command(["git", "-C", str(REPO), "fetch", "--no-tags", "origin", sha], timeout=90)
        except Refused:
            # Reconcile object presence even when transport timed out; never fetch again here.
            require(object_present(sha), "FETCH_UNCONFIRMED_QUERY_RECEIPT")
        fetched = True
    require(object_present(sha), "OBJECT_MISSING")
    require(command(["git", "-C", str(REPO), "rev-parse", "HEAD"]) == before, "CHECKOUT_CHANGED")
    return {"candidate_present": True, "fetched_once": fetched, "checkout_unchanged": True}


def restore_worker(sha, operation, store):
    import resource

    name = "pullup-restore-" + operation
    work = LEDGER / operation
    stage = "resources"
    creation_attempted = False
    state, error = "FAILED", None
    facts = {"fresh_backup_created": False, "required_ram_mib": 784}
    try:
        available, disk = resources()
        facts.update(available_ram_mib=available, free_disk_mib=disk)
        db, dbinfo = service("db")
        size = int(query(db, "select pg_database_size(current_database())"))
        budget = restore_budget(available, disk, max(1, (size + 1048575) // 1048576))
        # Directory, dump, checksum, two private logs and a receipt replacement.
        require(os.statvfs(LEDGER).f_favail >= 6, "INODE_RESERVE")
        image = dbinfo["Image"]
        env = json.loads(
            command(["docker", "image", "inspect", "--format", "{{json .Config.Env}}", image])
        )
        require("PG_MAJOR=16" in env, "POSTGRES16_REQUIRED")
        require(
            command(["docker", "exec", db, "id", "-u", "postgres"]).strip() == b"999",
            "PG_IMAGE_UID",
        )
        revision = query(db, "select version_num from alembic_version")
        require(re.fullmatch(r"[0-9a-f]{12}", revision), "ALEMBIC_REVISION")
        work.mkdir(mode=0o700)
        dump = work / "consistent.dump"
        stage = "backup"
        with dump.open("xb") as target, (work / "private-backup.log").open("xb") as log:
            os.chmod(dump, 0o600)

            def cap_file():
                resource.setrlimit(resource.RLIMIT_FSIZE, (256 * 1048576, 256 * 1048576))

            p = subprocess.run(
                [
                    "docker",
                    "exec",
                    db,
                    "sh",
                    "-c",
                    'exec pg_dump -U "$POSTGRES_USER" -Fc "$POSTGRES_DB"',
                ],
                stdout=target,
                stderr=log,
                timeout=180,
                preexec_fn=cap_file,
                check=False,
            )
            require(p.returncode == 0 and dump.stat().st_size > 0, "BACKUP_FAILED")
        digest = sha256(dump)
        facts.update(fresh_backup_created=True, backup_sha256=digest, backup_timestamp=now())
        (work / "consistent.dump.sha256").write_text(digest + "  consistent.dump\n")
        stage = "isolation"
        available, disk = resources()
        restore_budget(available, disk, max(1, (size + 1048575) // 1048576))
        # Keep the restore log and atomic receipt possible after writing the dump.
        require(os.statvfs(LEDGER).f_favail >= 2, "INODE_RESERVE")
        exists = subprocess.run(
            ["docker", "container", "inspect", name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        require(exists.returncode != 0, "CONTAINER_EXISTS")
        creation_attempted = True
        command(restore_container_args(name, image, budget["data_limit_mib"]))
        deadline = time.monotonic() + 60
        while subprocess.run(
            ["docker", "exec", name, "pg_isready", "-U", "postgres", "-d", "verify"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        ).returncode:
            require(time.monotonic() < deadline, "PG_START_TIMEOUT")
            require(resources()[0] >= 400, "LIVE_RAM_RESERVE")
            time.sleep(2)
        stage = "restore"
        with dump.open("rb") as source, (work / "private-restore.log").open("xb") as log:
            p = subprocess.Popen(
                [
                    "docker",
                    "exec",
                    "-i",
                    name,
                    "pg_restore",
                    "-U",
                    "postgres",
                    "-d",
                    "verify",
                    "--no-owner",
                    "--no-acl",
                    "--exit-on-error",
                    "--jobs=1",
                ],
                stdin=source,
                stdout=log,
                stderr=log,
            )
            deadline = time.monotonic() + 600
            try:
                while p.poll() is None:
                    require(time.monotonic() < deadline, "RESTORE_TIMEOUT")
                    require(resources()[0] >= 400, "LIVE_RAM_RESERVE")
                    time.sleep(2)
                require(p.returncode == 0, "RESTORE_FAILED")
            finally:
                if p.poll() is None:
                    p.terminate()
                    p.wait(timeout=10)
        stage = "verify"
        sql = "select version_num from alembic_version; select not exists(select 1 from pg_index where not indisvalid or not indisready); select not exists(select 1 from pg_constraint where not convalidated); select 1;"
        answer = (
            command(
                ["docker", "exec", name, "psql", "-U", "postgres", "-d", "verify", "-Atqc", sql]
            )
            .decode()
            .splitlines()
        )
        require(answer == [revision, "t", "t", "1"], "RESTORE_INVARIANTS")
        facts.update(
            backup_sha256=digest,
            schema_revision=revision,
            constraints_valid=True,
            indexes_valid=True,
            sql_readable=True,
            isolated_network="none",
            pg_memory_mib=256,
            single_restore_worker=True,
            production_reserve_mib=400,
            external_recovery="owner-destination-and-access-required",
        )
        stage, state = "verified", "VERIFIED"
    except Refused as exc:
        state, error = "BLOCKED", str(exc)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
        subprocess.SubprocessError,
    ):
        state, error = "FAILED", "INTERNAL_FAILURE_PRIVATE_LOG_ONLY"
    # The durable receipt remains RUNNING until cleanup is positively reconciled.
    # Set this before docker run: a timed-out client may already have created the container.
    try:
        if creation_attempted:
            cleanup_restore_container(name, operation)
        facts["cleanup_verified"] = True
    except (
        Refused,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
        subprocess.SubprocessError,
    ):
        stage, state, error = "cleanup", "FAILED", "CLEANUP_UNCONFIRMED_OPERATOR_REVIEW"
        facts["cleanup_verified"] = False
    return finish(store, operation, "restore", sha, stage, state, facts, error=error)


def cleanup_restore_container(name, operation):
    def present():
        # Successful Docker list with an exact name filter proves absence. An inspect
        # failure alone cannot distinguish absence from a disconnected Docker daemon.
        return bool(
            command(
                [
                    "docker",
                    "container",
                    "ls",
                    "--all",
                    "--quiet",
                    "--filter",
                    "name=^/" + name + "$",
                ]
            ).strip()
        )

    if present():
        label = (
            command(
                [
                    "docker",
                    "inspect",
                    "--format",
                    '{{index .Config.Labels "pullup.control.operation"}}',
                    name,
                ]
            )
            .decode()
            .strip()
        )
        require(label == operation, "CLEANUP_OWNERSHIP")
        command(["docker", "rm", "-f", name])
    require(not present(), "CLEANUP_INCOMPLETE")


def require_root():
    for root in [Path("/"), Path("/root"), BIN, BACKUPS]:
        trusted_directory(root)
    require(os.geteuid() == 0, "ROOT_REQUIRED")


def execute(action, sha, operation):
    require_root()
    if not LEDGER.exists():
        LEDGER.mkdir(mode=0o700)
        sync_directory(BACKUPS)
    store = Receipts(LEDGER)
    if action == "receipt":
        result = store.read(operation)
        require(result.get("candidate") == sha, "RECEIPT_BINDING")
        if result.get("action") == "adopt-staging-runner":
            require(result.get("operation_id") == operation, "RECEIPT_BINDING")
            return reconcile_staging(store, sha, operation, result)
        return result
    old = store.claim(operation, action, sha)
    if old is not None:
        return old
    fds = []
    try:
        for lock in [BACKUPS / ".prod-actions.lock", BACKUPS / ".prod-guarded.lock", STAGING_LOCK]:
            fds.append(acquire_existing(lock))
        no_other_operations()
        if action == "readiness":
            return finish(store, operation, action, sha, "observed", "VERIFIED", observation(sha))
        require(object_present(sha) or action == "prepare", "CANDIDATE_MISSING")
        if action == "prepare":
            return finish(store, operation, action, sha, "object-present", "VERIFIED", prepare(sha))
        if action == "adopt-runner":
            return finish(
                store,
                operation,
                action,
                sha,
                "runner-adopted",
                "VERIFIED",
                adopt_runner(sha, operation),
            )
        if action == "adopt-staging-runner":
            return finish(
                store,
                operation,
                action,
                sha,
                "staging-runner-verified",
                "VERIFIED",
                adopt_staging_runner(sha, operation, fds[-1]),
            )
        require(action == "restore", "ACTION")
        # A detached, bounded worker survives SSH loss; the durable claim is never replayed.
        private_log = LEDGER / (operation + ".worker.log")
        fd = os.open(private_log, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as log:
            subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "_restore", sha, operation],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                pass_fds=tuple(fds),
                start_new_session=True,
            )
        return store.read(operation)
    except Refused as exc:
        return finish(
            store,
            operation,
            action,
            sha,
            "guard",
            "BLOCKED",
            {"runner_state_unknown": True}
            if action in {"adopt-runner", "adopt-staging-runner"}
            else None,
            error=str(exc),
        )
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
        subprocess.SubprocessError,
    ):
        return finish(
            store,
            operation,
            action,
            sha,
            "guard",
            "FAILED",
            facts={"runner_state_unknown": True}
            if action in {"adopt-runner", "adopt-staging-runner"}
            else None,
            error="INTERNAL_FAILURE_PRIVATE_LOG_ONLY",
        )
    finally:
        for fd in fds:
            os.close(fd)


def main():
    os.umask(0o077)
    try:
        if len(sys.argv) == 4 and sys.argv[1] == "_restore":
            require(os.geteuid() == 0, "ROOT_REQUIRED")
            _, sha, operation = parse_args(["restore", *sys.argv[2:]])
            store = Receipts(LEDGER)
            receipt = store.read(operation)
            require(
                receipt.get("candidate") == sha
                and receipt.get("action") == "restore"
                and receipt.get("state") == "RUNNING",
                "WORKER_CLAIM",
            )
            # Linux watchdog: hard wall-clock cap survives orchestrator/SSH disconnect.
            import signal

            signal.signal(
                signal.SIGALRM, lambda *_: (_ for _ in ()).throw(Refused("WORKER_TIMEOUT"))
            )
            signal.alarm(900)
            restore_worker(sha, operation, store)
            return
        print(json.dumps(execute(*parse_args(sys.argv[1:])), sort_keys=True))
    except (Refused, OSError, ValueError):
        print(
            json.dumps(
                {
                    "state": "REFUSED",
                    "stage": "validation",
                    "next_step": "operator-review-no-blind-retry",
                }
            )
        )
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
