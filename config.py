"""Configuration for RestBot (standalone rests management bot)."""

import math
import os
from datetime import datetime, timedelta, timezone


def normalize_tg_id(value):
    if value is None or value == "":
        return 0
    try:
        return int(str(value).strip())
    except (TypeError, ValueError, OverflowError):
        return 0


_CONFIG_PROBLEMS = []


def _env_int(name, default, *, minimum=None):
    raw = os.environ.get(name, str(default)).strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        _CONFIG_PROBLEMS.append(f"{name} must be an integer; using safe default {default}")
        value = int(default)
    if minimum is not None and value < minimum:
        _CONFIG_PROBLEMS.append(f"{name} must be >= {minimum}; using safe default {default}")
        value = int(default)
    return value


def _env_float(name, default, *, minimum=None):
    raw = os.environ.get(name, str(default)).strip()
    try:
        value = float(raw)
        if not math.isfinite(value):
            raise ValueError("value must be finite")
    except (TypeError, ValueError, OverflowError):
        _CONFIG_PROBLEMS.append(f"{name} must be a finite number; using safe default {default}")
        value = float(default)
    if minimum is not None and value < minimum:
        _CONFIG_PROBLEMS.append(f"{name} must be >= {minimum}; using safe default {default}")
        value = float(default)
    return value


BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_ID = normalize_tg_id(os.environ.get("ADMIN_ID", "0"))
LOG_CHANNEL_ID = normalize_tg_id(os.environ.get("LOG_CHANNEL_ID", "0"))

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
DATA_FILE = os.environ.get("DATA_FILE", "rests_data.json").strip() or "rests_data.json"
ALLOW_JSON_BOOTSTRAP = os.environ.get("ALLOW_JSON_BOOTSTRAP", "").strip().lower() in {
    "1", "true", "yes", "on"
}

MSK_TZ = timezone(timedelta(hours=3))


def now_msk():
    return datetime.now(MSK_TZ)


AUTOSAVE_INTERVAL = _env_float("AUTOSAVE_INTERVAL", 5.0, minimum=0.5)
AUTOSAVE_DEBOUNCE = _env_float("AUTOSAVE_DEBOUNCE", 15.0, minimum=0.0)
POLLING_TIMEOUT = _env_int("POLLING_TIMEOUT", 20, minimum=5)


def validate():
    problems = list(_CONFIG_PROBLEMS)
    if not BOT_TOKEN:
        problems.append("BOT_TOKEN is not set")
    if not DATABASE_URL and not ALLOW_JSON_BOOTSTRAP:
        problems.append(
            "DATABASE_URL is not set; set DATABASE_URL for Neon or ALLOW_JSON_BOOTSTRAP=1 for local JSON."
        )
    return problems
