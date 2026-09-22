from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

CATEGORIES = {
    "NAVIGATION",
    "ACCESS_CHECK",
    "BROWSER",
    "DOM",
    "PARSER",
    "CATALOG",
    "ITEM",
    "REVIEWS",
    "VISUAL",
    "QUALITY",
    "HISTORY",
    "DATABASE",
    "EXPORT",
}


class JsonFormatter(logging.Formatter):
    def format(self, record):
        data = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "category": getattr(record, "category", "GENERAL"),
            "message": record.getMessage(),
        }
        for key in (
            "run_id",
            "contour",
            "operation",
            "entity",
            "url",
            "snapshot_id",
            "reference_snapshot_id",
            "reason",
        ):
            if hasattr(record, key):
                data[key] = getattr(record, key)
        if record.exc_info:
            data["exception"] = self.formatException(record.exc_info)
        return json.dumps(data, ensure_ascii=False)


class HumanFormatter(logging.Formatter):
    """Compact console output for the GUI pipe, with enough diagnostics to be useful."""

    def format(self, record):
        category = getattr(record, "category", "GENERAL")
        base = f"{record.levelname} [{category}] {record.getMessage()}"
        extras = []
        for key in ("contour", "entity", "reason"):
            value = getattr(record, key, None)
            if value not in (None, ""):
                extras.append(f"{key}={value}")
        if extras and (record.levelno >= logging.WARNING or category in {"QUALITY", "HISTORY"}):
            base += " | " + " | ".join(extras)
        return base


def setup_logging(log_path: Path, debug=False):
    log_path.parent.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger("avito_collector")
    root.setLevel(logging.DEBUG if debug else logging.INFO)
    root.handlers.clear()

    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(JsonFormatter())
    root.addHandler(file_handler)

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(HumanFormatter())
    root.addHandler(stream_handler)
    return root


def log(logger, level, category, message, **extra):
    if category not in CATEGORIES:
        category = "GENERAL"
    logger.log(level, message, extra={"category": category, **extra})
