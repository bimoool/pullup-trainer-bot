"""Use a fresh interpreter so other tests importing the bot cannot mask startup costs."""

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "entrypoint, deferred",
    [("app.main", ["openpyxl"]), ("app.web.main", ["aiogram", "app.bot.handlers", "openpyxl"])],
)
def test_defer_unused_integrations(entrypoint, deferred):
    subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import importlib, sys\n"
                "importlib.import_module(sys.argv[1])\n"
                "loaded = set(sys.argv[2:]).intersection(sys.modules)\n"
                "assert not loaded, loaded\n"
                "if sys.argv[1] == 'app.web.main':\n"
                "    import asyncio\n"
                "    from app.web.routes import _stars_dependencies\n"
                "    bot, error, issue = asyncio.run(asyncio.to_thread(_stars_dependencies))\n"
                "    assert callable(bot) and issubclass(error, Exception) and callable(issue)\n"
                "    assert 'openpyxl' not in sys.modules"
            ),
            entrypoint,
            *deferred,
        ],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        timeout=60,
    )
