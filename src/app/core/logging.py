"""Structured logging with structlog, written to stdout (the CLI: stderr).

Pipeline and fixed adjustments: documentation/logging.md#pipeline.
"""

import importlib.util
import logging
import socket
import sys
from typing import TextIO

import structlog
from structlog.typing import EventDict, Processor, WrappedLogger

from app.core.config import Settings


def _console_colors(stream: TextIO) -> bool:
    """Colour the console renderer only on a TTY that can show colours."""
    if not stream.isatty():
        return False
    if sys.platform == "win32":
        # structlog raises without colorama there.
        return importlib.util.find_spec("colorama") is not None
    return True


def _static_fields(environment: str) -> Processor:
    """Return a processor that stamps `hostname` and `environment` on a record."""
    hostname = socket.gethostname()

    def add_fields(_: WrappedLogger, __: str, event_dict: EventDict) -> EventDict:
        event_dict.setdefault("hostname", hostname)
        event_dict.setdefault("environment", environment)
        return event_dict

    return add_fields


def root_level(settings: Settings) -> int:
    """The root logger's level from `LOG_LEVEL`; an unknown name means INFO."""
    return logging.getLevelNamesMapping().get(settings.LOG_LEVEL.upper(), logging.INFO)


def setup_logging(settings: Settings, *, stream: TextIO | None = None) -> None:
    """Configure structlog and stdlib logging from `settings`, once per process.

    A second call (tests, reload) replaces the handler and its settings.

    Args:
        settings: The process settings (`LOG_LEVEL`, `ENVIRONMENT`).
        stream: Where records go; stdout by default. The CLI passes stderr,
            so its results on stdout stay readable for people and scripts.
    """
    out: TextIO = stream or sys.stdout
    level = root_level(settings)
    shared: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.ExceptionRenderer(),
    ]
    renderer: Processor = (
        structlog.dev.ConsoleRenderer(colors=_console_colors(out))
        if settings.is_development
        else structlog.processors.JSONRenderer()
    )
    handler = logging.StreamHandler(out)
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=shared,
            processors=[
                _static_fields(settings.ENVIRONMENT.value),
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                renderer,
            ],
        )
    )
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)

    # uvicorn's own handlers (from its default log config) are dropped so its
    # records, startup errors included, reach the root handler once. A
    # fileConfig() elsewhere in the process (Alembic's env.py) disables every
    # logger that existed before it ran. The request middleware's
    # `http.access` event replaces uvicorn's access log.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers = []
        uvicorn_logger.propagate = True
        uvicorn_logger.disabled = False
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    for name in ("sqlalchemy", "python_multipart"):
        logging.getLogger(name).setLevel(logging.WARNING)
    # taskiq logs whole task messages (recipients, raw tokens) at DEBUG
    # (taskiq/receiver/receiver.py, taskiq/kicker.py): never below INFO.
    logging.getLogger("taskiq").setLevel(max(level, logging.INFO))

    # Everything that depends on `settings` lives in the handler's formatter.
    # Loggers cached on first use keep this chain, which is the same on
    # every call, so a later call still takes effect.
    structlog.configure(
        processors=[*shared, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    """Return a structlog logger named `name`, usually `__name__`."""
    logger: structlog.stdlib.BoundLogger = structlog.get_logger(name)
    return logger
