"""Offline tests for HTTP diagnostics, optional token, bounded retry and
failure classification. No real network, sleeping or wall-clock waiting:
sleep, clock and log are injected; the only sockets are loopback servers."""

import http.server
import io
import json
import threading
import unittest
from email.message import Message
from unittest import mock
from urllib.error import HTTPError, URLError
from urllib.request import Request

from scripts.wealthfolio_updater import audit_execution
from scripts.wealthfolio_updater import github_http
from scripts.wealthfolio_updater.ghcr_http import (
    GhcrTransportError,
    fetch_ghcr_manifest,
)
from scripts.wealthfolio_updater.github_http import (
    GITHUB_RELEASES_ENDPOINT,
    GITHUB_TOKEN_ENV,
    MAX_GITHUB_TOKEN_CHARS,
    GitHubTransportError,
    fetch_github_release_page,
    read_github_token,
)
from scripts.wealthfolio_updater.transport import (
    FailureKind,
    RetryPolicy,
    TransportError,
    call_with_retry,
    describe_destination,
    failure_exit_code,
    rate_limit_wait,
    result_line,
)
from scripts.wealthfolio_updater.updater import SemVer
from scripts.wealthfolio_updater.tests.test_ghcr_transport import (
    FakeResponse as GhcrResponse,
    SequenceOpener,
    challenge_error,
    manifest_response,
    token_response,
)


NOW = 1_000_000.0
TOKEN = "ghs_SYNTHETICTOKEN0123456789"


class Page:
    status = 200

    def __init__(self, body=b"[]", link=None, status=200):
        self.status = status
        self._body = body
        self.headers = {}
        if link is not None:
            self.headers["Link"] = link

    def read(self, amount=-1):
        return self._body if amount is None or amount < 0 else self._body[:amount]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TrackedBody(io.BytesIO):
    def __init__(self, data=b""):
        super().__init__(data)
        self.was_closed = False

    def close(self):
        self.was_closed = True
        super().close()


def http_error(code, headers=None, body=b"", url=GITHUB_RELEASES_ENDPOINT):
    message = Message()
    for key, value in (headers or {}).items():
        message[key] = value
    return HTTPError(url, code, "x", message, TrackedBody(body))


class Script:
    """Opener whose steps are responses or exceptions, in order."""

    def __init__(self, *steps):
        self.steps = list(steps)
        self.calls = []

    def open(self, request, timeout=None):
        self.calls.append((request, timeout))
        if not self.steps:
            raise AssertionError("unexpected extra request")
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step


def policy(**kwargs):
    sleeps, logs = [], []
    p = RetryPolicy(
        sleep=sleeps.append,
        now=lambda: NOW,
        log=logs.append,
        **kwargs,
    )
    return p, sleeps, logs


def fetch(opener, retry, token=None):
    return fetch_github_release_page(1, opener=opener, retry=retry, token=token)


class TokenTests(unittest.TestCase):
    def test_no_token_means_unauthenticated(self):
        self.assertIsNone(read_github_token({}))
        self.assertIsNone(read_github_token({GITHUB_TOKEN_ENV: ""}))
        opener = Script(Page())
        fetch(opener, None)
        headers = {k.lower() for k, _ in opener.calls[0][0].header_items()}
        self.assertNotIn("authorization", headers)

    def test_optional_token_is_sent_to_the_github_api(self):
        self.assertEqual(read_github_token({GITHUB_TOKEN_ENV: TOKEN}), TOKEN)
        opener = Script(Page())
        fetch(opener, None, token=TOKEN)
        request = opener.calls[0][0]
        self.assertTrue(request.full_url.startswith("https://api.github.com/"))
        self.assertEqual(request.get_header("Authorization"), f"Bearer {TOKEN}")

    def test_invalid_token_is_rejected_without_echoing_it(self):
        for bad in ("has space", "new\nline", "x" * 9000, "tab\there"):
            with self.subTest(bad=bad[:12]):
                with self.assertRaises(GitHubTransportError) as ctx:
                    read_github_token({GITHUB_TOKEN_ENV: bad})
                self.assertNotIn(bad.strip()[:8] or "?", "")
                self.assertNotIn(bad, str(ctx.exception))

    # --- GitHub installation tokens are opaque credentials (IMPL-4-FIX-01) ---
    # All values below are synthetic. The stateless format is ~520 characters
    # and JWT-like; nothing here decodes or interprets a token.
    LEGACY = "ghs_" + "A1b2C3d4" * 4 + "Z9"
    STATELESS = "ghs_" + "eyJhbGciOiJSUzI1NiJ9" + "." + "Q" * 440 + "." + "r-s_t" * 10

    def test_opaque_tokens_of_any_realistic_format_and_length_are_accepted(self):
        samples = {
            "legacy": self.LEGACY,
            "stateless": self.STATELESS,
            "no prefix": "A" * 40,
            "unknown prefix": "xyz_" + "b" * 60,
            "base64 padding and slashes": "ab+/cd==" * 8,
            "256": "a" * 256,
            "~520": "a" * 520,
            "1024": "a" * 1024,
            "max": "a" * MAX_GITHUB_TOKEN_CHARS,
        }
        self.assertGreater(len(self.STATELESS), 500)
        for label, token in samples.items():
            with self.subTest(label, length=len(token)):
                self.assertEqual(read_github_token({GITHUB_TOKEN_ENV: token}), token)

    def test_long_tokens_are_sent_unmodified_to_the_github_api_only(self):
        for token in (self.LEGACY, self.STATELESS, "a" * 700):
            with self.subTest(length=len(token)):
                opener = Script(Page())
                fetch(opener, None, token=read_github_token({GITHUB_TOKEN_ENV: token}))
                request = opener.calls[0][0]
                self.assertTrue(request.full_url.startswith("https://api.github.com/"))
                self.assertEqual(request.get_header("Authorization"), f"Bearer {token}")
                self.assertEqual(len(request.header_items()), 4)

    def test_tokens_unsafe_in_an_http_header_are_rejected_without_echo(self):
        base = "a" * 40
        bad_values = {
            "space": base + " " + base,
            "leading space": " " + base,
            "trailing space": base + " ",
            "tab": base + "\t" + base,
            "newline": base + "\n",
            "carriage return": base + "\r",
            "CRLF injection": base + "\r\nX-Injected: 1",
            "LF injection": base + "\nX-Injected: 1",
            "NUL": base + "\x00",
            "DEL": base + "\x7f",
            "control": base + "\x1b[0m",
            "unicode": base + "\u00e9",
            "unicode separator": base + "\u2028",
            "too long": "a" * (MAX_GITHUB_TOKEN_CHARS + 1),
        }
        for label, bad in bad_values.items():
            with self.subTest(label):
                with self.assertRaises(GitHubTransportError) as ctx:
                    read_github_token({GITHUB_TOKEN_ENV: bad})
                self.assertNotIn(base, str(ctx.exception))
                self.assertNotIn("X-Injected", str(ctx.exception))

    def test_request_builder_refuses_unsafe_token_even_if_called_directly(self):
        for bad in ("a b", "a\r\nX: 1", "a\x00", "\u00e9"):
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(ValueError) as ctx:
                    github_http._build_request("https://api.github.com/x", bad)

    def test_rejected_long_token_is_an_auth_failure_without_anonymous_fallback(self):
        token = self.STATELESS
        opener = Script(http_error(401, {}))
        p, _, _ = policy()
        with self.assertRaises(GitHubTransportError) as ctx:
            fetch(opener, p, token=token)
        self.assertEqual(ctx.exception.kind, FailureKind.AUTH)
        self.assertNotIn(token, str(ctx.exception))
        self.assertEqual(len(opener.calls), 1)  # no retry, no anonymous second request
        self.assertTrue(opener.calls[0][0].has_header("Authorization"))

    def test_explicit_anonymous_mode_is_unchanged(self):
        # AUTH_MODE=none removes the variable before reading (candidate_cli);
        # an absent or empty variable is anonymous, and sends no credential.
        for environ in ({}, {GITHUB_TOKEN_ENV: ""}):
            self.assertIsNone(read_github_token(environ))

    def test_redirects_with_a_long_token_are_still_refused(self):
        handler = github_http._RejectRedirects()
        req = github_http._build_request("https://api.github.com/x", self.STATELESS)
        with self.assertRaises(HTTPError):
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/")

    def test_token_cannot_be_attached_to_another_destination(self):
        for url in (
            "https://ghcr.io/v2/x",
            "https://api.github.com.evil.example/x",
            "http://api.github.com/x",
            "https://evil.example/https://api.github.com/",
        ):
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    github_http._build_request(url, TOKEN)

    def test_ghcr_transport_has_no_credential_parameter(self):
        import inspect

        parameters = inspect.signature(fetch_ghcr_manifest).parameters
        self.assertEqual(set(parameters), {"version", "opener", "retry"})

    def test_production_wiring_gives_the_token_to_github_only(self):
        with mock.patch.object(audit_execution, "fetch_github_release_page") as gh, \
             mock.patch.object(audit_execution, "fetch_ghcr_manifest") as ghcr:
            p, _, logs = policy()
            page, manifest = audit_execution._resolve_transports(
                None, None, environ={GITHUB_TOKEN_ENV: TOKEN}, retry=p
            )
            page(3)
            manifest(SemVer.parse("3.8.0"))
        self.assertEqual(gh.call_args.kwargs["token"], TOKEN)
        self.assertIs(gh.call_args.kwargs["retry"], p)
        self.assertNotIn("token", ghcr.call_args.kwargs)
        self.assertIs(ghcr.call_args.kwargs["retry"], p)  # one shared budget
        self.assertIn("authenticated=yes", " ".join(logs))
        self.assertNotIn(TOKEN, " ".join(logs))

    def test_production_wiring_without_token_is_unauthenticated(self):
        with mock.patch.object(audit_execution, "fetch_github_release_page") as gh:
            p, _, logs = policy()
            page, _ = audit_execution._resolve_transports(
                None, None, environ={}, retry=p
            )
            page(1)
        self.assertIsNone(gh.call_args.kwargs["token"])
        self.assertIn("authenticated=no", " ".join(logs))

    def test_injected_transports_are_left_alone(self):
        def a(page):
            return None

        def b(version):
            return None

        self.assertEqual(
            audit_execution._resolve_transports(a, b, environ={}, retry=None),
            (a, b),
        )


class RedirectTests(unittest.TestCase):
    def test_redirect_is_refused_and_classified_without_retry(self):
        opener = Script(http_error(302, {"Location": "https://evil.example/"}))
        p, sleeps, _ = policy()
        with self.assertRaises(GitHubTransportError) as ctx:
            fetch(opener, p, token=TOKEN)
        self.assertEqual(ctx.exception.kind, FailureKind.INVALID_RESPONSE)
        self.assertEqual(len(opener.calls), 1)
        self.assertEqual(sleeps, [])
        self.assertNotIn(TOKEN, str(ctx.exception))

    def test_real_opener_never_follows_a_redirect_with_credentials(self):
        seen = []

        class Target(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(dict(self.headers))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *a):
                pass

        target = http.server.HTTPServer(("127.0.0.1", 0), Target)

        class Redirector(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header(
                    "Location", f"http://127.0.0.1:{target.server_port}/stolen"
                )
                self.end_headers()

            def log_message(self, *a):
                pass

        origin = http.server.HTTPServer(("127.0.0.1", 0), Redirector)
        threads = [
            threading.Thread(target=s.serve_forever, daemon=True)
            for s in (target, origin)
        ]
        for t in threads:
            t.start()
        try:
            request = Request(
                f"http://127.0.0.1:{origin.server_port}/x",
                headers={"Authorization": f"Bearer {TOKEN}"},
            )
            with self.assertRaises(HTTPError) as ctx:
                github_http._default_opener().open(request, timeout=5)
            ctx.exception.close()
        finally:
            for s in (target, origin):
                s.shutdown()
                s.server_close()
        self.assertEqual(seen, [])


class RetryTests(unittest.TestCase):
    def test_success_on_first_attempt(self):
        opener = Script(Page())
        p, sleeps, logs = policy()
        fetch(opener, p)
        self.assertEqual((len(opener.calls), sleeps, logs), (1, [], []))

    def test_temporary_failure_then_success(self):
        opener = Script(http_error(503), Page())
        p, sleeps, logs = policy()
        fetch(opener, p)
        self.assertEqual(len(opener.calls), 2)
        self.assertEqual(sleeps, [2.0])
        self.assertTrue(any("succeeded on attempt 2/3" in l for l in logs))

    def test_connection_failure_and_timeout_are_transient(self):
        for error in (URLError("down"), TimeoutError("slow"), ConnectionResetError()):
            with self.subTest(error=type(error).__name__):
                opener = Script(error, Page())
                p, sleeps, _ = policy()
                fetch(opener, p)
                self.assertEqual(sleeps, [2.0])

    def test_exhausted_budget_stops_at_three_attempts(self):
        opener = Script(*[http_error(502) for _ in range(5)])
        p, sleeps, _ = policy()
        with self.assertRaises(GitHubTransportError) as ctx:
            fetch(opener, p)
        self.assertEqual(len(opener.calls), 3)  # hard maximum
        self.assertEqual(sleeps, [2.0, 5.0])
        self.assertEqual(ctx.exception.kind, FailureKind.TRANSIENT)
        self.assertEqual((ctx.exception.attempts, ctx.exception.max_attempts), (3, 3))
        self.assertFalse(ctx.exception.deferred)

    def test_without_a_policy_there_is_a_single_attempt(self):
        opener = Script(http_error(503), Page())
        with self.assertRaises(GitHubTransportError):
            fetch(opener, None)
        self.assertEqual(len(opener.calls), 1)

    def test_retry_after_within_budget_is_honoured(self):
        opener = Script(http_error(429, {"Retry-After": "7"}), Page())
        p, sleeps, _ = policy()
        fetch(opener, p)
        self.assertEqual(sleeps, [7.0])
        self.assertEqual(p.spent, 7.0)

    def test_retry_after_exceeding_budget_defers_without_sleeping(self):
        opener = Script(http_error(429, {"Retry-After": "61"}), Page())
        p, sleeps, _ = policy()
        with self.assertRaises(GitHubTransportError) as ctx:
            fetch(opener, p)
        self.assertTrue(ctx.exception.deferred)
        self.assertEqual(ctx.exception.kind, FailureKind.RATE_LIMITED)
        self.assertEqual((len(opener.calls), sleeps), (1, []))
        self.assertIn("deferred=next-scheduled-run", str(ctx.exception))

    def test_retry_after_exactly_at_budget_is_allowed(self):
        opener = Script(http_error(429, {"Retry-After": "60"}), Page())
        p, sleeps, _ = policy()
        fetch(opener, p)
        self.assertEqual(sleeps, [60.0])

    def test_retry_after_http_date_is_supported(self):
        from email.utils import formatdate

        opener = Script(
            http_error(503, {"Retry-After": formatdate(NOW + 9, usegmt=True)}),
            Page(),
        )
        p, sleeps, _ = policy()
        fetch(opener, p)
        self.assertEqual(sleeps, [9.0])

    def test_invalid_retry_after_falls_back_to_backoff(self):
        opener = Script(http_error(503, {"Retry-After": "soon"}), Page())
        p, sleeps, _ = policy()
        fetch(opener, p)
        self.assertEqual(sleeps, [2.0])

    def test_rate_limit_reset_header_within_budget(self):
        headers = {
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": str(int(NOW) + 10),
        }
        opener = Script(http_error(403, headers), Page())
        p, sleeps, _ = policy()
        fetch(opener, p)
        self.assertEqual(sleeps, [11.0])

    def test_rate_limit_reset_header_beyond_budget_defers(self):
        headers = {
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": str(int(NOW) + 3000),
            "X-RateLimit-Limit": "60",
            "X-RateLimit-Resource": "core",
        }
        opener = Script(http_error(403, headers), Page())
        p, sleeps, _ = policy()
        with self.assertRaises(GitHubTransportError) as ctx:
            fetch(opener, p)
        self.assertEqual(ctx.exception.kind, FailureKind.RATE_LIMITED)
        self.assertTrue(ctx.exception.deferred)
        self.assertEqual((len(opener.calls), sleeps), (1, []))
        text = str(ctx.exception)
        for fragment in ("ratelimit_remaining=0", "ratelimit_limit=60", "ratelimit_resource=core"):
            self.assertIn(fragment, text)

    def test_explicit_429_without_wait_information_defers(self):
        opener = Script(http_error(429), Page())
        p, sleeps, _ = policy()
        with self.assertRaises(GitHubTransportError) as ctx:
            fetch(opener, p)
        self.assertTrue(ctx.exception.deferred)
        self.assertEqual((len(opener.calls), sleeps), (1, []))

    def test_403_with_rate_limit_message_is_rate_limited_and_defers(self):
        body = b'{"message":"API rate limit exceeded for 1.2.3.4"}'
        opener = Script(http_error(403, body=body), Page())
        p, sleeps, _ = policy()
        with self.assertRaises(GitHubTransportError) as ctx:
            fetch(opener, p)
        self.assertEqual(ctx.exception.kind, FailureKind.RATE_LIMITED)
        self.assertTrue(ctx.exception.deferred)
        self.assertNotIn("exceeded", str(ctx.exception))  # body never logged

    def test_ambiguous_403_is_not_rate_limiting_and_not_retried(self):
        opener = Script(http_error(403, body=b'{"message":"Forbidden"}'), Page())
        p, sleeps, _ = policy()
        with self.assertRaises(GitHubTransportError) as ctx:
            fetch(opener, p)
        self.assertEqual(ctx.exception.kind, FailureKind.FORBIDDEN)
        self.assertNotEqual(ctx.exception.kind, FailureKind.RATE_LIMITED)
        self.assertEqual((len(opener.calls), sleeps), (1, []))
        self.assertIn("without rate-limit evidence", str(ctx.exception))

    def test_authentication_failure_is_not_retried_or_downgraded(self):
        opener = Script(http_error(401), Page())
        p, sleeps, _ = policy()
        with self.assertRaises(GitHubTransportError) as ctx:
            fetch(opener, p, token=TOKEN)
        self.assertEqual(ctx.exception.kind, FailureKind.AUTH)
        self.assertEqual(len(opener.calls), 1)  # no silent unauthenticated retry
        self.assertNotIn(TOKEN, str(ctx.exception))

    def test_permanent_failures_are_not_retried(self):
        for code, kind in (
            (404, FailureKind.MISSING),
            (410, FailureKind.MISSING),
            (400, FailureKind.INVALID_RESPONSE),
            (422, FailureKind.INVALID_RESPONSE),
        ):
            with self.subTest(code=code):
                opener = Script(http_error(code), Page())
                p, sleeps, _ = policy()
                with self.assertRaises(GitHubTransportError) as ctx:
                    fetch(opener, p)
                self.assertEqual(ctx.exception.kind, kind)
                self.assertEqual((len(opener.calls), sleeps), (1, []))

    def test_invalid_response_contents_are_not_retried(self):
        cases = {
            "non-200 success status": Page(status=204),
            "oversized body": Page(body=b"x" * (github_http.MAX_RESPONSE_BYTES + 1)),
        }
        for name, response in cases.items():
            with self.subTest(name):
                opener = Script(response, Page())
                p, sleeps, _ = policy()
                with self.assertRaises(GitHubTransportError) as ctx:
                    fetch(opener, p)
                self.assertEqual(ctx.exception.kind, FailureKind.INVALID_RESPONSE)
                self.assertEqual((len(opener.calls), sleeps), (1, []))

    def test_budget_is_shared_by_every_operation_of_a_run(self):
        p, sleeps, _ = policy(budget_seconds=10)
        fetch(Script(http_error(429, {"Retry-After": "6"}), Page()), p)
        self.assertEqual(p.remaining(), 4)
        second = Script(http_error(429, {"Retry-After": "6"}), Page())
        with self.assertRaises(GitHubTransportError) as ctx:
            fetch(second, p)
        self.assertTrue(ctx.exception.deferred)
        self.assertEqual(sleeps, [6.0])  # cumulative sleeping never exceeds 10

    def test_error_responses_are_closed(self):
        error = http_error(503)
        body = error.fp
        with self.assertRaises(GitHubTransportError):
            fetch(Script(error), None)
        self.assertTrue(body.was_closed)

    def test_each_attempt_uses_the_bounded_timeout(self):
        opener = Script(http_error(503), http_error(503), Page())
        p, _, _ = policy()
        fetch(opener, p)
        self.assertEqual(
            {t for _, t in opener.calls}, {github_http.GITHUB_TIMEOUT_SECONDS}
        )

    def test_unclassified_error_is_never_retried(self):
        attempts = []

        def operation():
            attempts.append(1)
            raise TransportError("plain")

        p, sleeps, _ = policy()
        with self.assertRaises(TransportError):
            call_with_retry(operation, policy=p, label="t")
        self.assertEqual((len(attempts), sleeps), (1, []))


class DiagnosticsTests(unittest.TestCase):
    def test_failure_reports_status_destination_headers_and_attempts(self):
        headers = {
            "Retry-After": "120",
            "X-RateLimit-Limit": "60",
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": "1700000000",
            "X-RateLimit-Resource": "core",
            "X-GitHub-Request-Id": "ABCD:1234:5678",
            "Authorization": f"Bearer {TOKEN}",   # must never be echoed
            "Set-Cookie": "session=secret",
        }
        p, _, logs = policy()
        with self.assertRaises(GitHubTransportError) as ctx:
            fetch(Script(http_error(403, headers)), p, token=TOKEN)
        text = str(ctx.exception) + "\n" + "\n".join(logs)
        for fragment in (
            "status=403",
            "dest=api.github.com/repos/wealthfolio/wealthfolio/releases",
            "retry_after=120",
            "request_id=ABCD:1234:5678",
            "attempts=1/3",
            "kind=rate_limited",
        ):
            self.assertIn(fragment, text)
        for secret in (TOKEN, "session=secret", "Bearer", "per_page"):
            self.assertNotIn(secret, text)

    def test_destination_strips_credentials_query_and_fragment(self):
        self.assertEqual(
            describe_destination("https://user:pw@api.github.com/a/b?token=x#f"),
            "api.github.com/a/b",
        )

    def test_header_values_are_sanitised_and_bounded(self):
        error = http_error(503, {"X-GitHub-Request-Id": "a b\tc" + "z" * 200})
        with self.assertRaises(GitHubTransportError) as ctx:
            fetch(Script(error), None)
        value = ctx.exception.diagnostics.request_id
        self.assertLessEqual(len(value), 64)
        self.assertNotRegex(value, r"\s")

    def test_rate_limit_wait_rules(self):
        from scripts.wealthfolio_updater.transport import RequestDiagnostics as D

        self.assertIsNone(rate_limit_wait(None, NOW))
        self.assertIsNone(rate_limit_wait(D("d"), NOW))
        self.assertEqual(rate_limit_wait(D("d", retry_after="5"), NOW), 5.0)
        # Retry-After wins over the reset time.
        both = D("d", retry_after="5", rate_limit_remaining="0", rate_limit_reset=str(int(NOW) + 500))
        self.assertEqual(rate_limit_wait(both, NOW), 5.0)
        # A reset time only counts when the quota is actually exhausted.
        self.assertIsNone(
            rate_limit_wait(D("d", rate_limit_remaining="3", rate_limit_reset=str(int(NOW) + 5)), NOW)
        )
        # A reset already in the past never yields a negative wait.
        self.assertEqual(
            rate_limit_wait(D("d", rate_limit_remaining="0", rate_limit_reset=str(int(NOW) - 50)), NOW),
            1.0,
        )


class GhcrReliabilityTests(unittest.TestCase):
    VERSION = SemVer.parse("3.8.0")

    def flow(self, *tail, first=None):
        return [first or challenge_error(), token_response(), *tail]

    def test_transient_manifest_failure_retries_the_whole_flow(self):
        manifest_url = "https://ghcr.io/v2/wealthfolio/wealthfolio/manifests/3.8.0"
        opener = SequenceOpener(
            *self.flow(http_error(503, url=manifest_url)),
            *self.flow(manifest_response()),
        )
        p, sleeps, _ = policy()
        result = fetch_ghcr_manifest(self.VERSION, opener=opener, retry=p)
        self.assertEqual(len(opener.calls), 6)
        self.assertEqual(sleeps, [2.0])
        self.assertEqual(result.content_digest, "sha256:" + "a" * 64)

    def test_attempts_are_capped_at_three_flows(self):
        url = "https://ghcr.io/v2/wealthfolio/wealthfolio/manifests/3.8.0"
        opener = SequenceOpener(
            *self.flow(http_error(503, url=url)),
            *self.flow(http_error(503, url=url)),
            *self.flow(http_error(503, url=url)),
        )
        p, _, _ = policy()
        with self.assertRaises(GhcrTransportError) as ctx:
            fetch_ghcr_manifest(self.VERSION, opener=opener, retry=p)
        self.assertEqual(len(opener.calls), 9)
        self.assertEqual(ctx.exception.attempts, 3)

    def test_token_endpoint_rate_limit_beyond_budget_defers(self):
        opener = SequenceOpener(
            challenge_error(),
            http_error(429, {"Retry-After": "600"}, url="https://ghcr.io/token"),
        )
        p, sleeps, _ = policy()
        with self.assertRaises(GhcrTransportError) as ctx:
            fetch_ghcr_manifest(self.VERSION, opener=opener, retry=p)
        self.assertTrue(ctx.exception.deferred)
        self.assertEqual((len(opener.calls), sleeps), (2, []))

    def test_missing_manifest_is_classified_and_not_retried(self):
        url = "https://ghcr.io/v2/wealthfolio/wealthfolio/manifests/3.8.0"
        opener = SequenceOpener(*self.flow(http_error(404, url=url)))
        p, sleeps, _ = policy()
        with self.assertRaises(GhcrTransportError) as ctx:
            fetch_ghcr_manifest(self.VERSION, opener=opener, retry=p)
        self.assertEqual(ctx.exception.kind, FailureKind.MISSING)
        self.assertEqual((len(opener.calls), sleeps), (3, []))

    def test_content_violation_is_invalid_response_and_not_retried(self):
        bad = GhcrResponse(body=b"{}", headers={"Content-Type": "x"})
        opener = SequenceOpener(*self.flow(bad))
        p, sleeps, _ = policy()
        with self.assertRaises(GhcrTransportError) as ctx:
            fetch_ghcr_manifest(self.VERSION, opener=opener, retry=p)
        self.assertEqual(ctx.exception.kind, FailureKind.INVALID_RESPONSE)
        self.assertEqual((len(opener.calls), sleeps), (3, []))

    def test_unexpected_initial_status_is_classified(self):
        url = "https://ghcr.io/v2/wealthfolio/wealthfolio/manifests/3.8.0"
        opener = SequenceOpener(http_error(403, url=url))
        with self.assertRaises(GhcrTransportError) as ctx:
            fetch_ghcr_manifest(self.VERSION, opener=opener)
        self.assertEqual(ctx.exception.kind, FailureKind.FORBIDDEN)

    def test_only_ghcr_issued_pull_token_is_sent(self):
        opener = SequenceOpener(*self.flow(manifest_response()))
        fetch_ghcr_manifest(self.VERSION, opener=opener, retry=policy()[0])
        auth = [r.get_header("Authorization") for r, _ in opener.calls]
        self.assertEqual(auth[:2], [None, None])
        self.assertEqual(auth[2], "Bearer test-token_1234567890")


class ExitCodeTests(unittest.TestCase):
    def test_every_failure_kind_has_a_distinct_nonzero_exit_code(self):
        codes = [k.exit_code for k in FailureKind]
        self.assertEqual(len(set(codes)), len(codes))
        self.assertNotIn(0, codes)
        self.assertNotIn(1, codes)

    def test_failure_exit_code_and_result_line(self):
        error = GitHubTransportError("x", kind=FailureKind.RATE_LIMITED)
        error.deferred = True
        self.assertEqual(failure_exit_code(error), 33)
        self.assertEqual(
            result_line(error),
            "UPDATER_RESULT kind=rate_limited exit=33 deferred=yes",
        )

    def test_unclassified_failures_stay_exit_one_without_result_line(self):
        for error in (GitHubTransportError("x"), ValueError("x"), OSError("x")):
            with self.subTest(type=type(error).__name__):
                self.assertEqual(failure_exit_code(error), 1)
                self.assertIsNone(result_line(error))

    def test_clis_return_the_classified_exit_code(self):
        from scripts.wealthfolio_updater import audit_cli, update_cli

        for module in (audit_cli, update_cli):
            with self.subTest(cli=module.__name__):
                def execute(**kwargs):
                    error = GitHubTransportError("down", kind=FailureKind.TRANSIENT)
                    error.attempts, error.max_attempts = 3, 3
                    raise error

                out, err = io.StringIO(), io.StringIO()
                argv = ["--repository-root", ".", "--expected-git-sha", "a" * 40]
                if module is audit_cli:
                    argv += ["--markdown-output", "/nonexistent/x.md"]
                code = module.run_cli(argv, execute_audit=execute, stdout=out, stderr=err)
                self.assertEqual(code, 30)
                self.assertEqual(out.getvalue(), "")  # nothing is authorized
                self.assertIn("UPDATER_RESULT kind=transient exit=30", err.getvalue())

    def test_failure_never_yields_a_plan_or_update_output(self):
        from scripts.wealthfolio_updater import update_cli

        out, err = io.StringIO(), io.StringIO()

        def execute(**kwargs):
            raise GhcrTransportError("x", kind=FailureKind.MISSING)

        code = update_cli.run_cli(
            ["--repository-root", ".", "--expected-git-sha", "a" * 40],
            execute_audit=execute,
            stdout=out,
            stderr=err,
        )
        self.assertEqual(code, 31)
        self.assertNotIn("UPDATED", out.getvalue())
        self.assertNotIn("NOOP", out.getvalue())


# The IMPL-3 workflow-preparation assertions (token not yet wired, TARGET_BRANCH
# step) described the single-job workflow. Their properties are now enforced,
# more strictly, by test_audit_workflow.py for the three-stage workflow.


if __name__ == "__main__":
    unittest.main()
