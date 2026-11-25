"""Server settings, read from environment variables (spec section 5)."""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


class ConfigError(Exception):
    """A setting is missing or invalid; the message names the variable."""


@dataclass(frozen=True)
class Settings:
    """Everything the server needs to start. Tests construct this directly."""

    admin_password: str
    session_secret: str
    db_path: Path = Path("till-server.db")
    bind: str = "127.0.0.1:8000"
    timezone: str = "Europe/Ljubljana"
    week_start: int = 0  # as datetime.weekday(): 0 is Monday

    def __post_init__(self) -> None:
        if not self.admin_password:
            raise ConfigError("TILL_ADMIN_PASSWORD is required")
        if not self.session_secret:
            raise ConfigError("TILL_SESSION_SECRET is required")
        if not 0 <= self.week_start <= 6:
            raise ConfigError("TILL_WEEK_START must be a weekday name")
        host, _, port = self.bind.rpartition(":")
        if not host or not port.isdigit():
            raise ConfigError("TILL_BIND must look like host:port")
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ConfigError(f"TILL_TIMEZONE is not a known time zone: {self.timezone}") from exc

    @property
    def host(self) -> str:
        return self.bind.rpartition(":")[0]

    @property
    def port(self) -> int:
        return int(self.bind.rpartition(":")[2])

    @property
    def tzinfo(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] = os.environ) -> "Settings":
        weekday = environ.get("TILL_WEEK_START", "monday").strip().lower()
        if weekday not in WEEKDAYS:
            raise ConfigError(f"TILL_WEEK_START must be one of: {', '.join(WEEKDAYS)}")
        return cls(
            admin_password=environ.get("TILL_ADMIN_PASSWORD", ""),
            session_secret=environ.get("TILL_SESSION_SECRET", ""),
            db_path=Path(environ.get("TILL_DB_PATH", "till-server.db")),
            bind=environ.get("TILL_BIND", "127.0.0.1:8000"),
            timezone=environ.get("TILL_TIMEZONE", "Europe/Ljubljana"),
            week_start=WEEKDAYS.index(weekday),
        )
