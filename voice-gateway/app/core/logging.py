import logging
import sys
from pathlib import Path

import structlog

LOG_DIR = Path("/app/logs")
LOG_FILE = LOG_DIR / "agent.log"


def _build_processors(log_level: str) -> list:
    return [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.JSONRenderer(),
    ]


class _TeeWriter:
    """Writes each log line to both stdout and a log file."""

    def __init__(self, filepath: Path) -> None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self._file = filepath.open("a", buffering=1, encoding="utf-8")

    def write(self, message: str) -> None:
        sys.stdout.write(message)
        self._file.write(message)

    def flush(self) -> None:
        sys.stdout.flush()
        self._file.flush()


def configure_logging(log_level: str = "INFO") -> None:
    level = getattr(logging, log_level.upper(), logging.INFO)
    writer = _TeeWriter(LOG_FILE)

    structlog.configure(
        processors=_build_processors(log_level),
        wrapper_class=structlog.make_filtering_bound_logger(level),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(file=writer),
        cache_logger_on_first_use=True,
    )
