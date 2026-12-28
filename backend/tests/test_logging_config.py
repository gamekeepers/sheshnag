"""The backend's INFO records were dropped because nothing configured logging (#225)."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]

# A fresh interpreter: pytest puts its own handlers on the root logger.
SCRIPT = """
import logging, logging.config
from uvicorn.config import LOGGING_CONFIG
from logging_config import configure_logging

logging.config.dictConfig(LOGGING_CONFIG)
configure_logging()
logging.getLogger("sweeper").info("swept")
logging.getLogger("uvicorn.error").info("started")
"""


def _run(level=None):
    env = {k: v for k, v in os.environ.items() if k != "LOG_LEVEL"}
    if level is not None:
        env["LOG_LEVEL"] = level
    return subprocess.run(
        [sys.executable, "-c", SCRIPT], cwd=BACKEND, env=env, capture_output=True, text=True
    )


@pytest.mark.parametrize("level", [None, "", "info"])
def test_info_records_are_printed_once(level):
    out = _run(level)
    assert out.returncode == 0, out.stderr
    assert out.stderr.count("INFO sweeper: swept") == 1
    assert (out.stdout + out.stderr).count("started") == 1


def test_log_level_silences_info():
    out = _run("WARNING")
    assert out.returncode == 0, out.stderr
    assert "swept" not in out.stderr


def test_invalid_log_level_stops_startup():
    out = _run("loud")
    assert out.returncode != 0
    assert "Invalid LOG_LEVEL 'loud'" in out.stderr
