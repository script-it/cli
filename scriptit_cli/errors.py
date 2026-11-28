"""The exception hierarchy.

Every failure the user should see as one line rather than a traceback derives
from :class:`ScriptItError`. Handlers catch the base, so a new error type is
covered everywhere the day it is added — the previous per-type tuples meant
each new call site had to remember the full list, and one eventually would not.

Each error carries what its error object reports (``output.error_object``):
``type``, a stable class of error a caller branches on (OpenTelemetry's
``error.type``: predictable and low in number), the message for a person, and
the values that came with it, such as a refusal's ``status_code`` and ``code``.
"""

from __future__ import annotations

from typing import Any, Optional


class ScriptItError(RuntimeError):
    """Anything the CLI should report as a message, not a stack trace."""

    type = "failed"

    def __init__(self, message: str, *, type: Optional[str] = None, **members: Any) -> None:
        super().__init__(message)
        if type is not None:
            self.type = type
        self.members = members


class RemoteAuthError(ScriptItError):
    """Credential problems: not logged in, refresh failed, store unusable."""

    type = "auth_failed"


class RemoteError(ScriptItError):
    """Transport-level failures talking to Script.it."""

    type = "transport_error"
