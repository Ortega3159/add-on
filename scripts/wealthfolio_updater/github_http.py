from __future__ import annotations

import http.client
import re
from collections.abc import Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    Request,
    build_opener,
)

from .discovery import GitHubReleasePageResponse
from .transport import (
    FailureKind,
    RetryPolicy,
    TransportError,
    call_with_retry,
    diagnostics_from,
    http_failure,
    network_failure,
)


GITHUB_RELEASES_ENDPOINT = (
    "https://api.github.com/repos/"
    "wealthfolio/wealthfolio/releases"
)

GITHUB_API_VERSION = "2026-03-10"
GITHUB_PER_PAGE = 20
GITHUB_TIMEOUT_SECONDS = 10
MAX_RESPONSE_BYTES = 2 * 1024 * 1024

# Optional read-only token for the GitHub API ONLY. Unset or empty means
# unauthenticated operation (the default, and what local runs use).
GITHUB_TOKEN_ENV = "WEALTHFOLIO_UPDATER_GITHUB_TOKEN"
_GITHUB_API_HOST = "api.github.com"

# A GitHub token is an OPAQUE credential: its prefix, alphabet, structure and
# length are not part of any contract (installation tokens went from ~40 to
# ~520 characters, and may change again). Nothing here decodes or interprets
# one. The only checks protect the HTTP header it is placed into: visible
# ASCII only (no whitespace, no control characters, no CR/LF, nothing that
# could split or inject a header) and a generous sanity bound.
MAX_GITHUB_TOKEN_CHARS = 8192
_HEADER_SAFE_TOKEN_RE = re.compile(r"[\x21-\x7e]+")


def _is_header_safe(token: str) -> bool:
    return (
        0 < len(token) <= MAX_GITHUB_TOKEN_CHARS
        and _HEADER_SAFE_TOKEN_RE.fullmatch(token) is not None
    )

_USER_AGENT = "wealthfolio-home-assistant-updater"


class GitHubTransportError(TransportError):
    """GitHub release discovery transport failed."""


def read_github_token(environ: Mapping[str, str]) -> str | None:
    """Return the optional API token, or None. Never echoes the value."""
    value = environ.get(GITHUB_TOKEN_ENV)
    if value is None or value == "":
        return None
    if not _is_header_safe(value):
        raise GitHubTransportError(
            f"{GITHUB_TOKEN_ENV} is set but cannot be used as an HTTP "
            "header value (whitespace, control or non-ASCII characters, or "
            "excessive length); value not shown"
        )
    return value


class _RejectRedirects(HTTPRedirectHandler):
    """Every redirect is refused, so credentials are never forwarded."""

    def redirect_request(
        self,
        req,
        fp,
        code,
        msg,
        headers,
        newurl,
    ):
        raise HTTPError(
            req.full_url,
            code,
            "redirect rejected",
            headers,
            fp,
        )


def _default_opener():
    return build_opener(_RejectRedirects())


def _page_url(page: int) -> str:
    return (
        f"{GITHUB_RELEASES_ENDPOINT}"
        f"?per_page={GITHUB_PER_PAGE}&page={page}"
    )


def _build_request(url: str, token: str | None) -> Request:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
        "User-Agent": _USER_AGENT,
    }

    if token is not None:
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.hostname != _GITHUB_API_HOST:
            raise ValueError(
                "the GitHub token may only be sent to https://"
                f"{_GITHUB_API_HOST}"
            )
        if not _is_header_safe(token):
            # Defence in depth for callers that bypass read_github_token.
            raise ValueError("the GitHub token is not safe for an HTTP header")
        headers["Authorization"] = f"Bearer {token}"

    return Request(url, method="GET", headers=headers)


def _fetch_once(
    url: str,
    *,
    opener,
    token: str | None,
) -> GitHubReleasePageResponse:
    request = _build_request(url, token)

    try:
        with opener.open(
            request,
            timeout=GITHUB_TIMEOUT_SECONDS,
        ) as response:
            status = getattr(response, "status", None)

            if status != 200:
                raise GitHubTransportError(
                    f"unexpected HTTP status: {status}",
                    kind=FailureKind.INVALID_RESPONSE,
                    diagnostics=diagnostics_from(
                        url, status, getattr(response, "headers", None)
                    ),
                )

            body = response.read(
                MAX_RESPONSE_BYTES + 1
            )

            if not isinstance(body, bytes):
                raise GitHubTransportError(
                    "GitHub response body must be bytes",
                    kind=FailureKind.INVALID_RESPONSE,
                )

            if len(body) > MAX_RESPONSE_BYTES:
                raise GitHubTransportError(
                    "response body exceeds limit",
                    kind=FailureKind.INVALID_RESPONSE,
                )

            link_header = response.headers.get(
                "Link"
            )

            if (
                link_header is not None
                and type(link_header) is not str
            ):
                raise GitHubTransportError(
                    "GitHub Link header must be text",
                    kind=FailureKind.INVALID_RESPONSE,
                )

            return GitHubReleasePageResponse(
                body=body,
                link_header=link_header,
            )

    except GitHubTransportError:
        raise

    except HTTPError as exc:
        try:
            raise http_failure(
                GitHubTransportError,
                f"GitHub request failed: HTTP {exc.code}",
                exc,
                url=url,
            ) from exc
        finally:
            exc.close()

    except (
        URLError,
        TimeoutError,
        OSError,
        http.client.HTTPException,
    ) as exc:
        raise network_failure(
            GitHubTransportError,
            "GitHub request failed",
            url=url,
        ) from exc


def fetch_github_release_page(
    page: int,
    *,
    opener=None,
    token: str | None = None,
    retry: RetryPolicy | None = None,
) -> GitHubReleasePageResponse:
    """Fetch one release page.

    ``token`` (optional) is sent only to api.github.com. ``retry`` (optional)
    enables the bounded retry policy; without it there is a single attempt.
    """
    if type(page) is not int or page <= 0:
        raise ValueError(
            "page must be a positive integer"
        )

    url = _page_url(page)

    if opener is None:
        opener = _default_opener()

    return call_with_retry(
        lambda: _fetch_once(url, opener=opener, token=token),
        policy=retry,
        label=f"github page={page}",
    )
