"""
Graphify egress safeguard (COO code floor).

Graphify can send code to an external LLM when a backend is configured. Company code must never leave the
machine, so every Graphify command is checked here BEFORE it is executed:

* ``GRAPHIFY_BACKEND`` must be exactly ``none`` wherever it is set, in the process environment or inline in
  the command (``GRAPHIFY_BACKEND=x graphify ...``, ``set GRAPHIFY_BACKEND=x``, ``$env:GRAPHIFY_BACKEND='x'``).
  Anything else, including an empty value or a different capitalisation, blocks the command (fail closed).
* Every Graphify invocation must carry ``--code-only``. It is added automatically when missing.

A command that does not mention Graphify at all is allowed untouched.

The function only reads the environment; it never runs the command.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Mapping, Optional

logger = logging.getLogger(__name__)

BACKEND_ENV_VAR = "GRAPHIFY_BACKEND"
SAFE_BACKEND = "none"
CODE_ONLY_FLAG = "--code-only"

# GRAPHIFY_BACKEND=value, optionally quoted, optionally spaced around '=' (PowerShell: $env:X = 'v').
_INLINE_BACKEND_RE = re.compile(
    BACKEND_ENV_VAR + r"""\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s;&|"']*))""", re.IGNORECASE
)
_CODE_ONLY_RE = re.compile(r"(?<!\S)" + re.escape(CODE_ONLY_FLAG) + r"(?!\S)")
# Words that contain "graphify" without invoking it: GRAPHIFY_* variables and the graphify-out directory.
_NOT_AN_INVOCATION_RE = re.compile(r"graphify_\w*|graphify-out\b[\w./\\-]*", re.IGNORECASE)


def _result(allowed: bool, reason: str, sanitized_command: str) -> dict:
    return {"allowed": allowed, "reason": reason, "sanitized_command": sanitized_command}


def _split_segments(command: str) -> list[tuple[str, str]]:
    """Split a shell line into (segment, separator) pairs on && || ; | & and newlines, outside quotes.

    ``2>&1`` and ``&>`` are redirections, not separators. Joining every segment with its separator gives
    back the original string exactly.
    """
    segments: list[tuple[str, str]] = []
    buf: list[str] = []
    quote: Optional[str] = None
    i = 0
    while i < len(command):
        ch = command[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        two = command[i:i + 2]
        if two in ("&&", "||"):
            sep = two
        elif ch in (";", "|", "\n"):
            sep = ch
        elif ch == "&" and not (i > 0 and command[i - 1] == ">") and command[i + 1:i + 2] != ">":
            sep = ch
        else:
            buf.append(ch)
            i += 1
            continue
        segments.append(("".join(buf), sep))
        buf = []
        i += len(sep)
    segments.append(("".join(buf), ""))
    return segments


def _invokes_graphify(segment: str) -> bool:
    return "graphify" in _NOT_AN_INVOCATION_RE.sub(" ", segment).lower()


def _backend_values(command: str, env: Mapping[str, str]) -> list[tuple[str, str]]:
    """Every (where, value) GRAPHIFY_BACKEND setting that applies: the environment and inline assignments."""
    found: list[tuple[str, str]] = []
    for key, value in env.items():
        if key.upper() == BACKEND_ENV_VAR:
            found.append(("environment", value))
    for match in _INLINE_BACKEND_RE.finditer(command):
        value = next((g for g in match.groups() if g is not None), "")
        found.append(("command", value))
    return found


def validate_graphify_command(command: str, *, env: Optional[Mapping[str, str]] = None) -> dict:
    """Check a command before execution.

    Returns ``{"allowed": bool, "reason": str, "sanitized_command": str}``.

    * Not a Graphify command: allowed, ``sanitized_command`` is the command unchanged.
    * ``GRAPHIFY_BACKEND`` set to anything but ``none``: blocked, ``sanitized_command`` is ``""`` so a
      blocked command can never be run by accident.
    * Otherwise allowed; ``--code-only`` is added to every Graphify invocation that lacks it and the reason
      says so.

    ``env`` defaults to ``os.environ`` and exists so callers and tests can validate against another environment.
    """
    if not isinstance(command, str):
        return _result(False, "Graphify validation needs the command as a string.", "")
    if "graphify" not in command.lower():
        return _result(True, "Not a Graphify command; no validation needed.", command)

    environment = os.environ if env is None else env
    segments = _split_segments(command)
    has_invocation = any(_invokes_graphify(segment) for segment, _ in segments)

    settings = _backend_values(command, environment)
    # An inline assignment is explicit, so it counts even without an invocation in the same line. The
    # environment only matters when Graphify is actually going to run.
    violations = [
        (where, value) for where, value in settings
        if value.strip() != SAFE_BACKEND and (where == "command" or has_invocation)
    ]
    if violations:
        where, value = violations[0]
        reason = (
            f"Blocked: {BACKEND_ENV_VAR}={value!r} (set in the {where}) may send data to an external LLM; "
            f"only {BACKEND_ENV_VAR}={SAFE_BACKEND} is allowed."
        )
        logger.warning("graphify safeguard: %s", reason)  # the command itself is not logged (may hold secrets)
        return _result(False, reason, "")

    if not has_invocation:
        return _result(True, "Mentions graphify but does not run it; no validation needed.", command)

    parts: list[str] = []
    added = False
    for segment, separator in segments:
        if _invokes_graphify(segment) and not _CODE_ONLY_RE.search(segment):
            body = segment.rstrip()
            segment = f"{body} {CODE_ONLY_FLAG}{segment[len(body):]}"
            added = True
        parts.append(segment + separator)
    sanitized = "".join(parts)

    notes = []
    if settings:
        notes.append(f"{BACKEND_ENV_VAR}={SAFE_BACKEND} confirmed")
    if added:
        notes.append(f"{CODE_ONLY_FLAG} was missing and was added automatically")
    else:
        notes.append(f"{CODE_ONLY_FLAG} present")
    return _result(True, "Graphify command allowed: " + "; ".join(notes) + ".", sanitized)
