"""Unit tests for .agents/tools/board_watch.py."""

from __future__ import annotations

import contextlib
import errno
import io
import json
import os
import ssl
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import board_watch as bw
from delegation_models import load_policy


class TokenResolutionTests(unittest.TestCase):
    def result(self, code: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess([], code, out, err)

    def absent(self) -> subprocess.CompletedProcess:
        return self.result(1, err="no oauth token found for github.com account expected-owner\n")

    def test_stored_credential_preferred_and_actual_candidate_verified(self) -> None:
        with (
            mock.patch.dict(os.environ, {
                "GH_TOKEN": "stale-token", "GITHUB_TOKEN": "fallback-token",
                "GH_ENTERPRISE_TOKEN": "enterprise-token", "GH_HOST": "other.example",
            }, clear=True),
            mock.patch.object(bw.subprocess, "run", side_effect=[
                self.result(out="stored-token\n"), self.result(out="expected-owner\n"),
            ]) as run,
        ):
            self.assertEqual(bw.resolve_gh_token("expected-owner"), "stored-token")
            lookup, verify = run.call_args_list
            self.assertEqual(lookup.args[0], [
                "gh", "auth", "token", "--hostname", "github.com", "--user", "expected-owner",
            ])
            self.assertNotIn("GH_TOKEN", lookup.kwargs["env"])
            self.assertNotIn("GITHUB_TOKEN", lookup.kwargs["env"])
            self.assertEqual(verify.args[0], [
                "gh", "api", "--hostname", "github.com", "user", "--jq", ".login",
            ])
            self.assertEqual(verify.kwargs["env"]["GH_TOKEN"], "stored-token")
            self.assertEqual(verify.kwargs["env"]["GITHUB_TOKEN"], "stored-token")
            self.assertNotIn("GH_ENTERPRISE_TOKEN", verify.kwargs["env"])
            self.assertEqual(os.environ["GH_TOKEN"], "stale-token")

    def test_token_only_fallback_after_confirmed_absence(self) -> None:
        for env in (
            {"GH_TOKEN": "fallback-token"},
            {"GITHUB_TOKEN": "fallback-token"},
            {"GH_TOKEN": " ", "GITHUB_TOKEN": "fallback-token"},
        ):
            with (
                self.subTest(env=env),
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(bw.subprocess, "run", side_effect=[
                    self.absent(), self.result(out="expected-owner\n"),
                ]) as run,
            ):
                self.assertEqual(bw.resolve_gh_token("expected-owner"), "fallback-token")
                self.assertEqual(run.call_args.kwargs["env"]["GH_TOKEN"], "fallback-token")
                self.assertEqual(run.call_args.kwargs["env"]["GITHUB_TOKEN"], "fallback-token")
                self.assertNotIn("GH_TOKEN", run.call_args_list[0].kwargs["env"])
                self.assertNotIn("GITHUB_TOKEN", run.call_args_list[0].kwargs["env"])

    def test_both_tokens_prefer_gh_token_without_lower_precedence_rescue(self) -> None:
        for verification, lower_token in (
            (self.result(out="expected-owner\n"), "wrong-lower-token"),
            (self.result(out="wrong-owner\n"), "correct-lower-token"),
            (self.result(1, err="invalid-token"), "correct-lower-token"),
            (subprocess.TimeoutExpired("gh", 15), "correct-lower-token"),
        ):
            with (
                self.subTest(verification=type(verification).__name__, lower_token=lower_token),
                mock.patch.dict(os.environ, {
                    "GH_TOKEN": "selected-token", "GITHUB_TOKEN": lower_token,
                }, clear=True),
                mock.patch.object(bw.subprocess, "run", side_effect=[
                    self.absent(), verification,
                    self.result(out="expected-owner\n"),
                ]) as run,
            ):
                if isinstance(verification, subprocess.CompletedProcess) and (
                    verification.returncode == 0 and verification.stdout == "expected-owner\n"
                ):
                    self.assertEqual(bw.resolve_gh_token("expected-owner"), "selected-token")
                else:
                    with self.assertRaises(RuntimeError):
                        bw.resolve_gh_token("expected-owner")
                self.assertEqual(run.call_count, 2)
                self.assertEqual(run.call_args.kwargs["env"]["GH_TOKEN"], "selected-token")
                self.assertEqual(run.call_args.kwargs["env"]["GITHUB_TOKEN"], "selected-token")

    def test_wrong_or_nonexact_owner_rejected_without_secret_output(self) -> None:
        cases = (
            (lookup, login)
            for lookup in (self.absent(), self.result(out="stored-token"))
            for login in ("wrong-owner", "Expected-owner", "", "expected-owner\nwrong-owner")
        )
        for lookup, login in cases:
            with (
                self.subTest(login=login),
                mock.patch.dict(os.environ, {"GITHUB_TOKEN": "secret-token"}, clear=True),
                mock.patch.object(bw.subprocess, "run", side_effect=[
                    lookup, self.result(out=login),
                ]),
                self.assertRaisesRegex(RuntimeError, "exactly match") as raised,
            ):
                bw.resolve_gh_token("expected-owner")
            self.assertNotIn("secret-token", str(raised.exception))

    def test_absent_or_blank_tokens_rejected(self) -> None:
        for env in ({}, {"GITHUB_TOKEN": " "}, {"GH_TOKEN": " "},
                    {"GH_TOKEN": " ", "GITHUB_TOKEN": " "}):
            with (
                self.subTest(env=env),
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(bw.subprocess, "run", return_value=self.absent()) as run,
                self.assertRaisesRegex(RuntimeError, "GH_TOKEN/GITHUB_TOKEN missing"),
            ):
                bw.resolve_gh_token("expected-owner")
            self.assertEqual(run.call_count, 1)

    def test_lookup_errors_never_fall_back(self) -> None:
        for failure in (
            self.result(1, err="network error secret-token"),
            self.result(0),
            self.result(1, out="secret-token", err=self.absent().stderr),
            self.result(2, err=self.absent().stderr),
            self.result(1, err=self.absent().stderr + "extra diagnostic"),
            OSError("secret-token"),
            subprocess.TimeoutExpired("gh", 15, stderr="secret-token"),
        ):
            with (
                self.subTest(failure=type(failure).__name__),
                mock.patch.dict(os.environ, {
                    "GH_TOKEN": "secret-token", "GITHUB_TOKEN": "lower-token",
                }, clear=True),
                mock.patch.object(bw.subprocess, "run", side_effect=[failure]) as run,
                self.assertRaisesRegex(RuntimeError, "lookup failed") as raised,
            ):
                bw.resolve_gh_token("expected-owner")
            self.assertEqual(run.call_count, 1)
            self.assertNotIn("secret-token", str(raised.exception))

    def test_verification_errors_never_return_candidate(self) -> None:
        for lookup in (self.absent(), self.result(out="stored-token")):
            for failure in (
                self.result(1, err="network error secret-token"),
                OSError("secret-token"),
                subprocess.TimeoutExpired("gh", 15, stderr="secret-token"),
            ):
                with (
                    self.subTest(stored=lookup.returncode == 0, failure=type(failure).__name__),
                    mock.patch.dict(os.environ, {"GITHUB_TOKEN": "secret-token"}, clear=True),
                    mock.patch.object(bw.subprocess, "run", side_effect=[lookup, failure]),
                    self.assertRaisesRegex(RuntimeError, "verification failed") as raised,
                ):
                    bw.resolve_gh_token("expected-owner")
                self.assertNotIn("secret-token", str(raised.exception))

    def test_unspecified_account_environment_policy_unchanged(self) -> None:
        with (
            mock.patch.dict(os.environ, {
                "GH_TOKEN": "legacy-token", "GITHUB_TOKEN": "fallback-token",
            }, clear=True),
            mock.patch.object(bw.subprocess, "run") as run,
        ):
            self.assertEqual(bw.resolve_gh_token(""), "legacy-token")
            run.assert_not_called()


class TLSContextTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clean_env = {
            key: value for key, value in os.environ.items()
            if key not in {"SSL_CERT_FILE", "SSL_CERT_DIR"}
        }

    def test_explicit_ca_settings_take_precedence_over_certifi(self) -> None:
        with tempfile.TemporaryDirectory() as capath:
            for settings in (
                {"SSL_CERT_FILE": "trusted.pem"},
                {"SSL_CERT_DIR": capath},
                {"SSL_CERT_FILE": "trusted.pem", "SSL_CERT_DIR": capath},
            ):
                certifi = mock.Mock()
                with (
                    self.subTest(settings=settings),
                    mock.patch.dict(os.environ, {**self.clean_env, **settings}, clear=True),
                    mock.patch.dict(sys.modules, {"certifi": certifi}),
                    mock.patch.object(bw.ssl, "create_default_context") as create,
                ):
                    self.assertIs(bw.create_ssl_context(), create.return_value)
                    create.assert_called_once_with(
                        cafile=settings.get("SSL_CERT_FILE"), capath=settings.get("SSL_CERT_DIR"),
                    )
                    certifi.where.assert_not_called()

    def test_invalid_explicit_directory_rejected_even_with_valid_ca_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cafile = Path(tmp) / "ca.pem"
            with mock.patch.dict(os.environ, self.clean_env, clear=True):
                certificates = ssl.create_default_context().get_ca_certs(binary_form=True)
                cafile.write_text(ssl.DER_cert_to_PEM_cert(certificates[0]), encoding="ascii")
                ssl.create_default_context(cafile=str(cafile))
            for capath in (Path(tmp) / "missing", cafile):
                with (
                    self.subTest(capath=capath.name),
                    mock.patch.dict(os.environ, {
                        **self.clean_env, "SSL_CERT_FILE": str(cafile), "SSL_CERT_DIR": str(capath),
                    }, clear=True),
                    self.assertRaisesRegex(RuntimeError, "SSL_CERT_DIR") as raised,
                ):
                    bw.create_ssl_context()
                self.assertNotIn(tmp, str(raised.exception))

    def test_certifi_augments_default_store_without_explicit_settings(self) -> None:
        certifi = mock.Mock()
        certifi.where.return_value = "certifi-bundle.pem"
        with (
            mock.patch.dict(os.environ, self.clean_env, clear=True),
            mock.patch.dict(sys.modules, {"certifi": certifi}),
            mock.patch.object(bw.ssl, "create_default_context") as create,
        ):
            self.assertIs(bw.create_ssl_context(), create.return_value)
            create.assert_called_once_with()
            create.return_value.load_verify_locations.assert_called_once_with(
                cafile="certifi-bundle.pem",
            )

    def test_missing_certifi_uses_verified_default_context(self) -> None:
        with (
            mock.patch.dict(os.environ, self.clean_env, clear=True),
            mock.patch.dict(sys.modules, {"certifi": None}),
        ):
            context = bw.create_ssl_context()
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)

    def test_broken_optional_bundle_keeps_verified_system_trust(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            malformed = Path(tmp) / "malformed.pem"
            malformed.write_text("not a certificate", encoding="utf-8")
            for bundle in (Path(tmp) / "missing.pem", malformed):
                certifi = mock.Mock()
                certifi.where.return_value = str(bundle)
                with (
                    self.subTest(bundle=bundle.name),
                    mock.patch.dict(os.environ, self.clean_env, clear=True),
                    mock.patch.dict(sys.modules, {"certifi": certifi}),
                ):
                    default = ssl.create_default_context()
                    context = bw.create_ssl_context()
                    self.assertEqual(
                        context.get_ca_certs(binary_form=True),
                        default.get_ca_certs(binary_form=True),
                    )
                    self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
                    self.assertTrue(context.check_hostname)

    def test_blank_ca_settings_still_use_certifi(self) -> None:
        for value in ("", " \t "):
            with (
                self.subTest(value=value),
                mock.patch.dict(
                    os.environ,
                    {**self.clean_env, "SSL_CERT_FILE": value, "SSL_CERT_DIR": value},
                    clear=True,
                ),
                mock.patch.dict(sys.modules, {"certifi": mock.Mock()}) as modules,
                mock.patch.object(bw.ssl, "create_default_context") as create,
            ):
                bw.create_ssl_context()
                create.assert_called_once_with()
                create.return_value.load_verify_locations.assert_called_once_with(
                    cafile=modules["certifi"].where(),
                )

    def test_missing_ca_bundle_emits_content_free_remediation(self) -> None:
        with (
            mock.patch.object(bw, "create_ssl_context", side_effect=FileNotFoundError("private path")),
            mock.patch.object(bw.urllib.request, "urlopen") as urlopen,
            self.assertRaisesRegex(RuntimeError, "TLS CA bundle missing") as raised,
        ):
            bw.fetch_comments_http("owner/repo", 1, "private-token")
        self.assertIn("SSL_CERT_FILE", str(raised.exception))
        self.assertIn("verification remains enabled", str(raised.exception))
        self.assertNotIn("private", str(raised.exception))
        urlopen.assert_not_called()

    def test_invalid_explicit_bundle_fails_without_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            malformed = Path(tmp) / "malformed.pem"
            malformed.write_text("not a certificate", encoding="utf-8")
            for bundle, error in ((Path(tmp) / "missing.pem", FileNotFoundError),
                                  (malformed, ssl.SSLError)):
                with (
                    self.subTest(bundle=bundle.name),
                    mock.patch.dict(
                        os.environ, {**self.clean_env, "SSL_CERT_FILE": str(bundle)}, clear=True,
                    ),
                    self.assertRaises(error),
                ):
                    bw.create_ssl_context()

    def test_certificate_failure_hint_is_safe_for_direct_and_wrapped_errors(self) -> None:
        failure = ssl.SSLCertVerificationError(1, "private certificate detail")
        for error in (failure, bw.urllib.error.URLError(failure)):
            with (
                self.subTest(error=type(error).__name__),
                mock.patch.object(bw, "create_ssl_context"),
                mock.patch.object(bw.urllib.request, "urlopen", side_effect=error) as urlopen,
                self.assertRaisesRegex(RuntimeError, "TLS certificate verification failed") as raised,
            ):
                bw.fetch_comments_http("owner/repo", 1, "private-token")
            message = str(raised.exception)
            self.assertIn("SSL_CERT_FILE", message)
            self.assertIn("python -m certifi", message)
            self.assertIn("verification remains enabled", message)
            self.assertNotIn("private", message)
            self.assertEqual(urlopen.call_count, 1)

    def test_http_pagination_reuses_context_and_preserves_conditional_get(self) -> None:
        first = mock.MagicMock()
        first.__enter__.return_value = first
        first.headers = {
            "ETag": '"new"',
            "Link": '<https://api.github.com/next>; rel="next"',
        }
        first.read.return_value = b'[{"id": 1}]'
        second = mock.MagicMock()
        second.__enter__.return_value = second
        second.headers = {}
        second.read.return_value = b'[{"id": 2}]'
        with (
            mock.patch.object(bw, "create_ssl_context") as create,
            mock.patch.object(bw.urllib.request, "urlopen", side_effect=[first, second]) as urlopen,
        ):
            result = bw.fetch_comments_http("owner/repo", 1, "token", etag='"old"')
        self.assertEqual(result, bw.FetchResult(200, '"new"', [{"id": 1}, {"id": 2}]))
        create.assert_called_once_with()
        for call in urlopen.call_args_list:
            self.assertIs(call.kwargs["context"], create.return_value)
        requests = [call.args[0] for call in urlopen.call_args_list]
        self.assertEqual(requests[0].get_header("If-none-match"), '"old"')
        self.assertIsNone(requests[1].get_header("If-none-match"))

    def test_http_304_still_returns_unchanged_result(self) -> None:
        with (
            mock.patch.object(bw, "create_ssl_context"),
            mock.patch.object(
                bw.urllib.request, "urlopen",
                side_effect=bw.urllib.error.HTTPError("https://example.invalid", 304, "", {}, None),
            ),
        ):
            self.assertEqual(
                bw.fetch_comments_http("owner/repo", 1, "token", etag='"old"'),
                bw.FetchResult(304, '"old"', []),
            )


class LockOwnershipTests(unittest.TestCase):
    def test_cross_session_contention_caps_sleep_to_window(self) -> None:
        for once, interval, max_seconds, pause in (
            (True, 60, 1200, None),
            (False, 60, 1200, 60),
            (False, 86400, 1, 1),
            (False, 0, 60, None),
            (False, -1, 60, None),
            (False, 60, 0, 60),
            (False, 60, -1, 60),
        ):
            with self.subTest(
                once=once, interval=interval, max_seconds=max_seconds,
            ), tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp) / "state.json"
                out = io.StringIO()
                fetcher = mock.Mock(side_effect=AssertionError("fetch"))
                token_provider = mock.Mock(side_effect=AssertionError("token"))
                sleep = mock.Mock()
                with bw.exclusive_file_lock(state.with_suffix(".lock")) as handle:
                    bw.write_lock_owner(handle, "s-old")
                    rc = bw.run_watcher(
                        repo="owner/repo", issue=1, state_path=state,
                        ignore_prefixes=(), ignore_sessions=("s-new",),
                        interval=interval, max_seconds=max_seconds, once=once, seed_id=None,
                        fetcher=fetcher, token_provider=token_provider, sleep_fn=sleep, out=out,
                    )
                self.assertEqual(rc, 2)
                self.assertTrue(out.getvalue().startswith("ERROR"))
                self.assertEqual(len(out.getvalue().splitlines()), 1)
                if pause is None:
                    sleep.assert_not_called()
                else:
                    sleep.assert_called_once_with(pause)
                fetcher.assert_not_called()
                token_provider.assert_not_called()

    def test_cross_process_contention_reports_only_different_session(self) -> None:
        script = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import board_watch as bw

def token_provider():
    print(f"ready {bw.os.getpid()}", flush=True)
    sys.stdin.readline()
    return "tok"

bw.resolve_gh_token = lambda user: token_provider()
bw.fetch_comments_http = lambda *a, **kw: bw.FetchResult(200, None, [])
raise SystemExit(bw.main([
    "--state", sys.argv[2], "--session", "s-old", "--once",
]))
"""
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            bw.save_state(state, {"session_tag": "s-new"})
            with subprocess.Popen(
                [sys.executable, "-c", script, str(Path(bw.__file__).parent), str(state)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            ) as holder:
                try:
                    ready, pid = holder.stdout.readline().strip().split()
                    self.assertEqual(ready, "ready")
                    for session, expected in (("s-new", 2), ("s-old", 0), (None, 0)):
                        with self.subTest(session=session):
                            args = ["--session", session] if session else []
                            child = subprocess.run(
                                [sys.executable, bw.__file__, "--state", str(state),
                                 *args, "--once"],
                                capture_output=True, text=True, timeout=15, check=False,
                            )
                            self.assertEqual(child.returncode, expected, child.stderr)
                            self.assertEqual(child.stderr, "")
                            if expected:
                                self.assertEqual(len(child.stdout.splitlines()), 1)
                                self.assertIn(f"owner_pid={pid}", child.stdout)
                                self.assertIn("owner_session=s-old", child.stdout)
                            else:
                                self.assertEqual(child.stdout, "")
                finally:
                    stdout, stderr = holder.communicate("\n", timeout=15)
                self.assertEqual(holder.returncode, 0, stderr)
                self.assertEqual(stdout, "")

    def test_unrecorded_owner_with_fresh_tick_is_silent_with_session(self) -> None:
        for contents in (None, b"", b"\0"):
            with self.subTest(contents=contents), tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp) / "state.json"
                bw.save_state(state, {"last_check_utc": bw.utc_now()})
                if contents is not None:
                    state.with_suffix(".lock").write_bytes(contents)
                out = io.StringIO()
                self.assertEqual(bw.check_liveness(state, 600, sessions=("s-new",), out=out), 0)
                self.assertEqual(out.getvalue(), "")

    def test_huge_posix_pid_is_not_alive(self) -> None:
        with mock.patch.object(bw.sys, "platform", "linux"):
            self.assertFalse(bw.process_is_alive(10 ** 100))

    def test_clean_exit_retains_freshness_and_session_liveness_checks(self) -> None:
        script = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import board_watch as bw

mode = sys.argv[3]
comments = [{"id": 1, "created_at": bw.utc_now(), "body": "new post"}] if mode == "post" else []
raise SystemExit(bw.run_watcher(
    repo="owner/repo", issue=1, state_path=Path(sys.argv[2]),
    ignore_prefixes=(), ignore_sessions=("s-cafe1234",),
    interval=60, max_seconds=0, once=mode == "once", seed_id=0,
    fetcher=lambda *a, **kw: bw.FetchResult(200, None, comments),
    token_provider=lambda: "tok",
))
"""
        for mode, expected in (("once", 0), ("window", 0), ("post", 1)):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp) / "state.json"
                child = subprocess.run(
                    [sys.executable, "-c", script, str(Path(bw.__file__).parent), str(state), mode],
                    capture_output=True, text=True, timeout=15, check=False,
                )
                self.assertEqual(child.returncode, expected, child.stderr)
                self.assertEqual(
                    bw.read_lock_owner(state.with_suffix(".lock")),
                    {"pid": None, "session_tag": "s-cafe1234"},
                )
                for args in ([], ["--session", "s-cafe1234"]):
                    with contextlib.redirect_stdout(io.StringIO()) as out:
                        self.assertEqual(
                            bw.main(["--check-liveness", "--state", str(state), *args]), 0,
                        )
                    self.assertEqual(out.getvalue(), "")
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(
                        bw.main([
                            "--check-liveness", "--state", str(state), "--session", "s-deadbeef",
                        ]), 1,
                    )
                self.assertIn("session mismatch", out.getvalue())
                bw.save_state(state, {"last_check_utc": "2000-01-01T00:00:00Z"})
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(bw.main(["--check-liveness", "--state", str(state)]), 1)
                self.assertIn("STALE board_watch: last_check_utc=", out.getvalue())

    def test_abruptly_exited_owner_is_detected_and_lock_reclaimed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            bw.save_state(state, {"last_check_utc": bw.utc_now()})
            lock = state.with_suffix(".lock")
            script = (
                "import os, sys; from pathlib import Path; "
                "sys.path.insert(0, sys.argv[1]); import board_watch as bw; "
                "cm = bw.exclusive_file_lock(Path(sys.argv[2])); "
                "handle = cm.__enter__(); bw.write_lock_owner(handle, 's-deadbeef'); "
                "print(os.getpid(), flush=True); os._exit(0)"
            )
            child = subprocess.run(
                [sys.executable, "-c", script, str(Path(bw.__file__).parent), str(lock)],
                capture_output=True, text=True, timeout=15, check=True,
            )
            pid = int(child.stdout.strip())
            self.assertFalse(bw.process_is_alive(pid))
            before = lock.read_bytes()
            out = io.StringIO()
            self.assertEqual(bw.check_liveness(state, 600, out=out), 1)
            self.assertIn("PID dead", out.getvalue())
            self.assertIn(f"owner_pid={pid}", out.getvalue())
            self.assertIn("owner_session=s-deadbeef", out.getvalue())
            self.assertEqual(lock.read_bytes(), before)

            self.assertEqual(_poll(state, [], ignore_sessions=("s-cafe1234",)), (0, ""))
            self.assertEqual(
                bw.read_lock_owner(lock), {"pid": None, "session_tag": "s-cafe1234"},
            )
            out = io.StringIO()
            self.assertEqual(
                bw.check_liveness(
                    state, 600, sessions=("s-cafe1234",), out=out,
                    now=bw.datetime(2026, 12, 5, 14, tzinfo=bw.UTC),
                ), 0,
            )
            self.assertEqual(out.getvalue(), "")

    def test_unlocked_legacy_lock_files_are_reusable(self) -> None:
        for contents in (b"", b"\0", b"orphaned legacy PID"):
            with self.subTest(contents=contents), tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp) / "state.json"
                state.with_suffix(".lock").write_bytes(contents)
                self.assertEqual(_poll(state, []), (0, ""))
                self.assertIsNone(bw.read_lock_owner(state.with_suffix(".lock"))["pid"])

    def test_watchdog_distinguishes_legacy_from_malformed_owner_records(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            bw.save_state(state, {"last_check_utc": bw.utc_now()})
            lock = state.with_suffix(".lock")
            for payload in (None, b"", b"\0", b'\0{"pid":', b"\0{}", b"\0\xff",
                            b'\0{"pid": null}'):
                with self.subTest(payload=payload):
                    if payload is not None:
                        lock.write_bytes(payload)
                    missing_owner = payload in (None, b"", b"\0")
                    out = io.StringIO()
                    rc = bw.check_liveness(state, 600, sessions=("s-cafe1234",), out=out)
                    self.assertEqual(rc, 0 if missing_owner else 1)
                    self.assertEqual(out.getvalue(), "" if missing_owner else
                                     "STALE board_watch: ownership unreadable (OSError)\n")

    def test_watchdog_retries_partial_owner_and_checks_completed_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            bw.save_state(state, {"last_check_utc": bw.utc_now()})
            lock = state.with_suffix(".lock")
            for tag, expected in (("s-new", 0), ("s-old", 1)):
                with self.subTest(tag=tag):
                    lock.write_bytes(b'\0{"pid":')
                    with bw.exclusive_file_lock(lock) as handle:
                        def finish_write(_seconds):
                            bw.write_lock_owner(handle, tag)

                        out = io.StringIO()
                        with mock.patch.object(bw.time, "sleep", side_effect=finish_write):
                            self.assertEqual(
                                bw.check_liveness(state, 600, sessions=("s-new",), out=out),
                                expected,
                            )
                        if expected:
                            self.assertIn("watcher session mismatch", out.getvalue())
                        else:
                            self.assertEqual(out.getvalue(), "")

    def test_live_os_lock_is_not_stolen_even_with_dead_owner_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            with bw.exclusive_file_lock(state.with_suffix(".lock")) as handle:
                with mock.patch.object(bw.os, "getpid", return_value=-1):
                    bw.write_lock_owner(handle, "s-deadbeef")
                self.assertEqual(_poll(state, []), (0, ""))
                self.assertFalse(state.exists())

    def test_liveness_session_checks_actual_owner_not_mutable_state_tag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            bw.save_state(state, {"last_check_utc": bw.utc_now(), "session_tag": "s-cafe1234"})
            with bw.exclusive_file_lock(state.with_suffix(".lock")) as handle:
                bw.write_lock_owner(handle, "s-deadbeef")
                for args, expected in (
                    ([], 0),
                    (["--session", "DEADBEEF"], 0),
                    (["--session", "s-cafe1234"], 1),
                ):
                    with self.subTest(args=args), contextlib.redirect_stdout(io.StringIO()) as out:
                        self.assertEqual(
                            bw.main(["--check-liveness", "--state", str(state), *args]), expected,
                        )
                    if expected:
                        self.assertIn("session mismatch", out.getvalue())
                        self.assertIn(f"owner_pid={os.getpid()}", out.getvalue())
                        self.assertIn("owner_session=s-deadbeef", out.getvalue())
                    else:
                        self.assertEqual(out.getvalue(), "")

    def test_non_contention_lock_errors_are_not_silent_duplicates(self) -> None:
        locker = bw.msvcrt if sys.platform == "win32" else bw.fcntl
        method = "locking" if sys.platform == "win32" else "flock"
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(locker, method, side_effect=OSError(errno.EIO, "private detail")):
                rc, output = _poll(Path(tmp) / "state.json", [])
            self.assertEqual(rc, 2)
            self.assertIn("ERROR board_watch lock:", output)
            self.assertNotIn("private detail", output)

    def test_startup_owner_write_failure_reports_error_before_polling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            with (
                mock.patch.object(
                    bw, "write_lock_owner", side_effect=OSError(errno.ENOSPC, "private detail"),
                ),
                mock.patch.object(bw, "resolve_gh_token") as token,
                mock.patch.object(bw, "fetch_comments_http") as fetch,
                contextlib.redirect_stdout(io.StringIO()) as out,
            ):
                self.assertEqual(bw.main(["--state", str(state), "--once"]), 2)
            self.assertEqual(out.getvalue(),
                             f"ERROR board_watch ownership write: OSError errno={errno.ENOSPC}\n")
            token.assert_not_called()
            fetch.assert_not_called()
            self.assertFalse(state.exists())
            self.assertEqual(_poll(state, []), (0, ""))

    def test_cleanup_failure_reports_error_and_preserves_poll_exit(self) -> None:
        write = bw.write_lock_owner

        def fail_cleanup(handle, session, *, clean_exit=False):
            if clean_exit:
                raise OSError(errno.ENOSPC, "private detail")
            write(handle, session)

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            self.assertEqual(_poll(state, []), (0, ""))
            with mock.patch.object(bw, "write_lock_owner", side_effect=fail_cleanup):
                rc, output = _poll(
                    state, [{"id": 1, "created_at": "2026-12-05T14:00:00Z", "body": "new post"}],
                )
            self.assertEqual(rc, 1)
            self.assertEqual(output.splitlines(), [
                "BOARD 1 2026-12-05T14:00:00Z new post",
                f"ERROR board_watch ownership cleanup: OSError errno={errno.ENOSPC}",
            ])
            self.assertEqual(_poll(state, []), (0, ""))

    def test_token_failure_is_sanitized_and_releases_lock(self) -> None:
        for error_type in (FileNotFoundError, RuntimeError):
            with self.subTest(error_type=error_type), tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp) / "state.json"
                with (
                    mock.patch.object(
                        bw, "resolve_gh_token",
                        side_effect=error_type("command stderr for account private-user"),
                    ),
                    mock.patch.object(bw, "fetch_comments_http") as fetch,
                    contextlib.redirect_stdout(io.StringIO()) as out,
                    contextlib.redirect_stderr(io.StringIO()) as err,
                ):
                    self.assertEqual(
                        bw.main(["--state", str(state), "--session", "s-cafe1234", "--once"]), 2,
                    )
                self.assertEqual(out.getvalue(), f"ERROR board_watch token: {error_type.__name__}\n")
                self.assertEqual(err.getvalue(), "")
                fetch.assert_not_called()
                lock = state.with_suffix(".lock")
                self.assertEqual(
                    bw.read_lock_owner(lock), {"pid": None, "session_tag": "s-cafe1234"},
                )
                with bw.exclusive_file_lock(lock):
                    pass


class BoardWatchTests(unittest.TestCase):
    def test_first_run_seeds_silently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            out = io.StringIO()

            def fake_fetch(*_args, **_kwargs) -> bw.FetchResult:
                return bw.FetchResult(
                    status=200,
                    etag='"e1"',
                    comments=[
                        {"id": 10, "created_at": "2026-12-05T13:00:00Z", "body": "[knav @ copilot] old"},
                        {"id": 11, "created_at": "2026-12-05T13:10:00Z", "body": "[wc @ copilot] newest"},
                    ],
                )

            rc = bw.run_watcher(
                repo="johnshew/life",
                issue=426,
                state_path=state_path,
                ignore_prefixes=bw.DEFAULT_IGNORE_PREFIXES,
                interval=60,
                max_seconds=60,
                once=True,
                seed_id=None,
                fetcher=fake_fetch,
                token_provider=lambda: "tok",
                now_fn=lambda: "2026-12-05T13:15:00Z",
                out=out,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue(), "")
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["last_comment_id"], 11)
            self.assertEqual(saved["since"], "2026-12-05T13:10:00Z")

    def test_304_not_modified_is_silent_zero_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            bw.save_state(
                state_path,
                {"last_comment_id": 11, "since": "2026-12-05T13:10:00Z", "etag": '"e1"'},
            )
            out = io.StringIO()
            seen_etags: list[str | None] = []

            def fake_fetch(*_args, **kwargs) -> bw.FetchResult:
                seen_etags.append(kwargs.get("etag"))
                return bw.FetchResult(status=304, etag='"e1"', comments=[])

            rc = bw.run_watcher(
                repo="johnshew/life",
                issue=426,
                state_path=state_path,
                ignore_prefixes=bw.DEFAULT_IGNORE_PREFIXES,
                interval=60,
                max_seconds=60,
                once=True,
                seed_id=None,
                fetcher=fake_fetch,
                token_provider=lambda: "tok",
                now_fn=lambda: "2026-12-05T13:20:00Z",
                out=out,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(seen_etags, ['"e1"'])

    def test_self_authored_comment_advances_watermark_silently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            bw.save_state(
                state_path,
                {"last_comment_id": 11, "since": "2026-12-05T13:10:00Z", "etag": '"e1"'},
            )
            out = io.StringIO()

            def fake_fetch(*_args, **_kwargs) -> bw.FetchResult:
                return bw.FetchResult(
                    status=200,
                    etag='"e2"',
                    comments=[
                        {
                            "id": 12,
                            "created_at": "2026-12-05T13:12:00Z",
                            "body": "[cos-coord @ copilot | host-6710b81e] ASK cos-4: test\nline2",
                        }
                    ],
                )

            rc = bw.run_watcher(
                repo="johnshew/life",
                issue=426,
                state_path=state_path,
                ignore_prefixes=bw.build_ignore_prefixes(None, ["cos-coord"]),
                interval=60,
                max_seconds=60,
                once=True,
                seed_id=None,
                fetcher=fake_fetch,
                token_provider=lambda: "tok",
                now_fn=lambda: "2026-12-05T13:20:00Z",
                out=out,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue(), "")
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["last_comment_id"], 12)
            self.assertIsNone(saved["etag"])

    def test_external_comment_wakes_with_exit_1_and_sanitizes_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            bw.save_state(
                state_path,
                {"last_comment_id": 12, "since": "2026-12-05T13:12:00Z", "etag": None},
            )
            out = io.StringIO()

            def fake_fetch(*_args, **_kwargs) -> bw.FetchResult:
                return bw.FetchResult(
                    status=200,
                    etag='"e3"',
                    comments=[
                        {
                            "id": 13,
                            "created_at": "2026-12-05T13:14:00Z",
                            "body": "[knav-coord @ copilot] ANSWER cos-4 from C:\\secret\\path\nbody line",
                        }
                    ],
                )

            rc = bw.run_watcher(
                repo="johnshew/life",
                issue=426,
                state_path=state_path,
                ignore_prefixes=bw.DEFAULT_IGNORE_PREFIXES,
                interval=60,
                max_seconds=60,
                once=True,
                seed_id=None,
                fetcher=fake_fetch,
                token_provider=lambda: "tok",
                now_fn=lambda: "2026-12-05T13:20:00Z",
                out=out,
            )
            self.assertEqual(rc, 1)
            line = out.getvalue().strip()
            self.assertIn("BOARD 13 2026-12-05T13:14:00Z", line)
            self.assertIn("[path]", line)
            self.assertNotIn("C:\\secret\\path", line)
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["last_comment_id"], 13)

    def test_duplicate_lock_exits_silently_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            lock_path = state_path.with_suffix(".lock")
            out = io.StringIO()
            called = False

            def fake_fetch(*_args, **_kwargs) -> bw.FetchResult:
                nonlocal called
                called = True
                return bw.FetchResult(status=304, etag=None, comments=[])

            with bw.exclusive_file_lock(lock_path):
                rc = bw.run_watcher(
                    repo="johnshew/life",
                    issue=426,
                    state_path=state_path,
                    ignore_prefixes=bw.DEFAULT_IGNORE_PREFIXES,
                    interval=60,
                    max_seconds=60,
                    once=True,
                    seed_id=None,
                    fetcher=fake_fetch,
                    token_provider=lambda: "tok",
                    out=out,
                )
            self.assertEqual(rc, 0)
            self.assertFalse(called)
            self.assertEqual(out.getvalue(), "")

    def test_three_consecutive_errors_exit_2_without_advancing_watermark(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            bw.save_state(
                state_path,
                {"last_comment_id": 13, "since": "2026-12-05T13:14:00Z", "etag": '"e3"'},
            )
            out = io.StringIO()
            now_t = [0.0]

            def fake_clock() -> float:
                return now_t[0]

            def fake_sleep(sec: float) -> None:
                now_t[0] += sec

            def failing_fetch(*_args, **_kwargs) -> bw.FetchResult:
                raise RuntimeError("GitHub HTTP 502")

            rc = bw.run_watcher(
                repo="johnshew/life",
                issue=426,
                state_path=state_path,
                ignore_prefixes=bw.DEFAULT_IGNORE_PREFIXES,
                interval=15,
                max_seconds=120,
                once=False,
                seed_id=None,
                fetcher=failing_fetch,
                token_provider=lambda: "tok",
                sleep_fn=fake_sleep,
                clock_fn=fake_clock,
                out=out,
            )
            self.assertEqual(rc, 2)
            self.assertIn("ERROR board_watch johnshew/life#426: GitHub HTTP 502", out.getvalue())
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["last_comment_id"], 13)

    def test_default_issue_is_426(self) -> None:
        self.assertEqual(bw.DEFAULT_ISSUE, 426)
        self.assertEqual(bw.parse_args([]).issue, 426)


def _poll(state_path: Path, comments: list[dict], *, etag: str = '"e"', **kw) -> tuple[int, str]:
    out = io.StringIO()
    rc = bw.run_watcher(
        repo="johnshew/life",
        issue=426,
        state_path=state_path,
        ignore_prefixes=kw.pop("ignore_prefixes", bw.DEFAULT_IGNORE_PREFIXES),
        interval=60,
        max_seconds=60,
        once=True,
        seed_id=None,
        fetcher=lambda *_a, **_k: bw.FetchResult(status=200, etag=etag, comments=comments),
        token_provider=lambda: "tok",
        now_fn=lambda: "2026-12-05T14:00:00Z",
        out=out,
        **kw,
    )
    return rc, out.getvalue()


def _c(cid: int, body: str, created: str = "2026-12-05T13:00:00Z", updated: str | None = None) -> dict:
    return {"id": cid, "created_at": created, "updated_at": updated or created, "body": body}


class EditAndFilterTests(unittest.TestCase):
    def test_save_state_oserror_is_sanitized_for_quiet_and_post_polls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "private-state.json"
            contents = b'{"last_comment_id": 10, "since": "2026-12-05T12:00:00Z"}'
            for comments in ([], [_c(11, "[knav @ copilot] STATUS: new")]):
                with self.subTest(comments=comments):
                    path.write_bytes(contents)
                    err = io.StringIO()
                    with (
                        mock.patch.object(
                            bw, "save_state",
                            side_effect=OSError(errno.EIO, "private-marker", str(path)),
                        ),
                        contextlib.redirect_stderr(err),
                    ):
                        rc, out = _poll(path, comments)
                    self.assertEqual(rc, 2)
                    self.assertEqual(
                        out.splitlines()[-1], "ERROR board_watch johnshew/life#426: OSError",
                    )
                    self.assertNotIn(str(path), out)
                    self.assertNotIn("private-marker", out)
                    self.assertEqual(err.getvalue(), "")
                    self.assertEqual(path.read_bytes(), contents)

    def test_seeded_empty_state_always_gets_since_and_drops_etag(self) -> None:
        for comments in (
            [],
            [{"id": 5, "created_at": "2026-12-05T10:00:00Z",
              "updated_at": "2026-12-05T10:00:00Z", "body": "[x @ y] STATUS: old"}],
        ):
            posts, state = bw.evaluate_poll(
                bw.FetchResult(status=200, etag='"page1"', comments=comments),
                {},
                ignore_prefixes=("[cos ",),
                now_iso="2026-12-05T12:00:00Z",
                seed_id=5,
            )
            self.assertEqual(posts, [])
            self.assertTrue(state.get("since"))
            self.assertIsNone(state.get("etag"))

    def test_last_non_304_written_only_when_content_returned(self) -> None:
        base = {"last_comment_id": 5, "since": "2026-12-05T10:00:00Z", "etag": '"e"'}
        _, st = bw.evaluate_poll(
            bw.FetchResult(status=304, etag='"e"', comments=[]), base,
            ignore_prefixes=(), now_iso="2026-12-05T12:00:00Z",
        )
        self.assertEqual(st["last_check_utc"], "2026-12-05T12:00:00Z")
        self.assertNotIn("last_non_304_utc", st)
        _, st = bw.evaluate_poll(
            bw.FetchResult(status=200, etag='"f"', comments=[]), base,
            ignore_prefixes=(), now_iso="2026-12-05T12:01:00Z",
        )
        self.assertEqual(st["last_non_304_utc"], "2026-12-05T12:01:00Z")

    def test_check_liveness_fresh_stale_and_missing(self) -> None:
        from datetime import UTC, datetime
        now = datetime(2026, 12, 5, 12, 10, 0, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            out = io.StringIO()
            self.assertEqual(bw.check_liveness(path, 600, now=now, out=out), 1)
            self.assertIn("STALE", out.getvalue())
            path.write_text(json.dumps({"last_check_utc": "2026-12-05T12:05:00Z"}), encoding="utf-8")
            out = io.StringIO()
            self.assertEqual(bw.check_liveness(path, 600, now=now, out=out), 0)
            self.assertEqual(out.getvalue(), "")
            path.write_text(json.dumps({"last_check_utc": "2026-12-05T11:00:00Z"}), encoding="utf-8")
            out = io.StringIO()
            self.assertEqual(bw.check_liveness(path, 600, now=now, out=out), 1)
            self.assertIn("age=4200s", out.getvalue())
            self.assertIn("last_non_304_utc=never", out.getvalue())

    def test_check_liveness_reasons_are_distinct_and_never_writes(self) -> None:
        from datetime import UTC, datetime
        now = datetime(2026, 12, 5, 12, 10, 0, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            out = io.StringIO()
            self.assertEqual(bw.check_liveness(path, 600, now=now, out=out), 1)
            self.assertIn("state missing", out.getvalue())
            self.assertFalse(path.exists())
            path.write_text("{not json", encoding="utf-8")
            out = io.StringIO()
            self.assertEqual(bw.check_liveness(path, 600, now=now, out=out), 1)
            self.assertIn("state unreadable", out.getvalue())
            self.assertEqual(path.read_text(encoding="utf-8"), "{not json")

    def test_check_liveness_sleeps_first_and_never_locks_or_fetches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            bw.save_state(path, {"last_check_utc": bw.utc_now()})
            order: list[str] = []
            with mock.patch.object(bw.time, "sleep", lambda s: order.append(f"sleep {s}")),                 mock.patch.object(bw, "exclusive_file_lock", side_effect=AssertionError("lock")),                 mock.patch.object(bw, "fetch_comments_http", side_effect=AssertionError("fetch")),                 mock.patch.object(bw, "resolve_gh_token", side_effect=AssertionError("token")):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = bw.main(["--check-liveness", "--state", str(path), "--sleep", "7"])
            self.assertEqual((rc, out.getvalue(), order), (0, "", ["sleep 7"]))
            self.assertFalse(path.with_suffix(".lock").exists())

    def test_existing_unreadable_state_is_preserved_and_not_seeded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            for contents in (b"\xff\xfe\x00", b"", b"not JSON", b"[]"):
                with self.subTest(contents=contents):
                    path.write_bytes(contents)
                    with contextlib.redirect_stdout(io.StringIO()) as out:
                        self.assertEqual(bw.main(["--check-liveness", "--state", str(path)]), 1)
                    self.assertEqual(out.getvalue(), "STALE board_watch: state unreadable\n")
                    with (
                        mock.patch.object(bw, "resolve_gh_token") as token,
                        mock.patch.object(bw, "fetch_comments_http") as fetch,
                        contextlib.redirect_stdout(io.StringIO()) as out,
                    ):
                        self.assertEqual(bw.main(["--state", str(path), "--once"]), 2)
                    self.assertEqual(out.getvalue(), "ERROR board_watch: state unreadable\n")
                    token.assert_not_called()
                    fetch.assert_not_called()
                    self.assertEqual(path.read_bytes(), contents)

    def test_edit_of_old_comment_reported_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "state.json"
            bw.save_state(
                sp,
                {
                    "last_comment_id": 12,
                    "since": "2026-12-05T13:10:00Z",
                    "etag": None,
                    "seen_updates": {"10": "2026-12-05T13:00:00Z"},
                },
            )
            edited = [_c(10, "[wc @ copilot] changed", updated="2026-12-05T13:30:00Z")]
            rc, out = _poll(sp, edited)
            self.assertEqual(rc, 1)
            self.assertEqual(out.strip(), "EDIT 10 2026-12-05T13:30:00Z [wc @ copilot] changed")
            saved = json.loads(sp.read_text(encoding="utf-8"))
            self.assertEqual(saved["since"], "2026-12-05T13:30:00Z")
            self.assertEqual(saved["seen_updates"]["10"], "2026-12-05T13:30:00Z")
            rc2, out2 = _poll(sp, edited)
            self.assertEqual((rc2, out2), (0, ""))

    def test_legacy_state_does_not_replay_old_comments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "state.json"
            bw.save_state(
                sp,
                {
                    "last_comment_id": 12,
                    "since": "2026-12-05T13:10:00Z",
                    "etag": '"e1"',
                    "last_check_utc": "2026-12-05T13:11:00Z",
                },
            )
            # since= is inclusive on updated_at, so the watermark comment returns again.
            same = [_c(11, "[wc @ copilot] a", updated="2026-12-05T13:10:00Z"), _c(12, "[wc @ x] b")]
            rc, out = _poll(sp, same)
            self.assertEqual((rc, out), (0, ""))
            # A strictly newer updated_at is an edit.
            rc, out = _poll(sp, [_c(11, "[wc @ copilot] a2", updated="2026-12-05T13:20:00Z")])
            self.assertEqual(rc, 1)
            self.assertTrue(out.startswith("EDIT 11 2026-12-05T13:20:00Z"))

    def test_self_authored_edit_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "state.json"
            bw.save_state(
                sp,
                {
                    "last_comment_id": 12,
                    "since": "2026-12-05T13:10:00Z",
                    "seen_updates": {"10": "2026-12-05T13:00:00Z"},
                },
            )
            rc, out = _poll(
                sp,
                [_c(10, "[cos @ copilot] mine", updated="2026-12-05T13:30:00Z")],
                ignore_prefixes=bw.build_ignore_prefixes(None, ["cos"]),
            )
            self.assertEqual((rc, out), (0, ""))
            saved = json.loads(sp.read_text(encoding="utf-8"))
            self.assertEqual(saved["since"], "2026-12-05T13:30:00Z")

    def test_only_to_skips_state_edits_but_not_new_state_or_other_edits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "state.json"
            seeded = {
                "last_comment_id": 12,
                "since": "2026-12-05T13:10:00Z",
                "etag": None,
                "seen_updates": {"10": "2026-12-05T13:00:00Z", "11": "2026-12-05T13:00:00Z"},
            }
            state_edit = _c(10, "[a @ b | h | s-1] STATE (role: a; updated now): busy", updated="2026-12-05T13:30:00Z")
            bw.save_state(sp, dict(seeded))
            rc, out = _poll(sp, [state_edit], only_to=("wc",))
            self.assertEqual((rc, out), (0, ""))
            saved = json.loads(sp.read_text(encoding="utf-8"))
            self.assertEqual(saved["seen_updates"]["10"], "2026-12-05T13:30:00Z")
            # Without --only-to the same edit is still reported.
            bw.save_state(sp, dict(seeded))
            rc, out = _poll(sp, [state_edit])
            self.assertEqual(rc, 1)
            self.assertTrue(out.startswith("EDIT 10 "))
            # A new STATE post and an edited non-STATE post still wake.
            bw.save_state(sp, dict(seeded))
            rc, out = _poll(
                sp,
                [
                    _c(11, "[a @ b] STATUS a-2 (TO: wc): changed", updated="2026-12-05T13:31:00Z"),
                    _c(13, "[a @ b | h | s-1] STATE (role: a): joined"),
                ],
                only_to=("wc",),
            )
            self.assertEqual(rc, 1)
            self.assertIn("EDIT 11 ", out)
            self.assertIn("BOARD 13 ", out)

    def test_only_to_routes_on_headers_longer_than_the_display_limit(self) -> None:
        refs = ", ".join(f"knav-graph-{n}" for n in range(40, 60))
        header = (
            "[knav-coord @ copilot | host-1db83383 | s-eb3c4738] STATUS knav-coord-102 "
            f"(TO: knav-graph@host-1db83383; CC: life, cos; RE: {refs}): built"
        )
        self.assertGreater(header.index("):"), 200)
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "state.json"
            seeded = {"last_comment_id": 12, "since": "2026-12-05T13:10:00Z", "etag": None}
            bw.save_state(sp, dict(seeded))
            rc, out = _poll(sp, [_c(13, header)], only_to=("wc",))
            self.assertEqual((rc, out), (0, ""))
            bw.save_state(sp, dict(seeded))
            rc, out = _poll(sp, [_c(13, header)], only_to=("knav-graph",))
            self.assertEqual(rc, 1)
            self.assertEqual(len(out.strip().split(" ", 3)[3]), 200)

    def test_seen_updates_is_bounded(self) -> None:
        seen = {str(i): f"2026-12-05T13:{i % 60:02d}:00Z" for i in range(1, 400)}
        self.assertEqual(len(bw._prune_seen(seen)), bw.MAX_SEEN_UPDATES)

    def test_role_prefixes(self) -> None:
        self.assertEqual(bw.build_ignore_prefixes(None, None), ())
        self.assertFalse(bw.is_ignored("[cos @ copilot | host-1] ASK cos-1", bw.build_ignore_prefixes(None, None)))
        self.assertEqual(bw.build_ignore_prefixes(["[x "], None), ("[x ",))
        prefixes = bw.build_ignore_prefixes(None, ["wc"])
        self.assertEqual(prefixes, ("[wc ", "[wc @"))
        self.assertTrue(bw.is_ignored("`[WC @ copilot] hi", prefixes))
        self.assertTrue(bw.is_ignored("[wc-2 @ x]", bw.build_ignore_prefixes(None, ["wc-2"])))
        self.assertFalse(bw.is_ignored("[wcx @ x]", prefixes))

    def test_only_to_filter(self) -> None:
        f = bw.passes_addressee_filter
        names = ("wc",)
        self.assertTrue(f("[a @ b] POST (TO: ALL) x", names))
        self.assertTrue(f("[a @ b] POST (TO: `WC`) x", names))
        self.assertTrue(f("[a @ b] POST (TO: knav and wc) x", names))
        self.assertTrue(f("[a @ b] POST (TO: knav; wc) x", names))
        self.assertFalse(f("[a @ b] ASK (TO: knav) x", names))
        self.assertTrue(f("[a @ b] no addressee here", names))
        self.assertFalse(f("[a @ b] POST (TO: knav) x", names))
        self.assertFalse(f("[a @ b] POST (TO: knav, cos/life) x", names))
        self.assertTrue(f("[a @ b] POST (TO: knav) x", ()))
        self.assertTrue(f("[a @ b] ASK (TO: unknown-role) x", ()))

    def test_only_to_ask_routing(self) -> None:
        target = "johnshew-notes@host-bce24f2e"
        for routing, wakes in (
            (" (TO: life@host-bce24f2e)", False),
            (f" (TO: {target})", True),
            (f" (TO: life@host-bce24f2e; CC: {target})", True),
            (f" (TO: life@host-bce24f2e; FYI: {target})", True),
            (" (TO: johnshew-notes@host-other)", False),
            (" (TO: ALL)", True),
            ("", True),
        ):
            with self.subTest(routing=routing), tempfile.TemporaryDirectory() as tmp:
                sp = Path(tmp) / "state.json"
                bw.save_state(sp, {"last_comment_id": 12, "since": "2026-12-05T13:10:00Z"})
                rc, out = _poll(
                    sp,
                    [_c(13, f"[a @ b] ASK a-1{routing}: please review",
                        created="2026-12-05T13:15:00Z")],
                    only_to=(target,),
                )
                if wakes:
                    self.assertEqual(rc, 1)
                    self.assertTrue(out.startswith("BOARD 13 "))
                else:
                    self.assertEqual((rc, out), (0, ""))
                saved = json.loads(sp.read_text(encoding="utf-8"))
                self.assertEqual(saved["last_comment_id"], 13)
                self.assertEqual(saved["since"], "2026-12-05T13:15:00Z")

    def test_only_to_host_qualified_and_cc_fyi(self) -> None:
        f = bw.passes_addressee_filter
        # Bare --only-to matches both bare and host-qualified addressees.
        self.assertTrue(f("[a @ b] STATUS a-1 (TO: knav-coord): x", ("knav-coord",)))
        self.assertTrue(f("[a @ b] STATUS a-1 (TO: knav-coord@host-8bd8d5c6): x", ("knav-coord",)))
        self.assertTrue(f("[a @ b] STATUS a-1 (TO: cos; CC: knav-coord): x", ("knav-coord",)))
        self.assertTrue(f("[a @ b] STATUS a-1 (TO: cos; CC: knav-coord@host-8bd8d5c6): x", ("knav-coord",)))
        self.assertTrue(f("[a @ b] STATUS a-1 (TO: cos; FYI: knav-coord): x", ("knav-coord",)))
        self.assertTrue(f("[a @ b] STATUS a-1 (TO: cos; FYI: knav-coord@host-8bd8d5c6): x", ("knav-coord",)))
        self.assertFalse(f("[a @ b] STATUS a-1 (TO: cos@host-1db83383): x", ("knav-coord",)))

        # Host-qualified --only-to matches its own host and bare <role>, not other hosts.
        hq = ("knav-coord@host-8bd8d5c6",)
        self.assertTrue(f("[a @ b] STATUS a-1 (TO: knav-coord@host-8bd8d5c6): x", hq))
        self.assertTrue(f("[a @ b] STATUS a-1 (TO: knav-coord@HOST-8BD8D5C6): x", hq))
        self.assertTrue(f("[a @ b] STATUS a-1 (TO: knav-coord): x", hq))
        self.assertTrue(f("[a @ b] STATUS a-1 (TO: ALL): x", hq))
        self.assertTrue(f("[a @ b] STATUS a-1 (TO: cos; CC: knav-coord@host-8bd8d5c6): x", hq))
        self.assertTrue(f("[a @ b] STATUS a-1 (TO: cos; FYI: knav-coord@host-8bd8d5c6): x", hq))
        self.assertFalse(f("[a @ b] STATUS a-1 (TO: knav-coord@host-1db83383): x", hq))
        self.assertFalse(f("[a @ b] STATUS a-1 (TO: cos@host-8bd8d5c6): x", hq))

    def test_only_to_role_matches_host_names_without_prefix_matches(self) -> None:
        target = ("knav-coord",)
        for address in ("knav-coord@host-1db83383", "KNAV-COORD@HOST-OTHER"):
            for routing in (f"TO: {address}", f"TO: cos; CC: {address}"):
                with self.subTest(routing=routing):
                    self.assertTrue(
                        bw.passes_addressee_filter(f"[a @ b] STATUS a-1 ({routing}): x", target)
                    )
        for address in ("knav-coord-other", "knav@host-1db83383"):
            with self.subTest(address=address):
                self.assertFalse(
                    bw.passes_addressee_filter(f"[a @ b] STATUS a-1 (TO: {address}): x", target)
                )

    def test_only_to_explicit_host_preserves_bare_role_and_all(self) -> None:
        for target in ("knav-coord@host-1db83383", "knav-coord@host-other"):
            for address in (target.upper(), "knav-coord", "ALL"):
                with self.subTest(target=target, address=address):
                    self.assertTrue(
                        bw.passes_addressee_filter(
                            f"[a @ b] STATUS a-1 (TO: {address}): x", (target,)
                        )
                    )
        self.assertFalse(
            bw.passes_addressee_filter(
                "[a @ b] STATUS a-1 (TO: knav-coord@host-other): x",
                ("knav-coord@host-1db83383",),
            )
        )

    def test_only_to_ignores_summary_lookalikes(self) -> None:
        f = bw.passes_addressee_filter
        target = ("knav-coord",)
        hq = ("knav-coord@host-8bd8d5c6",)
        # Summary text containing CC:/FYI:/TO: or parenthesized lookalikes after "): " must not match.
        self.assertFalse(
            f("[a @ b] STATUS a-1 (TO: other): mentions CC: knav-coord or FYI: knav-coord", target)
        )
        self.assertFalse(
            f("[a @ b] STATUS a-1 (TO: other): summary (CC: knav-coord)", target)
        )
        self.assertFalse(
            f("[a @ b] STATUS a-1 (TO: other): summary (FYI: knav-coord@host-8bd8d5c6)", target)
        )
        self.assertFalse(
            f("[a @ b] STATUS a-1 (TO: other): summary (TO: knav-coord)", target)
        )
        self.assertFalse(
            f("[a @ b] STATUS a-1 (TO: other): summary (CC: knav-coord@host-8bd8d5c6)", hq)
        )
        # Unaddressed header whose summary happens to mention "(TO: other)" still wakes.
        self.assertTrue(
            f("[a @ b] STATUS a-1: summary mentions (TO: other)", target)
        )

    def test_only_to_ignores_post_type_and_re_labels(self) -> None:
        f = bw.passes_addressee_filter
        self.assertFalse(f("[a @ b] ASK a-1 (TO: other): please review", ("knav-coord",)))
        self.assertFalse(
            f("[a @ b] STATUS a-1 (TO: other): answered ASK cos-75", ("knav-coord",))
        )
        self.assertFalse(
            f("[a @ b] INFO a-1 (TO: other): follow-up on ASK coach-100", ("knav-coord",))
        )
        # RE: labels must not be treated as TO/CC/FYI recipients.
        self.assertFalse(
            f("[a @ b] ANSWER a-1 (TO: other; RE: cos-75): done", ("cos-75", "cos"))
        )
        self.assertFalse(
            f("[a @ b] ANSWER a-1 (TO: other; RE: coach-100): done", ("coach-100", "coach"))
        )
        self.assertFalse(
            f(
                "[a @ b] ANSWER a-1 (TO: other; RE: cos-75, knav-coord): done",
                ("knav-coord",),
            )
        )

    def test_filtered_post_advances_watermark_silently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "state.json"
            bw.save_state(sp, {"last_comment_id": 12, "since": "2026-12-05T13:10:00Z"})
            rc, out = _poll(
                sp,
                [_c(13, "[k @ c] POST (TO: knav) hi", created="2026-12-05T13:15:00Z")],
                only_to=("wc",),
            )
            self.assertEqual((rc, out), (0, ""))
            saved = json.loads(sp.read_text(encoding="utf-8"))
            self.assertEqual(saved["last_comment_id"], 13)
            self.assertEqual(saved["since"], "2026-12-05T13:15:00Z")
            rc, out = _poll(
                sp,
                [_c(14, "[k @ c] POST (TO: ALL) hi", created="2026-12-05T13:16:00Z")],
                only_to=("wc",),
            )
            self.assertEqual(rc, 1)
            self.assertTrue(out.startswith("BOARD 14 "))

    def test_session_filter_ignores_own_tag_and_wakes_on_same_role_other_session(self) -> None:
        self.assertEqual(bw.normalize_sessions(["AAAA1111", " s-bbbb2222 ", ""]), ("s-aaaa1111", "s-bbbb2222"))
        self.assertTrue(
            bw.is_ignored_session("[cos @ copilot | host-6710b81e | s-aaaa1111] STATUS cos-1", ("s-aaaa1111",))
        )
        self.assertFalse(
            bw.is_ignored_session("[cos @ copilot | host-6710b81e | s-bbbb2222] CLAIM cos-2", ("s-aaaa1111",))
        )
        self.assertFalse(
            bw.is_ignored_session("[cos @ copilot | host-6710b81e] STATUS cos-3", ("s-aaaa1111",))
        )

        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "state.json"
            bw.save_state(sp, {"last_comment_id": 20, "since": "2026-12-05T13:10:00Z"})
            own_sessions = bw.normalize_sessions(["s-aaaa1111"])

            # Own session tag is ignored silently and persists session_tag in state.
            rc, out = _poll(
                sp,
                [_c(21, "[cos @ copilot | host-6710b81e | s-aaaa1111] STATUS cos-10", created="2026-12-05T13:15:00Z")],
                ignore_sessions=own_sessions,
            )
            self.assertEqual((rc, out), (0, ""))
            saved = json.loads(sp.read_text(encoding="utf-8"))
            self.assertEqual(saved["last_comment_id"], 21)
            self.assertEqual(saved["session_tag"], "s-aaaa1111")

            # Same role with a different session tag wakes the watcher.
            rc, out = _poll(
                sp,
                [_c(22, "[cos @ copilot | host-6710b81e | s-bbbb2222] CLAIM cos-11 (TO: ALL)", created="2026-12-05T13:16:00Z")],
                ignore_sessions=own_sessions,
            )
            self.assertEqual(rc, 1)
            self.assertIn("BOARD 22 ", out)
            self.assertIn("s-bbbb2222", out)
            saved = json.loads(sp.read_text(encoding="utf-8"))
            self.assertEqual(saved["last_comment_id"], 22)
            self.assertEqual(saved["session_tag"], "s-aaaa1111")

    def test_combined_role_and_session_warns_and_wakes_on_successor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "state.json"
            bw.save_state(sp, {"last_comment_id": 20, "since": "2026-12-05T13:10:00Z"})

            own_post = _c(
                21,
                "[cos @ copilot | host-6710b81e | s-aaaa1111] STATUS cos-10",
                created="2026-12-05T13:15:00Z",
            )
            successor_post = _c(
                22,
                "[cos @ copilot | host-6710b81e | s-bbbb2222] CLAIM cos-11 (TO: cos)",
                created="2026-12-05T13:16:00Z",
            )
            responses = iter(
                [
                    bw.FetchResult(status=200, etag='"e1"', comments=[own_post]),
                    bw.FetchResult(status=200, etag='"e2"', comments=[successor_post]),
                ]
            )

            with (
                mock.patch.object(bw, "fetch_comments_http", side_effect=lambda *_a, **_k: next(responses)),
                mock.patch.object(bw, "resolve_gh_token", return_value="tok"),
            ):
                out1, err1 = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out1), contextlib.redirect_stderr(err1):
                    rc1 = bw.main(["--state", str(sp), "--role", "cos", "--session", "s-aaaa1111", "--once"])
                self.assertEqual(rc1, 0)
                self.assertEqual(out1.getvalue(), "")
                self.assertIn("WARNING board_watch:", err1.getvalue())
                self.assertIn("--role", err1.getvalue())

                out2, err2 = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
                    rc2 = bw.main(["--state", str(sp), "--role", "cos", "--session", "s-aaaa1111", "--once"])
                self.assertEqual(rc2, 1)
                self.assertIn("BOARD 22 ", out2.getvalue())
                self.assertIn("s-bbbb2222", out2.getvalue())
                self.assertIn("WARNING board_watch:", err2.getvalue())

    def test_rearmed_watcher_without_session_reuses_state_session_tag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "state.json"
            bw.save_state(
                sp,
                {
                    "last_comment_id": 20,
                    "since": "2026-12-05T13:10:00Z",
                    "session_tag": "s-aaaa1111",
                },
            )

            # Re-armed watcher omits --session; own stored s- tag is still ignored.
            rc1, out1 = _poll(
                sp,
                [_c(21, "[cos @ copilot | host-6710b81e | s-aaaa1111] STATUS cos-10", created="2026-12-05T13:15:00Z")],
            )
            self.assertEqual((rc1, out1), (0, ""))
            saved = json.loads(sp.read_text(encoding="utf-8"))
            self.assertEqual(saved["last_comment_id"], 21)
            self.assertEqual(saved["session_tag"], "s-aaaa1111")

            # Successor with different s- tag wakes the re-armed watcher.
            rc2, out2 = _poll(
                sp,
                [_c(22, "[cos @ copilot | host-6710b81e | s-bbbb2222] CLAIM cos-11 (TO: cos)", created="2026-12-05T13:16:00Z")],
            )
            self.assertEqual(rc2, 1)
            self.assertIn("BOARD 22 ", out2)
            self.assertIn("s-bbbb2222", out2)

    def test_print_child_prompts_outputs_create_session_payloads(self) -> None:
        parent_uri = "agent-host-session://parent-123"
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = bw.main(
                [
                    "--print-child-prompts",
                    "--state",
                    ".local/board-watch-state.json",
                    "--session",
                    "s-deadbeef",
                    "--parent",
                    parent_uri,
                    "--only-to",
                    "cos",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(err.getvalue(), "")
        payload = json.loads(out.getvalue())
        self.assertEqual(set(payload.keys()), {"primary", "watchdog", "notes"})

        for key in ("primary", "watchdog"):
            self.assertEqual(payload[key]["relationship"], "currentSession")
            self.assertEqual(payload[key]["model"], load_policy()["copilot"]["watcher"]["models"][0])
            self.assertNotIn("worktree", payload[key])
            self.assertIn(parent_uri, payload[key]["prompt"])

        notes_text = " ".join(payload["notes"])
        self.assertIn("worktree", notes_text)
        self.assertIn("workspace", notes_text)
        self.assertIn("0 running attached shells", notes_text)
        self.assertIn("0 running background task agents", notes_text)

        primary_prompt = payload["primary"]["prompt"]
        self.assertIn("--state .local/board-watch-state.json", primary_prompt)
        self.assertIn("--session s-deadbeef", primary_prompt)
        self.assertIn("--only-to cos", primary_prompt)
        self.assertIn("--interval 60 --max-seconds 1200", primary_prompt)

        watchdog_prompt = payload["watchdog"]["prompt"]
        self.assertIn("--check-liveness", watchdog_prompt)
        self.assertIn("--state .local/board-watch-state.json", watchdog_prompt)
        self.assertIn("--session s-deadbeef", watchdog_prompt)
        self.assertIn("--max-age 2700 --sleep 900", watchdog_prompt)
        self.assertIn("After forwarding a stale line, run the command again", watchdog_prompt)

    def test_print_child_prompts_uses_stored_session_and_rejects_missing_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "state.json"
            bw.save_state(sp, {"session_tag": "s-cafe1234"})
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = bw.main(
                    [
                        "--print-child-prompts",
                        "--state",
                        str(sp),
                        "--parent",
                        "agent-host-session://p1",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(out.getvalue())
            self.assertIn("--session s-cafe1234", payload["primary"]["prompt"])

        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                bw.main(["--print-child-prompts", "--session", "s-deadbeef"])
        self.assertEqual(ctx.exception.code, 2)


class _FakeBusListener:
    def __init__(
        self,
        responses: list[list[dict[str, object]] | BaseException],
        *,
        start_ok: bool = True,
        start_error: BaseException | None = None,
    ) -> None:
        self._responses = list(responses)
        self._start_ok = start_ok
        self._start_error = start_error
        self.started = False
        self.closed = False
        self.wait_calls = 0

    def start(self) -> bool:
        if self._start_error is not None:
            raise self._start_error
        self.started = self._start_ok
        return self._start_ok

    def wait(self, timeout: float) -> list[dict[str, object]]:
        self.wait_calls += 1
        if not self._responses:
            return []
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self) -> None:
        self.closed = True


class BusWakeAndFallbackTests(unittest.TestCase):
    def test_is_bus_configured_and_default_topic(self) -> None:
        self.assertEqual(bw.default_bus_topic("johnshew/life", 426), "board.johnshew.life.426")
        self.assertFalse(bw.is_bus_configured({}))
        self.assertFalse(bw.is_bus_configured({"AGENT_BUS_API_URL": "https://x/api", "AGENT_BUS_TOKEN": "t"}))
        self.assertTrue(
            bw.is_bus_configured(
                {
                    "AGENT_BUS_API_URL": "https://x/api",
                    "AGENT_BUS_TOKEN": "t",
                    "AGENT_BUS_KEY": "k",
                }
            )
        )
        self.assertTrue(
            bw.is_bus_configured(
                {
                    "AGENT_BUS_API_URL": "https://x/api",
                    "AGENT_BUS_TOKEN": "t",
                    "AGENT_BUS_KEY_FILE": "/tmp/key",
                }
            )
        )

    def test_bus_structured_wake_emits_immediately_and_dedups_against_fallback_poll(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "state.json"
            bw.save_state(sp, {"last_comment_id": 100, "since": "2026-12-18T12:00:00Z"})

            sleeps: list[float] = []
            bus = _FakeBusListener(
                [
                    [
                        {
                            "repo": "johnshew/life",
                            "issue": 426,
                            "comment_id": 102,
                            "created_at": "2026-12-18T12:01:00Z",
                            "first_line": "[wc @ copilot | host-aaaaaaaa | s-bbbb2222] HANDOFF (TO: cos): ready",
                            "kind": "BOARD",
                        }
                    ]
                ]
            )
            out = io.StringIO()
            rc = bw.run_watcher(
                repo="johnshew/life",
                issue=426,
                state_path=sp,
                ignore_prefixes=(),
                interval=60,
                max_seconds=300,
                once=False,
                seed_id=None,
                fetcher=lambda *a, **kw: bw.FetchResult(304, '"e1"', []),
                token_provider=lambda: "tok",
                sleep_fn=sleeps.append,
                clock_fn=lambda: 0.0,
                now_fn=lambda: "2026-12-18T12:01:01Z",
                out=out,
                only_to=("cos",),
                ignore_sessions=("s-aaaa1111",),
                bus_listener=bus,
            )
            self.assertEqual(rc, 1)
            self.assertEqual(sleeps, [])
            self.assertTrue(bus.started)
            self.assertTrue(bus.closed)
            self.assertEqual(
                out.getvalue().strip(),
                "BOARD 102 2026-12-18T12:01:00Z [wc @ copilot | host-aaaaaaaa | s-bbbb2222] HANDOFF (TO: cos): ready",
            )

            # Subsequent fallback poll returns BOTH comment 101 (missed by bus) and 102 (already woken via bus).
            # Comment 102 must NOT be emitted twice; comment 101 MUST still be emitted.
            rc2, out2 = _poll(
                sp,
                [
                    _c(101, "[legacy @ copilot] STATUS (TO: cos): missed bus", created="2026-12-18T12:00:30Z"),
                    _c(102, "[wc @ copilot | host-aaaaaaaa | s-bbbb2222] HANDOFF (TO: cos): ready", created="2026-12-18T12:01:00Z"),
                ],
                only_to=("cos",),
                ignore_sessions=("s-aaaa1111",),
            )
            self.assertEqual(rc2, 1)
            self.assertIn("BOARD 101 ", out2)
            self.assertNotIn("BOARD 102 ", out2)

            # Later in-place edit of comment 102 still wakes as EDIT.
            rc3, out3 = _poll(
                sp,
                [
                    _c(
                        102,
                        "[wc @ copilot | host-aaaaaaaa | s-bbbb2222] HANDOFF (TO: cos): updated",
                        created="2026-12-18T12:01:00Z",
                        updated="2026-12-18T12:05:00Z",
                    )
                ],
                only_to=("cos",),
                ignore_sessions=("s-aaaa1111",),
            )
            self.assertEqual(rc3, 1)
            self.assertTrue(out3.startswith("EDIT 102 2026-12-18T12:05:00Z "))

    def test_bus_bare_wake_triggers_immediate_poll_without_sleeping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "state.json"
            bw.save_state(sp, {"last_comment_id": 100, "since": "2026-12-18T12:00:00Z"})

            polls = iter(
                [
                    bw.FetchResult(304, '"e1"', []),
                    bw.FetchResult(
                        200,
                        '"e2"',
                        [_c(101, "[wc @ copilot] STATUS (TO: cos): fast poll", created="2026-12-18T12:00:10Z")],
                    ),
                ]
            )
            sleeps: list[float] = []
            bus = _FakeBusListener([[{"repo": "johnshew/life", "issue": 426}]])
            out = io.StringIO()
            rc = bw.run_watcher(
                repo="johnshew/life",
                issue=426,
                state_path=sp,
                ignore_prefixes=(),
                interval=60,
                max_seconds=300,
                once=False,
                seed_id=None,
                fetcher=lambda *a, **kw: next(polls),
                token_provider=lambda: "tok",
                sleep_fn=sleeps.append,
                clock_fn=lambda: 0.0,
                now_fn=lambda: "2026-12-18T12:00:11Z",
                out=out,
                bus_listener=bus,
            )
            self.assertEqual(rc, 1)
            self.assertEqual(sleeps, [])
            self.assertIn("BOARD 101 ", out.getvalue())

    def test_bus_disconnect_falls_back_seamlessly_to_github_polling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "state.json"
            bw.save_state(sp, {"last_comment_id": 100, "since": "2026-12-18T12:00:00Z"})

            polls = iter(
                [
                    bw.FetchResult(304, '"e1"', []),
                    bw.FetchResult(
                        200,
                        '"e2"',
                        [_c(101, "[wc @ copilot] STATUS (TO: cos): via fallback poll", created="2026-12-18T12:01:00Z")],
                    ),
                ]
            )
            sleeps: list[float] = []
            bus = _FakeBusListener([bw.BusFallbackError("ws disconnected")])
            out = io.StringIO()
            rc = bw.run_watcher(
                repo="johnshew/life",
                issue=426,
                state_path=sp,
                ignore_prefixes=(),
                interval=60,
                max_seconds=300,
                once=False,
                seed_id=None,
                fetcher=lambda *a, **kw: next(polls),
                token_provider=lambda: "tok",
                sleep_fn=sleeps.append,
                clock_fn=lambda: 0.0,
                now_fn=lambda: "2026-12-18T12:01:01Z",
                out=out,
                bus_listener=bus,
            )
            self.assertEqual(rc, 1)
            self.assertEqual(sleeps, [60.0])
            self.assertTrue(bus.closed)
            self.assertIn("BOARD 101 ", out.getvalue())
            self.assertNotIn("ERROR", out.getvalue())

    def test_bus_start_failure_and_unconfigured_bus_fall_back_to_polling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "state.json"
            bw.save_state(sp, {"last_comment_id": 100, "since": "2026-12-18T12:00:00Z"})

            for case, bus in (
                ("start_false", _FakeBusListener([], start_ok=False)),
                ("start_raises", _FakeBusListener([], start_error=RuntimeError("boom"))),
                ("unconfigured", None),
            ):
                with self.subTest(case=case):
                    bw.save_state(sp, {"last_comment_id": 100, "since": "2026-12-18T12:00:00Z"})
                    polls = iter(
                        [
                            bw.FetchResult(304, '"e1"', []),
                            bw.FetchResult(
                                200,
                                '"e2"',
                                [_c(101, "[wc @ copilot] STATUS: polled", created="2026-12-18T12:01:00Z")],
                            ),
                        ]
                    )
                    sleeps: list[float] = []
                    out = io.StringIO()
                    with mock.patch.dict(os.environ, {}, clear=True):
                        rc = bw.run_watcher(
                            repo="johnshew/life",
                            issue=426,
                            state_path=sp,
                            ignore_prefixes=(),
                            interval=60,
                            max_seconds=300,
                            once=False,
                            seed_id=None,
                            fetcher=lambda *a, **kw: next(polls),
                            token_provider=lambda: "tok",
                            sleep_fn=sleeps.append,
                            clock_fn=lambda: 0.0,
                            now_fn=lambda: "2026-12-18T12:01:01Z",
                            out=out,
                            bus_listener=bus,
                            bus_enabled=(bus is None),
                        )
                    self.assertEqual(rc, 1)
                    self.assertEqual(sleeps, [60.0])
                    self.assertIn("BOARD 101 ", out.getvalue())

    def test_delayed_bus_wake_for_already_polled_comment_is_ignored(self) -> None:
        state = {"last_comment_id": 105, "since": "2026-12-18T12:05:00Z"}
        posts, trigger, next_state = bw.evaluate_bus_wake(
            {
                "repo": "johnshew/life",
                "issue": 426,
                "comment_id": 105,
                "created_at": "2026-12-18T12:05:00Z",
                "first_line": "[wc @ copilot] STATUS: already seen",
            },
            state,
            repo="johnshew/life",
            issue=426,
            ignore_prefixes=(),
            now_iso="2026-12-18T12:05:05Z",
        )
        self.assertEqual(posts, [])
        self.assertFalse(trigger)
        self.assertEqual(next_state, state)


if __name__ == "__main__":
    unittest.main()
