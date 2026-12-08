"""The once-a-minute email check and the owner's waiting-too-long reminders start with the app; nothing else in the
scheduler does (no follow-up texts to customers, no bill roll-forward). No network."""
import os
import unittest
from unittest.mock import patch

import fixture_environment  # noqa: F401
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi.testclient import TestClient

from app import scheduler as jobs
from app.main import app

ON = {"MAIL_SYNC_ENABLED": "true", "MAIL_INBOX_ENABLED": "true"}


class MailAutoCheckTests(unittest.TestCase):
    def setUp(self):
        self.read_only = app.state.read_only
        # A fresh scheduler per test: the test client's event loop closes when it exits.
        self.swap = patch.object(jobs, "scheduler", AsyncIOScheduler(timezone="America/Phoenix"))
        self.swap.start()

    def tearDown(self):
        app.state.read_only = self.read_only
        self.swap.stop()

    def start_app(self):
        with patch("app.main.start_scheduler", side_effect=AssertionError("full scheduler started")):
            with TestClient(app) as client:
                self.assertEqual(client.get("/healthz").status_code, 200)
                return [j.id for j in jobs.scheduler.get_jobs()]

    def test_startup_schedules_only_the_email_check_and_owner_reminders(self):
        app.state.read_only = False
        with patch.dict(os.environ, ON):
            ids = self.start_app()
        # Reminders go only to the owner's own devices and the VIN check only fills blank vehicle details;
        # nothing here texts a customer or rolls bills forward.
        self.assertEqual(ids, ["mail_sync_job", "vehicle_details_job", "idle_alerts_job"])

    def test_email_check_doesnt_run_when_switched_off(self):
        app.state.read_only = False
        with patch.dict(os.environ, {"MAIL_SYNC_ENABLED": "false", "MAIL_INBOX_ENABLED": "true"}):
            self.assertEqual(self.start_app(), ["vehicle_details_job", "idle_alerts_job"])

    def test_nothing_runs_when_both_are_switched_off(self):
        app.state.read_only = False
        with patch.dict(os.environ, {"MAIL_SYNC_ENABLED": "false", "MAIL_INBOX_ENABLED": "true", "IDLE_ALERTS": "off", "VEHICLE_DETAILS": "off"}):
            self.assertEqual(self.start_app(), [])

    def test_nothing_runs_in_read_only_mode(self):
        app.state.read_only = True
        with patch.dict(os.environ, ON):
            self.assertEqual(self.start_app(), [])

    def test_job_runs_every_minute_one_at_a_time(self):
        with patch.dict(os.environ, ON), patch.object(jobs.scheduler, "start"):
            self.assertTrue(jobs.start_mail_sync())
        job = jobs.scheduler.get_job("mail_sync_job")
        self.assertEqual(job.trigger.interval.total_seconds(), 60)
        self.assertEqual(job.max_instances, 1)

    def test_a_failed_check_is_logged(self):
        from app import mail_sync
        with patch.object(mail_sync, "sync", return_value={"ok": False, "reason": "token expired"}), \
             self.assertLogs("uvicorn.error", level="WARNING") as logs:
            mail_sync._scheduled_sync_blocking()
        self.assertIn("token expired", logs.output[0])


if __name__ == "__main__":
    unittest.main()
