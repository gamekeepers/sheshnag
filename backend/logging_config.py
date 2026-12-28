"""Logging setup for the backend process.

uvicorn configures only its own loggers, so without this the root logger stays
at WARNING and every `logger.info` in the backend is dropped (#225).
"""

import logging
import os

LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def configure_logging() -> None:
    """Send the backend's records to stderr at LOG_LEVEL (default INFO).

    uvicorn's loggers have their own handlers and do not propagate to the root,
    so their lines are not printed twice.
    """
    level = os.getenv("LOG_LEVEL", "").strip().upper() or "INFO"
    if level not in LEVELS:
        raise RuntimeError(
            f"Invalid LOG_LEVEL {os.getenv('LOG_LEVEL')!r}. Use one of: {', '.join(LEVELS)}."
        )
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger().setLevel(level)
