"""Human vs machine output.

``--json`` makes stdout exactly one JSON document and sends everything else —
progress, warnings, errors — to stderr. That contract is what lets a caller
pipe stdout straight into a parser without stripping chatter first, which
matters here because the usual caller is an agent.

Human mode is unchanged: prose on stdout, errors on stderr.

A failure is the error object the sandbox's own CLI reports,
``{"error": {"type", "message", ...}}``: the one document in JSON mode, and the
last stderr line of a forwarded command or ``exec`` (``report_error``).
"""

from __future__ import annotations

import json
import sys
from typing import Any, Callable, Dict, NoReturn

from scriptit_cli.errors import ScriptItError

_json_mode = False
_emitted = False


def set_json_mode(enabled: bool) -> None:
    global _json_mode
    _json_mode = enabled


def json_mode() -> bool:
    return _json_mode


def emitted() -> bool:
    """Whether the one JSON document has already been written.

    The entry point uses this to answer a failure that never reached this
    module — an argument parser rejecting the command line, say — without
    writing a second document over a real result.
    """
    return _emitted


def emit(payload: Any, human: Callable[[], None]) -> None:
    """The command's result: one JSON document, or whatever ``human`` prints."""
    global _emitted
    if _json_mode:
        json.dump(payload, sys.stdout, indent=2)
        sys.stdout.write("\n")
        _emitted = True
    else:
        human()


def note(message: str) -> None:
    """Progress and advisories — never part of the result.

    Flushed: callers print a URL and then block waiting for the browser, and
    through a pipe an unflushed line would not appear until the wait ended.
    """
    print(message, file=sys.stderr if _json_mode else sys.stdout, flush=True)


def warn(message: str) -> None:
    """Always stderr: a warning is not a result in either mode."""
    print(message, file=sys.stderr, flush=True)


# A failure that asks the caller to do something first exits 2, as the
# sandbox's CLI does for a command called wrong; every other failure exits 1.
_CALLER_TYPES = frozenset({"invalid_argument", "not_connected"})


def exit_code_for(type: str) -> int:
    """The exit code of a failure of ``type``."""
    return 2 if type in _CALLER_TYPES else 1


def error_object(type: str, message: str, **members: Any) -> Dict[str, Any]:
    """A failure as the sandbox's CLI reports one: its ``type``, its
    ``message`` and the values that came with it."""
    return {"error": {"type": type, "message": message, **members}}


def fail(message: str, *, type: str = "failed", **members: Any) -> NoReturn:
    """Report an error and exit with its type's code (``exit_code_for``).

    In JSON mode this is still the one document on stdout — a caller that
    parses stdout gets a structured reason instead of an empty stream plus
    prose it would have to read.
    """
    global _emitted
    if _json_mode:
        json.dump(error_object(type, message, **members), sys.stdout, indent=2)
        sys.stdout.write("\n")
        _emitted = True
    else:
        print(f"Error: {message}", file=sys.stderr)
    sys.exit(exit_code_for(type))


def fail_with(error: ScriptItError) -> NoReturn:
    """Report a ``ScriptItError`` with its own type and values, and exit."""
    fail(str(error), type=error.type, **error.members)


def report_error(type: str, message: str, **members: Any) -> None:
    """A failure of a forwarded command or of ``exec`` that this client
    ends itself: its error object as one stderr line, where the sandbox's
    CLI writes its own."""
    sys.stderr.write(json.dumps(error_object(type, message, **members)) + "\n")
    sys.stderr.flush()
