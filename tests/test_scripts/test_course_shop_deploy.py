"""Validate the storefront configuration without depending on a Docker daemon."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.skipif(not shutil.which("docker"), reason="Docker Compose required")
def test_shop_requires_its_own_profile_and_only_exposes_loopback(tmp_path):
    shutil.copy(ROOT / "docker-compose.yml", tmp_path)
    (tmp_path / ".env").write_text("GITHUB_TOKEN=unrelated\n", encoding="utf-8")

    def services(*args):
        return json.loads(subprocess.check_output(
            ["docker", "compose", *args, "config", "--format", "json"], cwd=tmp_path,
            env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        ))["services"]

    assert "shop" not in services()
    shop = services("--profile", "shop")["shop"]
    assert shop["ports"][0]["host_ip"] == "127.0.0.1"
    assert shop["ports"][0]["published"] != services()["web"]["ports"][0]["published"]
    assert "app.web.shop:app" in shop["command"] and "--no-access-log" in shop["command"]
    assert "GITHUB_TOKEN" not in shop["environment"]
    assert shop["logging"]["options"]["max-file"] == "3"
    assert shop["depends_on"]["db"]["condition"] == "service_healthy"


def test_course_shop_proxy_is_separate_and_does_not_log_queries():
    proxy = (ROOT / "deploy/nginx/course-shop.conf.template").read_text()
    assert "listen 443 ssl" in proxy and "proxy_set_header Host $host;" in proxy
    assert "access_log off;" in proxy and "proxy_pass http://127.0.0.1:" in proxy
    assert "proxy_pass http://127.0.0.1:8001" not in proxy


@pytest.mark.skipif(not shutil.which("docker"), reason="Docker Compose required")
def test_preflight_refuses_shell_drift_without_printing_values(tmp_path):
    shutil.copy(ROOT / "docker-compose.yml", tmp_path)
    (tmp_path / ".env").write_text(
        "BOT_TOKEN=hidden-value\nCOURSE_PILOT_IDS=15698\nCOURSE_SALES_PAUSED=true\n",
        encoding="utf-8",
    )

    def run(**overrides):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts/check_course_shop_config.py")],
            cwd=tmp_path, env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), **overrides},
            capture_output=True, text=True, check=False,
        )
        for value in ("hidden-value", "15698", "private-override"):
            assert value not in result.stdout + result.stderr
        return result

    assert run().returncode == 0
    drift = run(COURSE_PILOT_IDS="all", COURSE_SALES_PAUSED="false", BOT_TOKEN="private-override")
    assert drift.returncode == 1
    assert drift.stdout.strip() == "MISMATCH BOT_TOKEN COURSE_PILOT_IDS COURSE_SALES_PAUSED"
    (tmp_path / ".env").unlink()
    unavailable = run()
    assert unavailable.returncode == 1
    assert unavailable.stdout.strip() == "UNVERIFIED"
    assert not unavailable.stderr
