import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from lease import HoldLease
import lifecycle


class HoldLeaseTests(unittest.TestCase):
    def test_missing_initial_holder_expires(self):
        with tempfile.TemporaryDirectory() as temp:
            now = [0]
            lease = HoldLease(Path(temp), clock=lambda: now[0], startup_grace=5)
            now[0] = 4
            self.assertTrue(lease.active())
            now[0] = 5
            self.assertFalse(lease.active())

    def test_lost_holder_expires_and_keeps_last_observation_when_marker_disappears(self):
        with tempfile.TemporaryDirectory() as temp:
            now = [0]
            lease = HoldLease(Path(temp), clock=lambda: now[0], stale_after=4)
            lease.marker.touch()
            self.assertTrue(lease.active())
            lease.marker.unlink()
            now[0] = 3
            self.assertTrue(lease.active())
            now[0] = 4
            self.assertFalse(lease.active())

    def test_issue_12_slow_artifact_publish_survives_bootstrap_then_enforces_stale_after(self):
        """Issue #12: A slow (>75s) connection artifact publication must not kill the session before hold starts."""
        with tempfile.TemporaryDirectory() as temp:
            now = [0.0]
            lease = HoldLease(Path(temp), clock=lambda: now[0])
            # Observed failure in issue #12 was hold starting 80.8s after readiness (exceeding old 75s grace).
            now[0] = 81.0
            self.assertTrue(lease.active())
            now[0] = 240.0
            self.assertTrue(lease.active())
            # Hold step finally arrives and writes the first heartbeat.
            lease.marker.touch()
            self.assertTrue(lease.active())
            # Once active, stale_after (14s) still fails closed promptly if hold stops renewing.
            now[0] = 253.0
            self.assertTrue(lease.active())
            now[0] = 254.0
            self.assertFalse(lease.active())

    def test_issue_12_hold_stops_session_on_cancelled_job_or_failed_publish(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            conn = work / "connection.json"
            conn.write_text("{}", encoding="utf-8")
            with patch.dict(os.environ, {
                "UI_TEST_CONNECTION_FILE": str(conn),
                "UI_TEST_PUBLISH_OUTCOME": "success",
                "UI_TEST_JOB_STATUS": "cancelled",
                "UI_TEST_DURATION": "5",
            }, clear=False):
                lifecycle.hold()
            self.assertTrue((work / "stop").exists())

        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            conn = work / "connection.json"
            conn.write_text("{}", encoding="utf-8")
            with patch.dict(os.environ, {
                "UI_TEST_CONNECTION_FILE": str(conn),
                "UI_TEST_PUBLISH_OUTCOME": "failure",
                "UI_TEST_JOB_STATUS": "success",
                "UI_TEST_DURATION": "5",
            }, clear=False):
                with self.assertRaises(RuntimeError):
                    lifecycle.hold()
            self.assertTrue((work / "stop").exists())
