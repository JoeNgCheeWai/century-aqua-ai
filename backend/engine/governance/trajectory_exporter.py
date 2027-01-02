"""
TRAJECTORY EXPORTER: quietly capture finished, high-quality agent interactions as training data, one JSON object per line, in the chat-messages format that fine-tuning tools read.

    TrajectoryExporter(sink=None, redactors=(), min_quality=None)
        .submit(trajectory) -> "queued" | "disabled" | "invalid" | "queue_full" | "error" | "rejected:<reason>"      NEVER RAISES, NEVER WAITS
        .flush(timeout=5.0) -> bool      wait until the queue is written out (tests, shutdown)
        .close()                         stop the writer thread
        .stats() -> dict                 counts: queued, exported, rejected:<reason>, dropped_queue_full, dropped_sink_full, sink_errors, errors
    Trajectory                   what a host hands over: the three texts, an optional ``reasoning`` text, a ``run_type`` and the facts the quality gate reads
    make_sink(name=None, transaction=None)   the store chosen by TRAJECTORY_SINK: file (default), s3 or postgres (see SINKS)
    compose_assistant(reasoning, answer)     the assistant turn: <thinking>reasoning</thinking>, a blank line, then "Final answer: ..."
    LocalJsonlSink(path=None)    the default store: appends to backend/training_data/trajectories.jsonl ($TRAJECTORY_EXPORT_PATH overrides). Any object with write(line) can replace it (an object store, for example)
    hash_user(user_id)           "usr_" + 12 hex of a KEYED hash; the id itself is never stored
    redact_text(text)            the built-in redactor: keys and tokens, payment tokens, card numbers, IBANs, emails, phone numbers

SWITCHES, read on every call. ENABLE_TRAJECTORY_EXPORT (default OFF: on/true/1/yes), TRAJECTORY_MIN_CONFIDENCE (0 to 1, default 0.8; anything else is the default, with a warning),
TRAJECTORY_EXPORT_PATH, TRAJECTORY_HASH_SALT (set it to keep one user's hash the same across restarts; without it the salt is random per process, so hashes cannot be linked across restarts or guessed).

SINKS. TRAJECTORY_SINK is read when the exporter is built, so a change needs a restart; anything but file, s3 or postgres falls back to file with a warning.
    file      LocalJsonlSink: one append-only JSONL file (TRAJECTORY_EXPORT_PATH). The disk is ephemeral on Render's free plan: a restart or deploy loses it.
    s3        S3Sink: S3 cannot append, so EACH record is its own one-line object under S3_TRAJECTORY_PREFIX/yyyy/mm/dd/ in S3_TRAJECTORY_BUCKET. Credentials are the standard AWS_* variables
              (read by boto3, never by this module). S3_TRAJECTORY_SSE=off leaves out the server-side-encryption header for a store that refuses it. boto3 is imported only when this sink writes.
    postgres  PostgresSink: one row of the ``trajectories`` table per record (frontend/prisma/migrations/20270102120000_add_trajectories). The HOST hands over its transaction function:
              this module imports no database driver.
    A sink that is misconfigured or fails is counted (``sink_errors``) and logged by exception TYPE only. It never reaches the caller, and nothing is retried (the record is lost).

REASONING. ``Trajectory.reasoning`` is the model's own thinking text when the host has any, else the reasoning steps its answer stated, else empty. With reasoning the assistant turn is
``<thinking>...</thinking>`` + a blank line + ``Final answer: ...``; without it, the answer alone (no empty tag is ever written, so a student model does not learn to emit one). The reasoning is
redacted, size-checked and payment-checked exactly like the other texts, and a literal thinking tag inside it is defused so it cannot close the block early.

ONE LINE:
    {"messages": [{"role": "system", ...}, {"role": "user", ...}, {"role": "assistant", ...}],
     "metadata": {"domain", "agent_id", "user_id" (hashed), "user_tier", "quality_score", "epistemic_confidence", "approved_by_coo", "immune_checked", "run_type", "token_count", "cost_usd", "timestamp", ...}}
The file is UTF-8 with LF line endings whatever the platform. The characters U+0085, U+2028 and U+2029 (which some readers treat as line breaks) are written as escapes, so one record is always one line.

NON-BLOCKING. submit() does only cheap checks and a put_nowait on a bounded queue. A daemon thread does the redaction and the write. A full queue DROPS the item (counted) and never waits. It is a thread and a
queue and not asyncio.create_task because the callers are synchronous code running in worker threads with no event loop, where create_task would raise. An item still queued when the process is killed is lost.

THE GATE (code only, never a model, fails closed). An item is exported only when ALL hold: a stated confidence that is a number from 0 to 1 and at least the threshold; no immune flags AND the immune screen actually ran; not marked rejected by the approver; when it is
high-risk, explicitly approved; a quality score at least min_quality when the exporter has one; all three texts non-empty and under MAX_MESSAGE_CHARS. Anything else is counted and silently dropped.

PRIVACY. The user id is hashed. Every text goes through the built-in redactor and then through the host's redactors; it is then redacted AGAIN and the record is dropped if the second pass changes anything (something was
missed or the redactors disagree). A text that talks about payment details (a billing address, a card number, a CVV, an IBAN, an account number) is dropped whole, because an address or a name cannot be found by pattern.
LIMITS, plainly: redaction is pattern based. It does not find a person's name, a street address, or a secret in an unusual format. The output is data about real conversations: review it, and keep it out of version
control, before anyone trains on it.
DEPENDENCIES: the standard library. Nothing from the host application.
"""

from __future__ import annotations

import atexit
import hashlib
import hmac
import json
import logging
import math
import os
import queue
import re
import secrets
import threading
import time
import uuid
import weakref
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence

logger = logging.getLogger(__name__)

ENABLE_ENV, MIN_CONFIDENCE_ENV, PATH_ENV, SALT_ENV = "ENABLE_TRAJECTORY_EXPORT", "TRAJECTORY_MIN_CONFIDENCE", "TRAJECTORY_EXPORT_PATH", "TRAJECTORY_HASH_SALT"
_ON = ("on", "true", "1", "yes")
DEFAULT_MIN_CONFIDENCE = 0.8
DEFAULT_PATH = Path(__file__).resolve().parents[2] / "training_data" / "trajectories.jsonl"  # backend/training_data/trajectories.jsonl
QUEUE_SIZE = 256
MAX_MESSAGE_CHARS = 60_000
MAX_FILE_BYTES = 200 * 1024 * 1024  # the local file stops growing here, so a runaway cannot fill a disk
MAX_LABEL_CHARS = 80
MAX_REASONING_CHARS = 60_000
SINK_ENV, S3_BUCKET_ENV, S3_PREFIX_ENV, S3_SSE_ENV = "TRAJECTORY_SINK", "S3_TRAJECTORY_BUCKET", "S3_TRAJECTORY_PREFIX", "S3_TRAJECTORY_SSE"
SINKS = ("file", "s3", "postgres")
RUN_TYPES = ("multi-agent", "single-agent")
THINKING_OPEN, THINKING_CLOSE, ANSWER_LABEL = "<thinking>", "</thinking>", "Final answer:"
_THINK_TAG = re.compile(r"(?i)<(/?)thinking\s*>")
_PROCESS_SALT = secrets.token_bytes(16)


def enabled() -> bool:
    """True only when ENABLE_TRAJECTORY_EXPORT is on/true/1/yes. Read on every call, so a dashboard change takes effect at once."""
    return os.getenv(ENABLE_ENV, "").strip().lower() in _ON


def min_confidence() -> float:
    """The confidence threshold: TRAJECTORY_MIN_CONFIDENCE when it is a number from 0 to 1, else 0.8 (with a warning for a value that is set but unusable)."""
    raw = os.getenv(MIN_CONFIDENCE_ENV, "").strip()
    if not raw:
        return DEFAULT_MIN_CONFIDENCE
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not 0.0 <= value <= 1.0:  # False for nan as well
        logger.warning("trajectory_exporter: %s is not a number from 0 to 1; the default %s stands", MIN_CONFIDENCE_ENV, DEFAULT_MIN_CONFIDENCE)
        return DEFAULT_MIN_CONFIDENCE
    return value


def hash_user(user_id: Any) -> str:
    """``usr_`` and 12 hex characters of HMAC-SHA256(salt, id). A plain hash of a guessable id (an email address, a counter) can be reversed by trying them, so the hash is keyed."""
    text = user_id.strip() if isinstance(user_id, str) else ""
    if not text:
        return "usr_anon"
    salt = os.getenv(SALT_ENV, "").encode("utf-8") or _PROCESS_SALT
    return "usr_" + hmac.new(salt, text.encode("utf-8"), hashlib.sha256).hexdigest()[:12]


# ------------------------------------------------------------------------------------------------------------------------------ redaction
_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)")
_URL_CREDENTIALS = re.compile(r"(\b[a-z][a-z0-9+.-]{0,30}://)[^\s:@/\"'`]{1,256}:[^\s@/\"'`]{1,256}@", re.I)  # every part BOUNDED: open-ended ones are quadratic on a long unbroken run of text
_BEARER = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}")
_KEYS = re.compile(r"\b(?:sk-ant-[A-Za-z0-9_-]{10,}|sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}"
                   r"|pcsk_[A-Za-z0-9_]{20,}|npg_[A-Za-z0-9]{8,}|xox[baprs]-[A-Za-z0-9-]{10,})")
_PAYMENT_TOKEN = re.compile(r"\b(?:(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{8,}|whsec_[A-Za-z0-9]{16,}|(?:cus|pi|pm|ch|tok|card|src|sub|py|seti|cs)_[A-Za-z0-9]{14,})\b")
_ASSIGNED = re.compile(r"(?i)(?<![\w.-])([\w.-]{0,40}(?:api[_-]?key|secret|token|passw(?:or)?d|pwd)[\w.-]{0,40})(\s*[:=]\s*)([\"']?)([^\s\"']{8,})(\3)")  # the name part is BOUNDED and starts at a word edge: an open-ended one made a long run of "4-4-4-" take O(n squared) (30 s for 40k characters)
_EMAIL = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){0,8}\.[A-Za-z]{2,24}\b")  # lengths are the RFC limits: a local part of 64, labels of 63; bounded so a long run of "a.a.a." cannot go quadratic
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){3,7}(?: ?[A-Z0-9]{1,3})?\b")
_CARD = re.compile(r"(?<![\w-])(?:\d[ -]?){12,39}\d(?![\w-])")  # a LONG run on purpose: a card can sit next to a phone number or a reference, and _mask_card finds the card inside the run
_PHONE = re.compile(r"(?<![\w.-])(?:\+\d{1,3}[\s.-]?\(?\d{1,4}\)?(?:[\s.-]?\d{2,4}){2,4}|\(\d{3}\)\s?\d{3}[\s.-]\d{4}|\d{3}[\s.-]\d{3}[\s.-]\d{4})(?![\w-])")
_PAYMENT_CONTEXT = re.compile(r"(?i)\b(?:billing address|card number|credit card|debit card|cvv|cvc|security code|iban|routing number|account number|bank account|swift code|sort code|social security number|tax id|payment method)\b")
_LINE_BREAKS = {"\x85": "\\u0085", "\u2028": "\\u2028", "\u2029": "\\u2029"}


def _luhn(digits: str) -> bool:
    total, flip = 0, False
    for ch in reversed(digits):
        n = int(ch)
        if flip:
            n = n * 2 - 9 if n * 2 > 9 else n * 2
        total += n
        flip = not flip
    return total % 10 == 0


_DIGIT_RUN = re.compile(r"\d+|[^\d]+")


def _mask_card(match: re.Match[str]) -> str:
    """Mask the card number inside a run of digit groups. The run can hold MORE than a card (a phone number or a reference right beside it), so every stretch of whole groups is tried, longest first, and the first that is 13 to 19 digits and passes the Luhn check becomes [CARD]."""
    parts = _DIGIT_RUN.findall(match.group(0))
    groups = [i for i, p in enumerate(parts) if p[0].isdigit()]
    for size in range(len(groups), 0, -1):
        for first in range(len(groups) - size + 1):
            lo, hi = groups[first], groups[first + size - 1]
            digits = "".join(parts[i] for i in range(lo, hi + 1) if parts[i][0].isdigit())
            if 13 <= len(digits) <= 19 and _luhn(digits):
                return "".join(parts[:lo]) + "[CARD]" + "".join(parts[hi + 1:])
    return match.group(0)


def _mask_iban(match: re.Match[str]) -> str:
    compact = match.group(0).replace(" ", "")
    if not 15 <= len(compact) <= 34:
        return match.group(0)
    moved = compact[4:] + compact[:4]
    return "[IBAN]" if int("".join(str(int(c, 36)) for c in moved)) % 97 == 1 else match.group(0)


def _mask_assigned(match: re.Match[str]) -> str:
    name, sep, quote, value = match.group(1), match.group(2), match.group(3), match.group(4)
    if value.isdigit():  # a count such as total_tokens: 12345678 is a measurement, not a secret
        return match.group(0)
    return f"{name}{sep}{quote}[REDACTED:secret]{quote}"


def redact_text(text: Any) -> str:
    """``text`` with keys, tokens, payment tokens, card numbers, IBANs, emails and phone numbers replaced by labelled markers. Idempotent: a second pass changes nothing. Pattern based: see the module note for what it cannot find."""
    if not isinstance(text, str):
        return ""
    text = _PRIVATE_KEY.sub("[REDACTED:private_key]", text)
    text = _URL_CREDENTIALS.sub(lambda m: m.group(1) + "[REDACTED:credentials]@", text)
    text = _BEARER.sub("Bearer [REDACTED:token]", text)
    text = _KEYS.sub("[REDACTED:key]", text)
    text = _PAYMENT_TOKEN.sub("[REDACTED:payment]", text)
    text = _ASSIGNED.sub(_mask_assigned, text)
    text = _EMAIL.sub("[EMAIL]", text)
    text = _IBAN.sub(_mask_iban, text)
    text = _CARD.sub(_mask_card, text)
    return _PHONE.sub("[PHONE]", text)


# ------------------------------------------------------------------------------------------------------------------------------ the record and the gate
@dataclass(frozen=True)
class Trajectory:
    """One finished interaction. ``epistemic_confidence`` and ``quality_score`` are FRACTIONS (0 to 1). ``approved_by_coo`` is None when no approver has judged it (unknown is not approval)."""

    system: str
    user: str
    assistant: str
    domain: str
    agent_id: str
    user_tier: str
    epistemic_confidence: float | None
    quality_score: float | None = None
    approved_by_coo: bool | None = None
    immune_checked: bool = False
    immune_flags: int = 0
    high_risk: bool = False
    token_count: int | None = None
    cost_usd: float | None = None
    user_id: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    reasoning: str = ""  # the model's thinking, or the reasoning steps its answer stated; empty when there is none
    run_type: str = "multi-agent"  # one of RUN_TYPES


def _fraction(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0.0 <= value <= 1.0:
        return None
    return float(value)


def gate(t: Trajectory, threshold: float | None = None, min_quality: float | None = None, require_immune_check: bool = True) -> str | None:
    """None when ``t`` may be exported, else the reason as a short code. Fails closed: a missing or malformed fact is a reason, and so is an immune screen that did not run (no flags is not the same as not checked)."""
    confidence = _fraction(t.epistemic_confidence)
    if confidence is None:
        return "no_confidence"
    if confidence < (min_confidence() if threshold is None else threshold):
        return "low_confidence"
    if isinstance(t.immune_flags, bool) or not isinstance(t.immune_flags, int) or t.immune_flags > 0:
        return "immune_flagged"
    if require_immune_check and t.immune_checked is not True:
        return "immune_not_checked"
    if t.approved_by_coo is False:
        return "coo_rejected"
    if t.high_risk and t.approved_by_coo is not True:
        return "high_risk_unapproved"
    if min_quality is not None:
        quality = _fraction(t.quality_score)
        if quality is None or quality < min_quality:
            return "low_quality"
    if t.run_type not in RUN_TYPES:
        return "invalid_run_type"
    if not isinstance(t.reasoning, str):
        return "invalid_reasoning"
    if len(t.reasoning) > MAX_REASONING_CHARS:
        return "too_large"
    for text in (t.system, t.user, t.assistant):
        if not isinstance(text, str) or not text.strip():
            return "empty"
        if len(text) > MAX_MESSAGE_CHARS:
            return "too_large"
    return None


def _label(value: Any, redactors: Sequence[Callable[[str], str]]) -> str:
    return _apply(str(value or "")[:MAX_LABEL_CHARS], redactors)


def _apply(text: str, redactors: Sequence[Callable[[str], str]]) -> str:
    for redactor in redactors:
        text = redactor(text)
    return text


def _safe_extra(extra: Any, redactors: Sequence[Callable[[str], str]]) -> dict[str, Any]:
    """Small JSON-safe extra metadata: strings (redacted), numbers, booleans and short lists of them. Anything else is dropped, and a key may not shadow a fixed field."""
    out: dict[str, Any] = {}
    for key, value in (extra.items() if isinstance(extra, dict) else ()):
        if not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,40}", key) or key in _FIXED_KEYS:
            continue
        if isinstance(value, str):
            out[key] = _apply(value[:MAX_LABEL_CHARS * 4], redactors)
        elif isinstance(value, (bool, int)) or (isinstance(value, float) and math.isfinite(value)) or value is None:
            out[key] = value
        elif isinstance(value, (list, tuple)) and len(value) <= 16 and all(isinstance(v, (str, int, float, bool)) for v in value):
            out[key] = [_apply(v[:MAX_LABEL_CHARS], redactors) if isinstance(v, str) else v for v in value]
    return out


_FIXED_KEYS = frozenset({"domain", "agent_id", "user_id", "user_tier", "quality_score", "epistemic_confidence", "approved_by_coo", "immune_checked", "run_type", "token_count", "cost_usd", "timestamp"})


def compose_assistant(reasoning: Any, answer: str) -> str:
    """``<thinking>reasoning</thinking>``, a blank line and ``Final answer: <answer>``; just the answer when there is no reasoning. A thinking tag INSIDE the reasoning is defused."""
    thought = reasoning.strip() if isinstance(reasoning, str) else ""
    if not thought:
        return answer
    thought = _THINK_TAG.sub(lambda m: f"[{m.group(1)}thinking]", thought)
    return f"{THINKING_OPEN}\n{thought}\n{THINKING_CLOSE}\n\n{ANSWER_LABEL} {answer}"


def build_record(t: Trajectory, redactors: Sequence[Callable[[str], str]], now: datetime | None = None) -> tuple[dict[str, Any] | None, str]:
    """(the record, "") or (None, the reason it was dropped). Drops a text about payment details, and a text whose redaction is not stable (a second pass would change it)."""
    if any(_PAYMENT_CONTEXT.search(text) for text in (t.user, t.assistant, t.reasoning)):
        return None, "payment_context"
    cleaned: list[str] = []
    for text in (t.system, t.user, compose_assistant(t.reasoning, t.assistant)):
        once = _apply(text.replace("\x00", ""), redactors)  # a NUL is junk in training text and a hard error in a Postgres jsonb column
        if _apply(once, redactors) != once:
            return None, "unstable_redaction"
        cleaned.append(once)
    quality, confidence = _fraction(t.quality_score), _fraction(t.epistemic_confidence)
    tokens = t.token_count if isinstance(t.token_count, int) and not isinstance(t.token_count, bool) and t.token_count >= 0 else None
    cost = round(float(t.cost_usd), 6) if isinstance(t.cost_usd, (int, float)) and not isinstance(t.cost_usd, bool) and math.isfinite(t.cost_usd) and t.cost_usd >= 0 else None
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    metadata = {
        "domain": _label(t.domain, redactors), "agent_id": _label(t.agent_id, redactors), "user_id": hash_user(t.user_id), "user_tier": _label(t.user_tier, redactors),
        "run_type": t.run_type, "quality_score": None if quality is None else round(quality, 3), "epistemic_confidence": None if confidence is None else round(confidence, 3),
        "approved_by_coo": t.approved_by_coo if isinstance(t.approved_by_coo, bool) else None, "immune_checked": bool(t.immune_checked),
        "token_count": tokens, "cost_usd": cost, "timestamp": stamp, **_safe_extra(t.extra, redactors),
    }
    messages = [{"role": role, "content": text} for role, text in zip(("system", "user", "assistant"), cleaned)]
    return {"messages": messages, "metadata": metadata}, ""


def to_line(record: dict[str, Any]) -> str:
    """The record as ONE line of JSON: no raw newline, and the three rarer line-break characters escaped."""
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    for raw, escaped in _LINE_BREAKS.items():
        line = line.replace(raw, escaped)
    return line


# ------------------------------------------------------------------------------------------------------------------------------ the store
class SinkFull(Exception):
    """The store refuses more data (the local file reached MAX_FILE_BYTES)."""


class TrajectorySink(Protocol):
    """Where lines go. ``write`` gets one JSON line WITHOUT its newline and must store it as one record. A different store (an object-storage bucket) is a class with this one method."""

    def write(self, line: str) -> None: ...


class LocalJsonlSink:
    """Appends each line plus ``\\n`` to one local file, creating the folder. Bytes, not text mode, so Windows never writes CRLF into the data. One os.write per record with O_APPEND."""

    def __init__(self, path: str | Path | None = None, max_bytes: int = MAX_FILE_BYTES) -> None:
        self.path = Path(path or os.getenv(PATH_ENV, "").strip() or DEFAULT_PATH)
        self.max_bytes = max_bytes
        self._lock = threading.Lock()

    def write(self, line: str) -> None:
        data = (line + "\n").encode("utf-8", "replace")
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            size = self.path.stat().st_size if self.path.exists() else 0  # a new file counts as empty, and the cap still applies to its first record
            if size + len(data) > self.max_bytes:
                raise SinkFull(str(self.path.name))
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o644)
            try:
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view):]
            finally:
                os.close(fd)



class SinkConfigError(Exception):
    """A sink that cannot work as configured (no bucket named, no database function given). Raised at write time, so building an exporter never fails."""


class S3Sink:
    """One object per record: ``<prefix>/yyyy/mm/dd/HHMMSS-<random>.jsonl`` holding the one line. S3 has no append, and one object per record cannot lose or interleave records when two workers write.
    Compact the small objects into larger files before training. ``client`` (tests, or a caller with its own boto3 client) replaces the lazily built one."""

    def __init__(self, bucket: str | None = None, prefix: str | None = None, client: Any = None) -> None:
        self.bucket = (os.getenv(S3_BUCKET_ENV, "") if bucket is None else bucket).strip()
        self.prefix = (os.getenv(S3_PREFIX_ENV, "trajectories") if prefix is None else prefix).strip().strip("/")
        self._client = client
        self._lock = threading.Lock()

    def _get_client(self) -> Any:
        with self._lock:
            if self._client is None:
                import boto3  # only when this sink writes: the default file sink never needs it
                from botocore.config import Config

                region = os.getenv("AWS_REGION", "").strip() or os.getenv("AWS_DEFAULT_REGION", "").strip() or None
                self._client = boto3.client("s3", region_name=region, config=Config(connect_timeout=5, read_timeout=10, retries={"max_attempts": 2, "mode": "standard"}))
            return self._client

    def key(self, now: datetime | None = None) -> str:
        moment = now or datetime.now(timezone.utc)
        name = f"{moment:%Y/%m/%d}/{moment:%H%M%S}-{uuid.uuid4().hex}.jsonl"
        return f"{self.prefix}/{name}" if self.prefix else name

    def write(self, line: str) -> None:
        if not self.bucket:
            raise SinkConfigError(f"{S3_BUCKET_ENV} is not set")
        params: dict[str, Any] = {"Bucket": self.bucket, "Key": self.key(), "Body": (line + "\n").encode("utf-8", "replace"), "ContentType": "application/x-ndjson"}
        if os.getenv(S3_SSE_ENV, "").strip().lower() not in ("off", "false", "0", "none"):
            params["ServerSideEncryption"] = "AES256"  # the data is real conversations: encrypted at rest unless the store cannot take the header
        self._get_client().put_object(**params)


class PostgresSink:
    """One row per record in the ``trajectories`` table (the Prisma model ``Trajectory``). ``transaction`` is the HOST's function returning a context manager that yields a DB-API connection and
    commits on success (the backend passes app.governance.db.transaction). This module imports no driver. The full line is kept in ``record`` (jsonb); the queryable facts are also columns."""

    INSERT = ('INSERT INTO "trajectories" ("id","domain","agentId","runType","userTier","userHash","qualityScore","epistemicConfidence","approvedByCoo","tokenCount","costUsd","record") '
              "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,CAST(%s AS jsonb))")

    def __init__(self, transaction: Callable[[], Any] | None = None) -> None:
        self.transaction = transaction

    def write(self, line: str) -> None:
        if self.transaction is None:
            raise SinkConfigError("the postgres sink was given no database connection")
        meta = json.loads(line)["metadata"]
        params = (str(uuid.uuid4()), meta.get("domain"), meta.get("agent_id"), meta.get("run_type"), meta.get("user_tier"), meta.get("user_id"), meta.get("quality_score"),
                  meta.get("epistemic_confidence"), meta.get("approved_by_coo"), meta.get("token_count"), meta.get("cost_usd"), line)
        with self.transaction() as connection:
            connection.cursor().execute(self.INSERT, params)


def make_sink(name: str | None = None, *, transaction: Callable[[], Any] | None = None) -> TrajectorySink:
    """The store TRAJECTORY_SINK names (``name`` overrides it): file (the default), s3 or postgres. Unknown is file, with a warning. Never connects and never raises: a sink that cannot work fails at write time."""
    choice = (os.getenv(SINK_ENV, "") if name is None else name).strip().lower() or "file"
    if choice not in SINKS:
        logger.warning("trajectory_exporter: %s is not one of file, s3 or postgres; the file sink is used", SINK_ENV)
        choice = "file"
    if choice == "s3":
        return S3Sink()
    if choice == "postgres":
        return PostgresSink(transaction)
    return LocalJsonlSink()


# ------------------------------------------------------------------------------------------------------------------------------ the exporter
_STOP = object()
_LIVE: "weakref.WeakSet[TrajectoryExporter]" = weakref.WeakSet()


def _drain_all() -> None:
    for exporter in list(_LIVE):
        exporter.flush(2.0)


atexit.register(_drain_all)  # one hook for every exporter: give the queue two seconds to reach the store when the process ends normally


class TrajectoryExporter:
    def __init__(self, sink: TrajectorySink | None = None, redactors: Sequence[Callable[[str], str]] = (), min_quality: float | None = None, queue_size: int = QUEUE_SIZE,
                 require_immune_check: bool = True) -> None:
        self.sink: TrajectorySink = sink if sink is not None else make_sink()
        self.redactors: tuple[Callable[[str], str], ...] = (redact_text, *redactors)  # the built-in one first, the host's after it
        self.min_quality, self.require_immune_check = min_quality, require_immune_check
        self._queue: queue.Queue[Any] = queue.Queue(maxsize=queue_size)
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._stats: dict[str, int] = {}
        _LIVE.add(self)

    def _count(self, key: str) -> None:
        with self._lock:
            self._stats[key] = self._stats.get(key, 0) + 1

    def stats(self) -> dict[str, int]:
        with self._lock:
            return dict(self._stats)

    def _ensure_thread(self) -> None:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="trajectory-exporter", daemon=True)
                self._thread.start()

    def submit(self, trajectory: Any) -> str:
        """Gate it, queue it, return at once. The redaction and the write happen on the writer thread. Never raises, never waits."""
        try:
            if not enabled():
                return "disabled"
            if not isinstance(trajectory, Trajectory):
                self._count("invalid")
                return "invalid"
            reason = gate(trajectory, min_quality=self.min_quality, require_immune_check=self.require_immune_check)
            if reason is not None:
                self._count("rejected:" + reason)
                return "rejected:" + reason
            self._ensure_thread()
            self._queue.put_nowait(trajectory)
            self._count("queued")
            return "queued"
        except queue.Full:
            self._count("dropped_queue_full")
            return "queue_full"
        except Exception as exc:  # only the TYPE: the message could carry request text
            self._count("errors")
            logger.warning("trajectory_exporter: submit failed (%s)", type(exc).__name__)
            return "error"

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is _STOP:
                    return
                self._process(item)
            except Exception as exc:
                self._count("errors")
                logger.warning("trajectory_exporter: an export failed (%s)", type(exc).__name__)
            finally:
                self._queue.task_done()

    def _process(self, trajectory: Trajectory) -> None:
        record, reason = build_record(trajectory, self.redactors)
        if record is None:
            self._count("rejected:" + reason)
            return
        try:
            self.sink.write(to_line(record))
        except SinkFull:
            self._count("dropped_sink_full")
            return
        except Exception as exc:  # a sink that is misconfigured or down: counted, logged by TYPE only (the text could carry a key or a host name), never seen by the caller
            self._count("sink_errors")
            logger.warning("trajectory_exporter: the %s sink failed (%s)", type(self.sink).__name__, type(exc).__name__)
            return
        self._count("exported")

    def flush(self, timeout: float = 5.0) -> bool:
        """True when everything queued so far has been written (or refused), False when ``timeout`` seconds were not enough."""
        deadline = time.monotonic() + timeout
        while self._queue.unfinished_tasks:
            if time.monotonic() > deadline:
                return False
            time.sleep(0.005)
        return True

    def close(self, timeout: float = 2.0) -> None:
        thread = self._thread
        if thread is not None and thread.is_alive():
            try:
                self._queue.put(_STOP, timeout=timeout)
            except queue.Full:
                return
            thread.join(timeout)
