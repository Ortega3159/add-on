"""Shared failure classification, diagnostics and bounded retry for HTTP.

Used by the GitHub release transport and the GHCR manifest transport.

Retry contract (one ``RetryPolicy`` instance per updater run):

* At most ``max_attempts`` (3) attempts per operation.
* A waiting budget of ``budget_seconds`` (60) that is shared by EVERY
  operation of the run, so the cumulative sleeping time of a whole run,
  including a 100-page release listing, can never exceed the budget. The
  time spent inside requests is bounded separately by the per-request
  timeouts.
* Only transient failures and rate limits that announce a wait are retried.
  If the announced wait does not fit in what is left of the budget, or if no
  wait is announced, the operation is DEFERRED: it fails immediately and the
  next scheduled run is the retry. Nothing is persisted between runs.
* Permanent and semantic failures (missing, auth, ambiguous 403, invalid
  content, redirects) are never retried.

A failure never authorizes an update: it is always raised as an exception.
"""

from __future__ import annotations

import enum
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError
from urllib.parse import urlsplit


class FailureKind(enum.Enum):
    """Reliability classes; ``exit_code`` is what the CLIs return."""

    TRANSIENT = ("transient", 30)
    MISSING = ("missing", 31)
    AUTH = ("auth", 32)
    RATE_LIMITED = ("rate_limited", 33)
    INVALID_RESPONSE = ("invalid_response", 34)
    FORBIDDEN = ("forbidden_ambiguous", 35)

    def __init__(self, label: str, exit_code: int) -> None:
        self.label = label
        self.exit_code = exit_code


_TRANSIENT_STATUSES = frozenset({408, 500, 502, 503, 504})
_DIAGNOSTIC_VALUE_MAX = 64
_BODY_PROBE_BYTES = 2048
_UNSAFE_RE = re.compile(r"[^\x21-\x7e]")
_UNSAFE_WITH_SPACE_RE = re.compile(r"[^\x20-\x7e]")
_DIGITS_RE = re.compile(r"[0-9]{1,12}")


def _clean(
    value: object,
    limit: int = _DIAGNOSTIC_VALUE_MAX,
    *,
    allow_space: bool = False,
) -> str | None:
    if value is None:
        return None
    pattern = _UNSAFE_WITH_SPACE_RE if allow_space else _UNSAFE_RE
    text = pattern.sub("?", str(value))[:limit].strip()
    return text or None


def describe_destination(url: str) -> str:
    """host + path only: no scheme, credentials, query or fragment."""
    parts = urlsplit(url)
    return _clean((parts.hostname or "?") + parts.path, 160) or "?"


@dataclass(frozen=True)
class RequestDiagnostics:
    destination: str
    status: int | None = None
    retry_after: str | None = None
    rate_limit_limit: str | None = None
    rate_limit_remaining: str | None = None
    rate_limit_reset: str | None = None
    rate_limit_resource: str | None = None
    request_id: str | None = None

    def fields(self) -> list[str]:
        names = (
            ("dest", self.destination),
            ("status", self.status),
            ("retry_after", self.retry_after),
            ("ratelimit_limit", self.rate_limit_limit),
            ("ratelimit_remaining", self.rate_limit_remaining),
            ("ratelimit_reset", self.rate_limit_reset),
            ("ratelimit_resource", self.rate_limit_resource),
            ("request_id", self.request_id),
        )
        return [f"{k}={v}" for k, v in names if v is not None]


class TransportError(RuntimeError):
    """Base for classified transport failures.

    ``kind`` is None for an unclassified error (exit code stays 1).
    """

    def __init__(
        self,
        message: str,
        *,
        kind: FailureKind | None = None,
        diagnostics: RequestDiagnostics | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.diagnostics = diagnostics
        self.attempts: int | None = None
        self.max_attempts: int | None = None
        self.deferred = False
        self.note: str | None = None

    def __str__(self) -> str:
        parts: list[str] = []
        if self.kind is not None:
            parts.append(f"kind={self.kind.label}")
        if self.attempts is not None:
            parts.append(f"attempts={self.attempts}/{self.max_attempts}")
        if self.deferred:
            parts.append("deferred=next-scheduled-run")
        if self.note:
            parts.append(self.note)
        if self.diagnostics is not None:
            parts.extend(self.diagnostics.fields())
        if not parts:
            return self.message
        return f"{self.message} [{'; '.join(parts)}]"


def _lower_headers(headers: object) -> dict[str, str]:
    if headers is None:
        return {}
    try:
        return {
            str(k).lower(): str(v) for k, v in headers.items()  # type: ignore[attr-defined]
        }
    except AttributeError:
        return {}


def diagnostics_from(
    url: str,
    status: int | None,
    headers: object,
) -> RequestDiagnostics:
    h = _lower_headers(headers)
    return RequestDiagnostics(
        destination=describe_destination(url),
        status=status,
        retry_after=_clean(h.get("retry-after"), allow_space=True),
        rate_limit_limit=_clean(h.get("x-ratelimit-limit")),
        rate_limit_remaining=_clean(h.get("x-ratelimit-remaining")),
        rate_limit_reset=_clean(h.get("x-ratelimit-reset")),
        rate_limit_resource=_clean(h.get("x-ratelimit-resource")),
        request_id=_clean(h.get("x-github-request-id")),
    )


def _body_mentions_rate_limit(exc: HTTPError) -> bool:
    # Bounded probe used ONLY as a yes/no signal; the text is never logged.
    try:
        raw = exc.read(_BODY_PROBE_BYTES)
    except (OSError, ValueError, AttributeError):
        return False
    if not isinstance(raw, bytes):
        return False
    return b"rate limit" in raw.lower()


def classify_http_error(
    exc: HTTPError,
    *,
    url: str,
) -> tuple[FailureKind, RequestDiagnostics]:
    """Map an HTTP error response to a failure kind.

    A 403 is rate limiting only with observed evidence (Retry-After,
    X-RateLimit-Remaining: 0, or a rate-limit message); otherwise it is the
    ambiguous FORBIDDEN class and is never retried.
    """
    status = exc.code
    diag = diagnostics_from(url, status, exc.headers)

    if status == 429:
        return FailureKind.RATE_LIMITED, diag
    if status in _TRANSIENT_STATUSES:
        return FailureKind.TRANSIENT, diag
    if status == 401:
        return FailureKind.AUTH, diag
    if status in (404, 410):
        return FailureKind.MISSING, diag
    if status == 403:
        evidence = (
            diag.retry_after is not None
            or diag.rate_limit_remaining == "0"
            or _body_mentions_rate_limit(exc)
        )
        return (
            FailureKind.RATE_LIMITED if evidence else FailureKind.FORBIDDEN,
            diag,
        )
    return FailureKind.INVALID_RESPONSE, diag


def http_failure(
    cls: type[TransportError],
    message: str,
    exc: HTTPError,
    *,
    url: str,
) -> TransportError:
    kind, diag = classify_http_error(exc, url=url)
    error = cls(message, kind=kind, diagnostics=diag)
    if kind is FailureKind.FORBIDDEN:
        error.note = "403 without rate-limit evidence; not treated as rate limiting"
    elif kind is FailureKind.AUTH:
        error.note = "credentials rejected or missing; no unauthenticated fallback"
    return error


def network_failure(
    cls: type[TransportError],
    message: str,
    *,
    url: str,
) -> TransportError:
    return cls(
        message,
        kind=FailureKind.TRANSIENT,
        diagnostics=RequestDiagnostics(destination=describe_destination(url)),
    )


def rate_limit_wait(
    diag: RequestDiagnostics | None,
    now: float,
) -> float | None:
    """Seconds the server asked us to wait, or None if it did not say.

    Retry-After wins over the rate-limit reset time (GitHub's contract).
    """
    if diag is None:
        return None
    value = diag.retry_after
    if value is not None:
        if _DIGITS_RE.fullmatch(value):
            return float(value)
        try:
            return max(0.0, parsedate_to_datetime(value).timestamp() - now)
        except (TypeError, ValueError, IndexError):
            return None
    if diag.rate_limit_remaining == "0" and diag.rate_limit_reset is not None:
        if _DIGITS_RE.fullmatch(diag.rate_limit_reset):
            return max(0.0, float(diag.rate_limit_reset) - now) + 1.0
    return None


def _stderr_log(line: str) -> None:
    sys.stderr.write(line + "\n")


@dataclass
class RetryPolicy:
    max_attempts: int = 3
    transient_backoff: tuple[float, ...] = (2.0, 5.0)
    budget_seconds: float = 60.0
    sleep: Callable[[float], None] = time.sleep
    now: Callable[[], float] = time.time
    log: Callable[[str], None] = _stderr_log
    spent: float = 0.0  # shared across the whole run

    def remaining(self) -> float:
        return max(0.0, self.budget_seconds - self.spent)

    def plan(self, exc: TransportError, attempt: int) -> tuple[str, float, str]:
        """Return (action, wait, reason); action is retry|fail|defer."""
        kind = exc.kind
        if kind not in (FailureKind.TRANSIENT, FailureKind.RATE_LIMITED):
            return "fail", 0.0, "not retryable"
        if attempt >= self.max_attempts:
            return "fail", 0.0, "attempts exhausted"

        announced = rate_limit_wait(exc.diagnostics, self.now())
        if announced is None and kind is FailureKind.RATE_LIMITED:
            return "defer", 0.0, "rate limited without a usable wait time"
        if announced is not None:
            wait = announced
        else:
            index = min(attempt - 1, len(self.transient_backoff) - 1)
            wait = self.transient_backoff[index]

        if wait > self.remaining():
            return (
                "defer",
                wait,
                f"wait {wait:.0f}s exceeds remaining budget {self.remaining():.0f}s",
            )
        return "retry", wait, f"waiting {wait:.0f}s"


def call_with_retry(
    operation: Callable[[], object],
    *,
    policy: RetryPolicy | None,
    label: str,
):
    """Run ``operation``; retry per ``policy`` (None = single attempt)."""
    attempt = 1
    while True:
        try:
            result = operation()
        except TransportError as exc:
            if policy is None:
                raise
            exc.attempts = attempt
            exc.max_attempts = policy.max_attempts
            action, wait, reason = policy.plan(exc, attempt)
            policy.log(
                f"[{label}] attempt={attempt}/{policy.max_attempts} "
                f"kind={exc.kind.label if exc.kind else 'unclassified'} "
                f"action={action} reason=\"{reason}\" "
                + " ".join(exc.diagnostics.fields() if exc.diagnostics else [])
            )
            if action == "retry":
                policy.sleep(wait)
                policy.spent += wait
                attempt += 1
                continue
            if action == "defer":
                exc.deferred = True
            raise
        if policy is not None and attempt > 1:
            policy.log(f"[{label}] succeeded on attempt {attempt}/{policy.max_attempts}")
        return result


def failure_exit_code(exc: BaseException) -> int:
    """CLI exit code: the failure class for classified transport errors,
    otherwise the generic operational failure 1. Never 0."""
    if isinstance(exc, TransportError) and exc.kind is not None:
        return exc.kind.exit_code
    return 1


def result_line(exc: BaseException) -> str | None:
    """Stable machine-readable line for workflows (None if unclassified)."""
    if isinstance(exc, TransportError) and exc.kind is not None:
        return (
            f"UPDATER_RESULT kind={exc.kind.label} "
            f"exit={exc.kind.exit_code} "
            f"deferred={'yes' if exc.deferred else 'no'}"
        )
    return None
