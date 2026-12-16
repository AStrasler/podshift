"""WHOOP cycle selection for manual runs. Responses are mocked; no live API calls."""

import json
import os
import tempfile
import unittest
from contextlib import contextmanager, redirect_stdout
from datetime import date
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from apply import latest_recovery, offset_for, target_levels
from whoop_recovery import cycle_started_on, main

FIXED_TODAY = date(2026, 1, 15)
# 21:30 America/Chicago on Jan 15 and Jan 14. CST is UTC-6, so both instants
# fall on the next UTC calendar day. A UTC-date comparison will not match.
START_TODAY = "2026-01-16T03:30:00.000Z"
START_YESTERDAY = "2026-01-15T03:30:00.000Z"
START_OLDER = "2026-01-14T03:30:00.000Z"
ACCESS_MARK = "synthetic-access-mark"


def cycle(cycle_id, start):
    # score_state on the cycle is the strain score, not recovery.
    return {"id": cycle_id, "start": start, "score_state": "SCORED"}


def recovery(score, *, state="SCORED", calibrating=False):
    return {
        "score_state": state,
        "score": {
            "user_calibrating": calibrating,
            "recovery_score": score,
            "hrv_rmssd_milli": 31.5,
            "resting_heart_rate": 48,
        },
    }


def pending():
    return {"score_state": "PENDING_SCORE", "score": {"user_calibrating": False}}


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = "" if payload is None else json.dumps(payload)

    def json(self):
        if self._payload is None:
            raise ValueError("no body")
        return self._payload


class RecoverySelectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["PODSHIFT_HOME"] = self.tmp.name
        Path(self.tmp.name, "whoop_session.json").write_text(
            json.dumps(
                {
                    "access_token": ACCESS_MARK,
                    "obtained_at": 2_000_000_000,
                    "expires_in": 10**9,
                }
            )
        )
        Path(self.tmp.name, "baseline.json").write_text(
            json.dumps(
                {"bedTimeLevel": 32, "initialSleepLevel": 30, "finalSleepLevel": -10}
            )
        )
        self.records = []
        self.recoveries = {}
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("PODSHIFT_HOME", None)

    def no_network(self, *args, **kwargs):
        raise AssertionError("refused network call")

    def fake_get(self, url, headers=None, params=None, timeout=None):
        if (headers or {}).get("Authorization") != f"Bearer {ACCESS_MARK}":
            raise AssertionError("whoop request missing session authorization")
        self.calls.append((url, dict(params or {})))
        if url.rstrip("/").endswith("/cycle"):
            return FakeResponse(200, {"records": self.records})
        if "/recovery" not in url:
            raise AssertionError("unexpected whoop url")
        cycle_id = url.split("/cycle/")[1].split("/recovery")[0]
        if cycle_id not in self.recoveries:
            raise AssertionError("unexpected recovery cycle")
        status, body = self.recoveries[cycle_id]
        return FakeResponse(status, body)

    @contextmanager
    def patched(self):
        with (
            patch("apply.requests.get", self.fake_get),
            patch("apply.requests.post", self.no_network),
            patch("whoop_recovery.requests.get", self.fake_get),
            patch("whoop_recovery.requests.post", self.no_network),
        ):
            yield

    def load(self, records, recoveries):
        self.records = records
        self.recoveries = {str(key): value for key, value in recoveries.items()}

    def run_apply(self):
        self.calls = []
        with self.patched():
            result = latest_recovery(today=FIXED_TODAY)
        return result, list(self.calls)

    def run_whoop(self):
        self.calls = []
        buf = StringIO()
        with self.patched(), redirect_stdout(buf):
            main(today=FIXED_TODAY)
        text = buf.getvalue()
        self.assertNotIn(ACCESS_MARK, text)
        return json.loads(text), list(self.calls)

    def assert_limit(self, calls):
        cycle_calls = [params for url, params in calls if url.rstrip("/").endswith("/cycle")]
        self.assertEqual(cycle_calls, [{"limit": 3}])

    def recovery_ids(self, calls):
        return [
            url.split("/cycle/")[1].split("/recovery")[0]
            for url, _params in calls
            if "/recovery" in url
        ]

    def assert_used(self, apply_result, whoop_result, cycle_id, score):
        self.assertEqual(apply_result["status"], "ok")
        self.assertEqual(apply_result["cycle_id"], cycle_id)
        self.assertEqual(apply_result["recovery_score"], score)
        self.assertEqual(apply_result["score_state"], "SCORED")
        self.assertFalse(apply_result["user_calibrating"])
        levels, delta = target_levels(apply_result)
        self.assertEqual(delta, offset_for(score))
        self.assertEqual(levels["bedTimeLevel"], 32 + delta)
        self.assertEqual(whoop_result["cycle_id"], cycle_id)
        self.assertEqual(whoop_result["recovery_score"], score)
        self.assertEqual(whoop_result["score_state"], "SCORED")
        self.assertFalse(whoop_result["user_calibrating"])

    def assert_null(self, apply_result, whoop_result, newest, stale_score):
        self.assertEqual(apply_result["status"], "no_recovery")
        self.assertEqual(apply_result["cycle_id"], newest)
        self.assertIsNone(apply_result.get("recovery_score"))
        self.assertIsNone(target_levels(apply_result))
        self.assertEqual(whoop_result["cycle_id"], newest)
        self.assertIsNone(whoop_result["recovery"])
        self.assertNotEqual(whoop_result.get("recovery_score"), stale_score)

    def test_newest_cycle_scored_uses_that_cycle(self):
        for score in (72, 0, 100):
            with self.subTest(score=score):
                self.load(
                    [cycle(30, START_TODAY), cycle(29, START_YESTERDAY)],
                    {30: (200, recovery(score)), 29: (200, recovery(40))},
                )
                apply_result, apply_calls = self.run_apply()
                whoop_result, whoop_calls = self.run_whoop()
                self.assert_used(apply_result, whoop_result, 30, score)
                for calls in (apply_calls, whoop_calls):
                    self.assert_limit(calls)
                    self.assertEqual(self.recovery_ids(calls), ["30"])

    def test_newest_unscored_started_today_uses_previous_scored(self):
        self.load(
            [cycle(30, START_TODAY), cycle(29, START_YESTERDAY), cycle(28, START_OLDER)],
            {30: (200, pending()), 29: (200, recovery(64)), 28: (200, recovery(99))},
        )
        apply_result, apply_calls = self.run_apply()
        whoop_result, whoop_calls = self.run_whoop()
        self.assert_used(apply_result, whoop_result, 29, 64)
        for calls in (apply_calls, whoop_calls):
            self.assert_limit(calls)
            self.assertEqual(self.recovery_ids(calls), ["30", "29"])

    def test_newest_unscored_started_yesterday_returns_null(self):
        self.load(
            [cycle(30, START_YESTERDAY), cycle(29, START_OLDER)],
            {30: (200, pending()), 29: (200, recovery(64))},
        )
        apply_result, apply_calls = self.run_apply()
        whoop_result, whoop_calls = self.run_whoop()
        self.assert_null(apply_result, whoop_result, 30, 64)
        for calls in (apply_calls, whoop_calls):
            self.assert_limit(calls)
            self.assertEqual(self.recovery_ids(calls), ["30"])

    def test_newest_unscored_previous_unscored_or_calibrating_returns_null(self):
        previous_cases = {
            "previous_pending": (200, pending()),
            "previous_calibrating": (200, recovery(88, calibrating=True)),
        }
        for name, previous in previous_cases.items():
            with self.subTest(name=name):
                self.load(
                    [cycle(30, START_TODAY), cycle(29, START_YESTERDAY), cycle(28, START_OLDER)],
                    {30: (200, pending()), 29: previous, 28: (200, recovery(99))},
                )
                apply_result, apply_calls = self.run_apply()
                whoop_result, whoop_calls = self.run_whoop()
                self.assert_null(apply_result, whoop_result, 30, 99)
                for calls in (apply_calls, whoop_calls):
                    self.assert_limit(calls)
                    self.assertEqual(self.recovery_ids(calls), ["30", "29"])

    def test_recovery_404_returns_null_without_a_scored_fallback(self):
        cases = {
            "only_cycle": (
                [cycle(30, START_TODAY)],
                {30: (404, None)},
                ["30"],
            ),
            "started_yesterday_previous_scored": (
                [cycle(30, START_YESTERDAY), cycle(29, START_OLDER)],
                {30: (404, None), 29: (200, recovery(64))},
                ["30"],
            ),
        }
        for name, (records, recoveries, expected_ids) in cases.items():
            with self.subTest(name=name):
                self.load(records, recoveries)
                apply_result, apply_calls = self.run_apply()
                whoop_result, whoop_calls = self.run_whoop()
                self.assert_null(apply_result, whoop_result, 30, 64)
                for calls in (apply_calls, whoop_calls):
                    self.assert_limit(calls)
                    self.assertEqual(self.recovery_ids(calls), expected_ids)

    def test_recovery_404_started_today_uses_previous_scored(self):
        self.load(
            [cycle(30, START_TODAY), cycle(29, START_YESTERDAY)],
            {30: (404, None), 29: (200, recovery(64))},
        )
        apply_result, apply_calls = self.run_apply()
        whoop_result, whoop_calls = self.run_whoop()
        self.assert_used(apply_result, whoop_result, 29, 64)
        for calls in (apply_calls, whoop_calls):
            self.assert_limit(calls)
            self.assertEqual(self.recovery_ids(calls), ["30", "29"])

    def test_newest_out_of_range_or_calibrating_started_today_uses_previous(self):
        newest_cases = {
            "above_100": (200, recovery(101)),
            "below_0": (200, recovery(-1)),
            "not_a_number": (200, recovery(float("nan"))),
            "calibrating": (200, recovery(90, calibrating=True)),
        }
        for name, newest in newest_cases.items():
            with self.subTest(name=name):
                self.load(
                    [cycle(30, START_TODAY), cycle(29, START_YESTERDAY)],
                    {30: newest, 29: (200, recovery(64))},
                )
                apply_result, _apply_calls = self.run_apply()
                whoop_result, _whoop_calls = self.run_whoop()
                self.assert_used(apply_result, whoop_result, 29, 64)

    def test_malformed_newest_record_returns_null(self):
        self.load(
            [None, cycle(29, START_YESTERDAY)],
            {29: (200, recovery(64))},
        )
        apply_result, apply_calls = self.run_apply()
        whoop_result, whoop_calls = self.run_whoop()
        self.assert_null(apply_result, whoop_result, None, 64)
        for calls in (apply_calls, whoop_calls):
            self.assert_limit(calls)
            self.assertEqual(self.recovery_ids(calls), [])

    def test_chicago_midnight_is_the_start_boundary(self):
        # 00:05 Chicago is today. 23:59 Chicago the evening before is yesterday.
        self.assertTrue(cycle_started_on({"start": "2026-01-15T06:05:00.000Z"}, FIXED_TODAY))
        self.assertFalse(cycle_started_on({"start": "2026-01-15T05:59:00.000Z"}, FIXED_TODAY))
        self.assertTrue(cycle_started_on({"start": START_TODAY}, FIXED_TODAY))
        self.assertFalse(cycle_started_on({"start": START_YESTERDAY}, FIXED_TODAY))

    def test_recovery_server_error_is_not_unscored(self):
        self.load(
            [cycle(30, START_TODAY), cycle(29, START_YESTERDAY)],
            {30: (500, {"message": "unavailable"}), 29: (200, recovery(64))},
        )
        with self.assertRaises(SystemExit) as apply_error:
            self.run_apply()
        self.assertIn("500", str(apply_error.exception))
        self.assertNotIn(ACCESS_MARK, str(apply_error.exception))
        with self.assertRaises(SystemExit) as whoop_error:
            self.run_whoop()
        self.assertIn("500", str(whoop_error.exception))
        self.assertNotIn(ACCESS_MARK, str(whoop_error.exception))


if __name__ == "__main__":
    unittest.main()
