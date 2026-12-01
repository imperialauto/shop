"""Keep customer link codes out of the server logs.

Uvicorn's access log prints every request's full address. Approval, invoice, status, calendar,
overlay and webhook links carry their secret code in the address, so anyone who could read the
Railway logs could open them. This filter rewrites the address before the line is written:
the query string is dropped, and any part of the path that looks like a code becomes "…".
"""
from __future__ import annotations

import logging
import re

# A path part right after one of these is a link code, unless it is a plain number (a job id).
TOKEN_PARENTS = frozenset({"ro", "status", "overlay", "railway", "token", "feed"})
_LONG = 16
_NUMBER = re.compile(r"^\d+$")
REDACTED = "…"


def redact_path(full_path: str) -> str:
    """The address with its query dropped and any code-like parts replaced."""
    if not isinstance(full_path, str):
        return full_path
    path, sep, _query = full_path.partition("?")
    parts = path.split("/")
    out = []
    previous = ""
    for part in parts:
        if part and (len(part) >= _LONG or (previous.lower() in TOKEN_PARENTS and not _NUMBER.match(part))):
            # keep a short, harmless file extension so the line still says what was fetched
            ext = ""
            if "." in part and len(part.rsplit(".", 1)[1]) <= 4:
                ext = "." + part.rsplit(".", 1)[1]
            out.append(REDACTED + ext)
        else:
            out.append(part)
        previous = part
    return "/".join(out) + ("?" + REDACTED if sep else "")


class AccessLogRedactor(logging.Filter):
    """For uvicorn.access: its args are (client, method, full_path, http_version, status)."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3:
            record.args = args[:2] + (redact_path(args[2]),) + args[3:]
        return True


def install() -> None:
    """Add the filter to uvicorn's access logger once. Safe to call more than once."""
    logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, AccessLogRedactor) for f in logger.filters):
        logger.addFilter(AccessLogRedactor())
