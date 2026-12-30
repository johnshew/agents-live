"""Unit tests for tools/board_read.py."""

from __future__ import annotations

import io
import json
import os
import subprocess
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

import board_read as br


def _make_gql_node(
    cid: int,
    *,
    body: str | None = None,
    created_at: str | None = None,
    author: str = "octocat",
) -> dict:
    ts = created_at or (
        datetime(2026, 12, 18, 0, 0, 0, tzinfo=UTC) + timedelta(minutes=cid)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "databaseId": cid,
        "createdAt": ts,
        "updatedAt": ts,
        "body": body if body is not None else f"[cos @ copilot | host-11111111 | s-aaaaaaaa] STATUS cos-{cid} (TO: ALL): Post {cid}",
        "url": f"https://github.com/owner/repo/issues/1#issuecomment-{cid}",
        "author": {"login": author},
    }


def _make_fake_graphql(nodes: list[dict]):
    """Build a fake _graphql_request backed by an ordered list of GraphQL nodes."""
    calls: list[dict] = []

    def fake_graphql(token: str, query: str, variables: dict, *, timeout: int = 20) -> dict:
        calls.append(dict(variables))
        last = int(variables["last"])
        before = variables.get("before")
        if before is None:
            end_idx = len(nodes)
        else:
            # Cursor format: "idx:<index>"
            end_idx = int(str(before).split(":", 1)[1])
        start_idx = max(0, end_idx - last)
        page_nodes = nodes[start_idx:end_idx]
        return {
            "data": {
                "repository": {
                    "issue": {
                        "comments": {
                            "pageInfo": {
                                "hasPreviousPage": start_idx > 0,
                                "startCursor": f"idx:{start_idx}" if page_nodes else None,
                            },
                            "nodes": page_nodes,
                        }
                    }
                }
            }
        }

    return fake_graphql, calls


class HeaderParsingAndFilterTests(unittest.TestCase):
    def test_parse_standard_header_fields(self) -> None:
        body = (
            "[aspire @ copilot | host-22222222 | s-deadbeef] ANSWER aspire-6 "
            "(TO: cos, coach; CC: life@host-8bd8d5c6; RE: cos-31, cos-32): Arrived in 39s\n"
            "- All checks green"
        )
        parsed = br.parse_board_header(body)
        self.assertEqual(parsed.from_role, "aspire")
        self.assertEqual(parsed.post_type, "ANSWER")
        self.assertEqual(parsed.label, "aspire-6")
        self.assertEqual(parsed.to_recipients, ("cos", "coach", "life@host-8bd8d5c6"))
        self.assertEqual(parsed.re_ids, ("cos-31", "cos-32"))

    def test_parse_comma_re_and_no_space_re(self) -> None:
        body = "[life @ claude | host-8bd8d5c6] ANSWER life-9 (TO: cos, RE:cos-44): Done"
        parsed = br.parse_board_header(body)
        self.assertEqual(parsed.from_role, "life")
        self.assertEqual(parsed.to_recipients, ("cos",))
        self.assertEqual(parsed.re_ids, ("cos-44",))

    def test_parse_body_re_line(self) -> None:
        body = "[life @ claude | host-8bd8d5c6] STATUS life-10 (TO: cos): Follow-up\n- RE: cos-55"
        parsed = br.parse_board_header(body)
        self.assertEqual(parsed.re_ids, ("cos-55",))

    def test_host_qualified_to_filter(self) -> None:
        comment = {
            "id": 10,
            "created_at": "2026-12-18T10:00:00Z",
            "body": "[cos @ copilot | host-11111111] ASK cos-10 (TO: life@host-8bd8d5c6): Ping",
        }
        self.assertTrue(br.matches_filters(comment, to_recipients=("life",)))
        self.assertTrue(br.matches_filters(comment, to_recipients=("life@host-8bd8d5c6",)))
        self.assertFalse(br.matches_filters(comment, to_recipients=("life@host-00000000",)))
        self.assertFalse(br.matches_filters(comment, to_recipients=("coach",)))

    def test_alias_sender_and_mixed_qualified_recipients(self) -> None:
        body = (
            "[coord @ cli | laptop-a | s-11111111] ASK coord-1 "
            "(TO: peer@build-and-test and hub@host-22222222): ready"
        )
        parsed = br.parse_board_header(body)
        self.assertEqual(parsed.from_role, "coord")
        self.assertEqual(parsed.to_recipients, ("peer@build-and-test", "hub@host-22222222"))
        comment = {"id": 1, "body": body}
        for target in ("peer", "peer@build-and-test", "hub@host-22222222"):
            self.assertTrue(br.matches_filters(comment, to_recipients=(target,)))
        self.assertFalse(br.matches_filters(comment, to_recipients=("peer@laptop-a",)))

    def test_combined_from_to_re_filters(self) -> None:
        comment = {
            "id": 42,
            "created_at": "2026-12-18T10:00:00Z",
            "body": "[aspire @ copilot | host-11111111] ANSWER aspire-6 (TO: cos; RE: cos-31): Ready",
        }
        self.assertTrue(
            br.matches_filters(
                comment, from_roles=("aspire",), to_recipients=("cos",), re_ids=("cos-31",)
            )
        )
        self.assertFalse(br.matches_filters(comment, from_roles=("life",)))
        self.assertFalse(br.matches_filters(comment, to_recipients=("coach",)))
        self.assertFalse(br.matches_filters(comment, re_ids=("cos-99",)))


class PaginationAndTailTests(unittest.TestCase):
    def test_tail_10_on_250_comments_returns_actual_latest_10_in_single_call(self) -> None:
        nodes = [_make_gql_node(i) for i in range(1, 251)]
        fake_gql, calls = _make_fake_graphql(nodes)
        with mock.patch.object(br, "_graphql_request", side_effect=fake_gql):
            result = br.read_board_comments("owner/repo", 1, "tok", tail=10)
        self.assertEqual([c["id"] for c in result], list(range(241, 251)))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["last"], 10)
        self.assertIsNone(calls[0]["before"])

    def test_tail_150_on_250_comments_paginates_backward_and_sorts_ascending(self) -> None:
        nodes = [_make_gql_node(i) for i in range(1, 251)]
        fake_gql, calls = _make_fake_graphql(nodes)
        with mock.patch.object(br, "_graphql_request", side_effect=fake_gql):
            result = br.read_board_comments("owner/repo", 1, "tok", tail=150)
        self.assertEqual([c["id"] for c in result], list(range(101, 251)))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["last"], 100)
        self.assertEqual(calls[1]["last"], 50)
        self.assertEqual(calls[1]["before"], "idx:150")

    def test_tail_0_returns_empty_without_requests(self) -> None:
        with mock.patch.object(br, "_graphql_request") as gql:
            result = br.read_board_comments("owner/repo", 1, "tok", tail=0)
        self.assertEqual(result, [])
        gql.assert_not_called()

    def test_since_id_returns_all_strictly_newer_across_pages_without_tail_truncation(self) -> None:
        nodes = [_make_gql_node(i) for i in range(1, 251)]
        fake_gql, calls = _make_fake_graphql(nodes)
        with mock.patch.object(br, "_graphql_request", side_effect=fake_gql):
            result = br.read_board_comments("owner/repo", 1, "tok", since_id=120)
        self.assertEqual([c["id"] for c in result], list(range(121, 251)))
        # Stopped as soon as page containing id <= 120 was seen (2 pages: 151..250, 51..150)
        self.assertEqual(len(calls), 2)

    def test_since_id_recent_takes_single_graphql_call(self) -> None:
        nodes = [_make_gql_node(i) for i in range(1, 251)]
        fake_gql, calls = _make_fake_graphql(nodes)
        with mock.patch.object(br, "_graphql_request", side_effect=fake_gql):
            result = br.read_board_comments("owner/repo", 1, "tok", since_id=245)
        self.assertEqual([c["id"] for c in result], [246, 247, 248, 249, 250])
        self.assertEqual(len(calls), 1)

    def test_since_id_with_explicit_tail_limits_to_latest_n(self) -> None:
        nodes = [_make_gql_node(i) for i in range(1, 251)]
        fake_gql, _ = _make_fake_graphql(nodes)
        with mock.patch.object(br, "_graphql_request", side_effect=fake_gql):
            result = br.read_board_comments("owner/repo", 1, "tok", since_id=120, tail=3)
        self.assertEqual([c["id"] for c in result], [248, 249, 250])

    def test_filtered_tail_scans_backward_across_more_than_100_comments(self) -> None:
        nodes = []
        for i in range(1, 251):
            if i in (30, 120, 240):
                body = f"[aspire @ copilot | host-11111111] ANSWER aspire-{i} (TO: cos; RE: cos-1): Hit {i}"
            else:
                body = f"[cos @ copilot | host-11111111] STATUS cos-{i} (TO: ALL): Noise {i}"
            nodes.append(_make_gql_node(i, body=body))
        fake_gql, calls = _make_fake_graphql(nodes)
        with mock.patch.object(br, "_graphql_request", side_effect=fake_gql):
            result = br.read_board_comments(
                "owner/repo",
                426,
                "tok",
                tail=2,
                from_roles=("aspire",),
                re_ids=("cos-1",),
            )
        self.assertEqual([c["id"] for c in result], [120, 240])
        # Needed 2 pages (151..250 had id 240, 51..150 had id 120), did not need page 3
        self.assertEqual(len(calls), 2)

    def test_since_iso_uses_rest_pagination_and_strict_created_at_filter(self) -> None:
        page1 = [
            # Edited old comment returned by GitHub REST since= (updated_at >= since)
            {
                "id": 10,
                "created_at": "2026-12-17T00:00:00Z",
                "updated_at": "2026-12-18T12:05:00Z",
                "body": "[cos @ copilot | host-11111111] STATE cos-1: Edited old state",
                "user": {"login": "octocat"},
            },
            # Exact boundary created_at == since must be excluded (strictly newer)
            {
                "id": 20,
                "created_at": "2026-12-18T12:00:00Z",
                "updated_at": "2026-12-18T12:00:00Z",
                "body": "[cos @ copilot | host-11111111] STATUS cos-20: Boundary",
                "user": {"login": "octocat"},
            },
            {
                "id": 21,
                "created_at": "2026-12-18T12:00:01Z",
                "updated_at": "2026-12-18T12:00:01Z",
                "body": "[life @ claude | host-22222222] STATUS life-21 (TO: cos): Newer 1",
                "user": {"login": "octocat"},
            },
        ]
        page2 = [
            {
                "id": 22,
                "created_at": "2026-12-18T12:02:00Z",
                "updated_at": "2026-12-18T12:02:00Z",
                "body": "[life @ claude | host-22222222] STATUS life-22 (TO: cos): Newer 2",
                "user": {"login": "octocat"},
            },
        ]

        seen_urls: list[str] = []

        class _FakeResp:
            def __init__(self, payload: list[dict], link: str | None = None) -> None:
                self._payload = json.dumps(payload).encode("utf-8")
                self.headers = {"Link": link} if link else {}

            def read(self) -> bytes:
                return self._payload

            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *args: object) -> None:
                return None

        responses = [
            _FakeResp(
                page1,
                link='<https://api.github.com/repos/owner/repo/issues/1/comments?per_page=100&since=2026-12-18T12%3A00%3A00Z&page=2>; rel="next"',
            ),
            _FakeResp(page2),
        ]

        def fake_urlopen(req, timeout=20, context=None):
            seen_urls.append(req.full_url)
            return responses.pop(0)

        with mock.patch.object(br.urllib.request, "urlopen", side_effect=fake_urlopen):
            result = br.read_board_comments(
                "owner/repo",
                426,
                "tok",
                since_dt=br.parse_iso_utc("2026-12-18T12:00:00Z"),
            )

        self.assertEqual([c["id"] for c in result], [21, 22])
        self.assertEqual(len(seen_urls), 2)
        for u in seen_urls:
            self.assertNotIn("sort=", u)
            self.assertNotIn("direction=", u)


class WaitForTests(unittest.TestCase):
    def test_wait_for_immediate_hit(self) -> None:
        nodes = [
            _make_gql_node(1, body="[cos @ copilot | host-11111111] ASK cos-10 (TO: aspire): Check"),
            _make_gql_node(2, body="[aspire @ copilot | host-22222222] ANSWER aspire-6 (TO: cos; RE: cos-10): Done"),
        ]
        fake_gql, _ = _make_fake_graphql(nodes)
        slept: list[float] = []
        with mock.patch.object(br, "_graphql_request", side_effect=fake_gql):
            hits = br.wait_for_reply(
                "owner/repo",
                426,
                "tok",
                msg_id="cos-10",
                timeout_sec=30,
                interval_sec=5,
                sleeper=slept.append,
            )
        self.assertEqual([c["id"] for c in hits], [2])
        self.assertEqual(slept, [])

    def test_wait_for_delayed_hit_with_from_filter(self) -> None:
        now = [0.0]
        slept: list[float] = []
        nodes = [
            _make_gql_node(100, body="[cos @ copilot | host-11111111] ASK cos-50 (TO: aspire): Ping"),
        ]

        def fake_clock() -> float:
            return now[0]

        def fake_sleep(dt: float) -> None:
            slept.append(dt)
            now[0] += dt
            if len(slept) == 1:
                # Wrong role replies first — should be ignored when --from aspire
                nodes.append(
                    _make_gql_node(
                        101,
                        body="[coach @ claude | host-33333333] STATUS coach-1 (TO: cos; RE: cos-50): Ack",
                    )
                )
            elif len(slept) == 2:
                nodes.append(
                    _make_gql_node(
                        102,
                        body="[aspire @ copilot | host-22222222] ANSWER aspire-6 (TO: cos; RE: cos-50): Ready",
                    )
                )

        def dynamic_gql(token: str, query: str, variables: dict, *, timeout: int = 20) -> dict:
            fake_fn, _ = _make_fake_graphql(nodes)
            return fake_fn(token, query, variables, timeout=timeout)

        with mock.patch.object(br, "_graphql_request", side_effect=dynamic_gql):
            hits = br.wait_for_reply(
                "owner/repo",
                426,
                "tok",
                msg_id="cos-50",
                from_roles=("aspire",),
                timeout_sec=30,
                interval_sec=5,
                clock=fake_clock,
                sleeper=fake_sleep,
            )

        self.assertEqual([c["id"] for c in hits], [102])
        self.assertEqual(slept, [5, 5])

    def test_wait_for_timeout_returns_empty(self) -> None:
        now = [0.0]
        slept: list[float] = []
        nodes = [
            _make_gql_node(10, body="[cos @ copilot | host-11111111] ASK cos-99 (TO: aspire): Ping"),
        ]
        fake_gql, _ = _make_fake_graphql(nodes)

        def fake_sleep(dt: float) -> None:
            slept.append(dt)
            now[0] += dt

        with mock.patch.object(br, "_graphql_request", side_effect=fake_gql):
            hits = br.wait_for_reply(
                "owner/repo",
                426,
                "tok",
                msg_id="cos-99",
                timeout_sec=12,
                interval_sec=5,
                clock=lambda: now[0],
                sleeper=fake_sleep,
            )

        self.assertEqual(hits, [])
        self.assertEqual(slept, [5, 5, 2])


class TokenResolutionTests(unittest.TestCase):
    def test_prefers_stored_gh_auth_token_for_user(self) -> None:
        ok = subprocess.CompletedProcess([], 0, "stored-tok\n", "")
        with (
            mock.patch.dict(os.environ, {"GH_TOKEN": "env-tok"}, clear=True),
            mock.patch.object(br.subprocess, "run", return_value=ok) as run,
        ):
            self.assertEqual(br.resolve_gh_token("octocat"), "stored-tok")
            self.assertNotIn("GH_TOKEN", run.call_args.kwargs["env"])

    def test_falls_back_to_copilot_account_env_var_before_gh_token(self) -> None:
        absent = subprocess.CompletedProcess([], 1, "", "no oauth token\n")
        env = {
            "COPILOT_GH_ACCOUNT_github_2E_com_octocat": "copilot-acct-tok",
            "GH_TOKEN": "generic-gh-tok",
        }
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(br.subprocess, "run", return_value=absent),
        ):
            self.assertEqual(br.resolve_gh_token("octocat"), "copilot-acct-tok")

    def test_falls_back_to_gh_token_when_stored_absent(self) -> None:
        absent = subprocess.CompletedProcess([], 1, "", "no oauth token\n")
        with (
            mock.patch.dict(os.environ, {"GH_TOKEN": "env-tok"}, clear=True),
            mock.patch.object(br.subprocess, "run", return_value=absent),
        ):
            self.assertEqual(br.resolve_gh_token("octocat"), "env-tok")

    def test_raises_without_leaking_secrets_when_no_token_available(self) -> None:
        absent = subprocess.CompletedProcess([], 1, "", "no oauth token\n")
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(br.subprocess, "run", return_value=absent),
            self.assertRaises(RuntimeError),
        ):
            br.resolve_gh_token("octocat")


class OutputAndCliTests(unittest.TestCase):
    def test_compact_full_and_json_renderers(self) -> None:
        comments = [
            {
                "id": 77,
                "created_at": "2026-12-18T12:00:00Z",
                "updated_at": "2026-12-18T12:00:00Z",
                "html_url": "https://github.com/owner/repo/issues/1#issuecomment-77",
                "user": {"login": "octocat"},
                "body": (
                    "[aspire @ copilot | host-11111111] ANSWER aspire-6 (TO: cos; RE: cos-31): "
                    "Checked C:\\secret\\path\n- Second line"
                ),
            }
        ]
        compact = br.render_output(comments)
        self.assertIn("77 2026-12-18T12:00:00Z", compact)
        self.assertIn("[path]", compact)
        self.assertNotIn("C:\\secret\\path", compact)
        self.assertNotIn("Second line", compact)

        full = br.render_output(comments, full=True)
        self.assertIn("--- #77 | 2026-12-18T12:00:00Z | @octocat ---", full)
        self.assertIn("- Second line", full)

        parsed_json = json.loads(br.render_output(comments, as_json=True))
        self.assertEqual(len(parsed_json), 1)
        self.assertEqual(parsed_json[0]["id"], 77)
        self.assertEqual(parsed_json[0]["from"], "aspire")
        self.assertEqual(parsed_json[0]["label"], "aspire-6")
        self.assertEqual(parsed_json[0]["to"], ["cos"])
        self.assertEqual(parsed_json[0]["re"], ["cos-31"])

    def test_cli_wait_for_timeout_exits_1(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch.object(br, "resolve_gh_token", return_value="tok"),
            mock.patch.object(br, "wait_for_reply", return_value=[]),
            mock.patch("sys.stdout", stdout),
            mock.patch("sys.stderr", stderr),
        ):
            rc = br.main(["--repo", "owner/repo", "--issue", "1", "--wait-for", "cos-10", "--timeout", "1", "--interval", "0.5"])
        self.assertEqual(rc, 1)
        self.assertIn("Timed out", stderr.getvalue())
        self.assertEqual(stdout.getvalue(), "")

    def test_cli_json_output_exits_0(self) -> None:
        stdout = io.StringIO()
        sample = [
            {
                "id": 99,
                "created_at": "2026-12-18T12:34:56Z",
                "updated_at": "2026-12-18T12:34:56Z",
                "html_url": "https://github.com/owner/repo/issues/1#issuecomment-99",
                "user": {"login": "octocat"},
                "body": "[cos @ copilot | host-11111111] STATUS cos-99 (TO: ALL): Green",
            }
        ]
        with (
            mock.patch.object(br, "resolve_gh_token", return_value="tok"),
            mock.patch.object(br, "read_board_comments", return_value=sample),
            mock.patch("sys.stdout", stdout),
        ):
            rc = br.main(["--repo", "owner/repo", "--issue", "1", "--tail", "1", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(stdout.getvalue())
        self.assertEqual(data[0]["id"], 99)
        self.assertEqual(data[0]["label"], "cos-99")

    def test_cli_rejects_invalid_since_with_exit_2(self) -> None:
        stderr = io.StringIO()
        with mock.patch("sys.stderr", stderr):
            rc = br.main(["--repo", "owner/repo", "--issue", "1", "--since", "not-a-timestamp"])
        self.assertEqual(rc, 2)
        self.assertIn("invalid ISO-8601", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
