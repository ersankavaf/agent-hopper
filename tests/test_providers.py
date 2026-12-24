"""Tests run against real CLI output captured on 2026-12-12 (shortened)."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from agent_hopper import registry
from agent_hopper.cli import main
from agent_hopper.proc import JsonRpcError, RunResult
from agent_hopper.providers.base import Provider
from agent_hopper.providers.claude import ClaudeProvider, parse_rate_limit_event, parse_reset, parse_usage_text
from agent_hopper.providers.codex import CodexProvider, is_usage_limit_error, parse_app_server_limits
from agent_hopper.quota import FIVE_HOUR, WEEKLY, QuotaReport, QuotaWindow

NOW = datetime(2026, 12, 12, 8, 15, tzinfo=UTC)

USAGE_TEXT = """You are currently using your subscription to power your Claude Code usage

Current session: 7% used · 55m of 5h · resets Dec 12 at 12:20pm (Europe/London)
Current week (all models): 41% used · day 6 of 7 · resets Dec 13 at 4pm (Europe/London)
Current week (Opus only): 12% used · resets Dec 13 at 4pm (Europe/London)

What's contributing to your usage?
Last 24h · 312 requests · 3 sessions
  90%  Review sessions active over many hours
"""

RATE_LIMIT_EVENT = {
    "type": "rate_limit_event",
    "rate_limit_info": {
        "status": "allowed", "resetsAt": 1797078000, "rateLimitType": "five_hour",
        "unifiedWindows": {
            "five_hour": {"utilization": 0.05, "resetsAt": 1797078000, "status": "allowed"},
            "seven_day": {"utilization": 0.4, "resetsAt": 1797177600, "status": "allowed"},
        },
    },
}

APP_SERVER_RESULT = {
    "ordinaryUsageAllowed": False,
    "rateLimits": {
        "limitId": "codex",
        "primary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": 1797076874},
        "secondary": {"usedPercent": 16, "windowDurationMins": 10080, "resetsAt": 1797663674},
        "planType": "plus", "rateLimitReachedType": "rate_limit_reached",
    },
}


class FakeRunner:
    def __init__(self, stdout: str = "", returncode: int = 0, stderr: str = "") -> None:
        self.result = RunResult(returncode, stdout, stderr)
        self.calls: list[list[str]] = []

    def __call__(self, args, *, timeout, cwd=None):
        self.calls.append(args)
        return self.result


class FakeRpc:
    def __init__(self, result=None, fail: bool = False) -> None:
        self.result, self.fail = result, fail

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def notify(self, method, params=None):
        pass

    def request(self, method, params=None, timeout=15.0):
        if self.fail:
            raise JsonRpcError("server exited before responding")
        return {} if method == "initialize" else self.result


class QuotaModelTests(unittest.TestCase):
    def test_used_must_be_a_fraction(self):
        with self.assertRaises(ValueError):
            QuotaWindow(id="x", label="x", used=41)

    def test_fullest_window_decides(self):
        rep = QuotaReport("p", windows=[QuotaWindow(FIVE_HOUR, "5h", 0.1), QuotaWindow(WEEKLY, "w", 0.97)])
        self.assertEqual(rep.max_used, 0.97)


class ClaudeTests(unittest.TestCase):
    def test_parse_usage_text(self):
        windows = {w.id: w for w in parse_usage_text(USAGE_TEXT, now=NOW)}
        self.assertEqual(set(windows), {FIVE_HOUR, WEEKLY, "weekly_opus_only"})
        self.assertAlmostEqual(windows[FIVE_HOUR].used, 0.07)
        self.assertAlmostEqual(windows[WEEKLY].used, 0.41)
        # 12:20pm Europe/London in December is 12:20 UTC
        self.assertEqual(windows[FIVE_HOUR].resets_at, datetime(2026, 12, 12, 12, 20, tzinfo=UTC))
        self.assertEqual(windows[WEEKLY].resets_at, datetime(2026, 12, 13, 16, 0, tzinfo=UTC))

    def test_reset_rolls_into_next_year(self):
        got = parse_reset("resets Jan 2 at 9am (UTC)", now=NOW)
        self.assertEqual(got, datetime(2027, 1, 2, 9, 0, tzinfo=UTC))

    def test_reset_time_only_means_next_occurrence(self):
        self.assertEqual(parse_reset("resets 7am (UTC)", now=NOW), datetime(2026, 12, 13, 7, 0, tzinfo=UTC))

    def test_rate_limit_event(self):
        windows, blocked = parse_rate_limit_event(RATE_LIMIT_EVENT)
        self.assertFalse(blocked)
        self.assertEqual({w.id: w.used for w in windows}, {FIVE_HOUR: 0.05, WEEKLY: 0.4})

    def test_rate_limit_event_without_utilization_is_skipped(self):
        event = json.loads(json.dumps(RATE_LIMIT_EVENT))
        del event["rate_limit_info"]["unifiedWindows"]["five_hour"]["utilization"]
        windows, _ = parse_rate_limit_event(event)
        self.assertEqual([w.id for w in windows], [WEEKLY])

    def test_read_quota_uses_free_usage_command(self):
        runner = FakeRunner(json.dumps({"type": "result", "result": USAGE_TEXT}))
        p = ClaudeProvider(runner)
        p.is_installed = lambda: True
        rep = p.read_quota()
        self.assertTrue(rep.ok, rep.error)
        self.assertEqual(runner.calls, [["claude", "-p", "/usage", "--output-format", "json"]])

    def test_no_spend_without_permission(self):
        runner = FakeRunner(json.dumps({"result": "You are using an API key"}))
        p = ClaudeProvider(runner)
        p.is_installed = lambda: True
        rep = p.read_quota(allow_spend=False)
        self.assertFalse(rep.ok)
        self.assertEqual(len(runner.calls), 1)  # never fell through to the paid probe


class CodexTests(unittest.TestCase):
    def test_parse_app_server(self):
        windows, blocked = parse_app_server_limits(APP_SERVER_RESULT)
        self.assertTrue(blocked)
        self.assertEqual({w.id: w.used for w in windows}, {FIVE_HOUR: 1.0, WEEKLY: 0.16})

    def test_read_quota_via_app_server(self):
        p = CodexProvider(rpc_factory=lambda: FakeRpc(APP_SERVER_RESULT))
        p.is_installed = lambda: True
        rep = p.read_quota()
        self.assertTrue(rep.ok and rep.blocked)

    def test_falls_back_to_session_logs(self):
        with tempfile.TemporaryDirectory() as home:
            day = Path(home, "sessions", "2026", "12", "12")
            day.mkdir(parents=True)
            far = int(NOW.timestamp()) + 10 ** 8
            snapshot = {"primary": {"used_percent": 9.0, "window_minutes": 300, "resets_at": far},
                        "secondary": None, "rate_limit_reached_type": None}
            (day / "rollout-a.jsonl").write_text(
                json.dumps({"payload": {"type": "token_count", "rate_limits": snapshot}}) + "\n")
            p = CodexProvider(rpc_factory=lambda: FakeRpc(fail=True), codex_home=Path(home))
            p.is_installed = lambda: True
            rep = p.read_quota()
        self.assertTrue(rep.ok, rep.error)
        self.assertAlmostEqual(rep.window(FIVE_HOUR).used, 0.09)
        self.assertIn("stale", rep.source)

    def test_usage_limit_error_event(self):
        self.assertTrue(is_usage_limit_error({"type": "error", "message": "You’ve hit your usage limit. Upgrade..."}))


class PluginTests(unittest.TestCase):
    def test_builtins_are_discovered(self):
        self.assertTrue({"claude", "codex"} <= set(registry.available()))

    def test_third_party_provider_plugs_in(self):
        @registry.register
        class FakeProvider(Provider):
            name = "fake"
            display_name = "Fake AI"

            def read_quota(self, *, allow_spend=False):
                return QuotaReport(self.name, windows=[QuotaWindow(FIVE_HOUR, "5h", 0.5)])

        try:
            self.assertIs(registry.get("fake"), FakeProvider)
            with tempfile.TemporaryDirectory() as tmp, \
                    mock.patch("agent_hopper.status.QUOTA_CACHE", Path(tmp) / "quota.json"), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["quota", "fake", "--json"]), 0)
            self.assertEqual(json.loads(out.getvalue())[0]["provider"], "fake")
        finally:
            registry.unregister("fake")

    def test_rejects_non_provider(self):
        with self.assertRaises(registry.ProviderLoadError):
            registry.register(dict)  # type: ignore[arg-type]

    def test_rejects_newer_api_version(self):
        class Future(Provider):
            name, display_name, api_version = "future", "Future", 99

            def read_quota(self, *, allow_spend=False):
                raise NotImplementedError

        with self.assertRaises(registry.ProviderLoadError):
            registry.register(Future)


if __name__ == "__main__":
    unittest.main()
