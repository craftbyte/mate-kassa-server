"""What the admin page modules share: form errors, money parsing and template filters.

Templates hold every piece of UI text, so a refused form travels as a short
code (`FormError.code`, like `CatalogueError.code`) that `_errors.html` turns
into a sentence.
"""

import re
from datetime import UTC, datetime
from typing import Any

from fastapi import Request, Response
from jinja2 import pass_context

from till_server.admin import templates

_EUROS = re.compile(r"^([+-]?)(\d{1,12})(?:[.,](\d{1,2}))?$")


class FormError(ValueError):
    """A form was refused. `code` is looked up in templates/_errors.html."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def parse_euros(text: str, *, signed: bool = False) -> int:
    """Turn "2,50", "2.5" or "-3" into cents. Never goes through a float."""
    match = _EUROS.match(text.strip())
    if match is None or (match[1] == "-" and not signed):
        raise FormError("invalid_amount")
    cents = int(match[2]) * 100 + int((match[3] or "").ljust(2, "0"))
    return -cents if match[1] == "-" else cents


def euros(cents: int) -> str:
    """Cents as "12.50" or "-0.05"; the template adds the currency sign."""
    sign = "-" if cents < 0 else ""
    return f"{sign}{abs(cents) // 100}.{abs(cents) % 100:02d}"


@pass_context
def local_time(context: dict[str, Any], timestamp: str | None) -> str:
    """A stored UTC timestamp in the configured time zone, to the minute.

    A till with a wild clock can send year 1 or 9999, which has no local time
    in every zone; such a timestamp is shown in UTC instead of breaking the page.
    """
    if timestamp is None:
        return ""
    moment = datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    tz = context["request"].app.state.settings.tzinfo
    try:
        return moment.astimezone(tz).strftime("%Y-%m-%d %H:%M")
    except OverflowError:
        return timestamp[:16].replace("T", " ") + " UTC"


templates.env.filters["euros"] = euros
templates.env.filters["local_time"] = local_time


def render(request: Request, template: str, context: dict[str, Any], status: int = 200) -> Response:
    return templates.TemplateResponse(request, template, context, status_code=status)
