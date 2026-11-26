# Test environment settings: target URL, dedicated database, virtual-user accounts and the contention fixture room; all can be overridden by environment variables.
"""Shared settings for the HTTP load and conflict tests."""

import os
from datetime import date, datetime, timedelta
from urllib.parse import unquote, urlparse
from zoneinfo import ZoneInfo


BASE_URL = os.environ.get("LOAD_BASE_URL", "http://127.0.0.1:5001").rstrip("/")
DATABASE_URL = os.environ.get(
    "LOAD_DATABASE_URL",
    "mysql+pymysql://hero_app:HeroApp2026@127.0.0.1:3306/hero_test_20261116"
    "?charset=utf8mb4",
)

GUEST_PASSWORD = os.environ.get("LOAD_GUEST_PASSWORD", "Load2026!")
MANAGER_EMAIL = os.environ.get("LOAD_MANAGER_EMAIL", "manager@load.test")
MANAGER_PASSWORD = os.environ.get("LOAD_MANAGER_PASSWORD", "Manager2026!")

# A dedicated room type with a single room, so that real inventory does not spread the contention.
CONFLICT_ROOM_TYPE_CODE = "lt-conflict"
CONFLICT_ROOM_TYPE_NAME = "Load Test Single"
CONFLICT_ROOM_NUMBER = "LT901"

HOTEL_ZONE = ZoneInfo("Asia/Shanghai")


def hotel_today():
    """Use the same Beijing calendar day as the application's business clock."""

    return datetime.now(HOTEL_ZONE).date()


def in_days(offset):
    return hotel_today() + timedelta(days=offset)


def database_settings():
    """Return PyMySQL connection arguments parsed from DATABASE_URL."""

    url = urlparse(DATABASE_URL.replace("mysql+pymysql://", "mysql://", 1))
    return {
        "host": url.hostname or "127.0.0.1",
        "port": url.port or 3306,
        "user": unquote(url.username or "root"),
        "password": unquote(url.password or ""),
        "database": (url.path or "/").lstrip("/"),
        "charset": "utf8mb4",
    }


def day_range(start_offset, nights=1):
    start = in_days(start_offset)
    return start, start + timedelta(days=nights)


def iso(day):
    return day.isoformat()
