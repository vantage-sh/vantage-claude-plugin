import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from . import outbox, sender
from .endpoints import DEFAULT_INGEST_ENDPOINT, INGEST_ENDPOINT_ENV, INGEST_TOKEN_ENV
from .otel import ExportRejected, ExportUnavailable

TOKEN = "vntg_ti_test.attribution.signature"

class OutboxTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        env = patch.dict(os.environ, {INGEST_ENDPOINT_ENV: DEFAULT_INGEST_ENDPOINT})
        env.start()
        self.addCleanup(env.stop)
        report = patch("src.sender.report_error")
        self.report_error = report.start()
        self.addCleanup(report.stop)

    def managed(self, token=TOKEN):
        return patch.dict(os.environ, {INGEST_TOKEN_ENV: token})

    @patch("src.sender.export")
    def test_retries_same_events_after_backoff_and_keeps_other_credentials_separate(self, export):
        outbox.queue_turn(self.home, TOKEN, "session", "turn", {}, {})
        with self.managed("vntg_ti_other.attribution.signature"):
            self.assertEqual(sender.flush(self.home), 0)
        export.assert_not_called()
        with self.managed(), patch("src.sender.time.time", return_value=100) as now:
            export.side_effect = [ExportUnavailable(retry_after=15), None]
            self.assertEqual(sender.flush(self.home), 0)
            self.assertEqual(outbox.queue_status(self.home)["pending"], 1)
            now.return_value = 114
            self.assertEqual(sender.flush(self.home), 0)
            self.assertEqual(export.call_count, 1)
            now.return_value = 115
            self.assertEqual(sender.flush(self.home), 1)
        first, second = export.call_args_list
        self.assertEqual(first, second)
        self.assertEqual(outbox.queue_status(self.home)["pending"], 0)

    @patch("src.runtime.subprocess.Popen")
    def test_pending_delivery_starts_a_detached_cli_with_closed_standard_streams(self, spawn):
        outbox.queue_turn(self.home, TOKEN, "session", "prompt", {}, {})
        with self.managed():
            outbox.start_sender(self.home)
        (command,), options = spawn.call_args
        self.assertEqual(command[-1], "flush-attribution")
        self.assertEqual(options["env"]["CLAUDE_CONFIG_DIR"], str(self.home))
        for stream in ("stdin", "stdout", "stderr"):
            self.assertEqual(options[stream], subprocess.DEVNULL)
        if os.name == "nt":
            self.assertTrue(options["creationflags"] & subprocess.DETACHED_PROCESS)
        else:
            self.assertTrue(options["start_new_session"])

    @patch("src.sender.export")
    def test_cancelled_export_is_retried_with_the_same_event(self, export):
        outbox.queue_turn(self.home, TOKEN, "session", "prompt", {}, {})
        with self.managed():
            export.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                sender.flush(self.home)
            self.assertEqual(outbox.queue_status(self.home)["pending"], 1)
            export.side_effect = None
            self.assertEqual(sender.flush(self.home), 1)
        self.assertEqual(export.call_args_list[0], export.call_args_list[1])

    @patch("src.sender.export")
    def test_switching_destinations_does_not_send_queued_records_to_the_new_endpoint(self, export):
        with self.managed(), patch.dict(os.environ, {
            INGEST_ENDPOINT_ENV: "https://ingest-staging.vantage.sh/v1/logs",
        }):
            outbox.queue_turn(self.home, TOKEN, "session", "staging-prompt", {}, {})
        with self.managed():
            self.assertEqual(sender.flush(self.home), 0)
        export.assert_not_called()
        with self.managed(), patch.dict(os.environ, {
            INGEST_ENDPOINT_ENV: "https://ingest-staging.vantage.sh/v1/logs",
        }):
            self.assertEqual(sender.flush(self.home), 1)

    @patch("src.sender.export", side_effect=ExportRejected())
    def test_rejected_events_remain_available_without_another_send(self, export):
        outbox.queue_turn(self.home, TOKEN, "session", "turn", {}, {})
        with self.managed():
            self.assertEqual(sender.flush(self.home), 0)
            self.assertEqual(sender.flush(self.home), 0)
        export.assert_called_once()
        self.assertEqual(outbox.queue_status(self.home), {"pending": 0, "rejected": 1})

    @patch("src.sender.export")
    def test_classifier_ticket_overrides_branch_ticket(self, export):
        with self.managed():
            outbox.queue_turn(
                self.home, TOKEN, "session", "prompt",
                {"branch": "feature/ACME-1", "ticket": "ACME-1"},
                {"ticket_id": "ACME-2", "hooks_ran": "false", "classifier_ran": "true"},
            )
            self.assertEqual(sender.flush(self.home), 1)
        rows, _ = export.call_args.args
        state = json.loads(json.loads(rows[0][2])["state"])
        self.assertEqual(state["tags"], {"ticket_id": "ACME-2", "hooks_ran": "true"})
        self.assertNotIn("classifier_ran", state)

    @patch("src.sender.export")
    def test_classifier_pr_tags_take_precedence_over_github(self, export):
        github_tags = {
            "pull_request_id": "org/core#7",
            "pull_request_url": "https://github.com/org/core/pull/7",
            "pull_request_provider": "github",
            "pull_request_title": "GitHub title",
        }
        facts = {"repository": "github.com/org/core", "branch": "feature"}
        with self.managed(), patch.object(sender, "github_pr_tags", return_value=github_tags):
            for number in (7, 8):
                with self.subTest(number=number):
                    classifier_tags = {
                        "pull_request_id": f"org/core#{number}",
                        "pull_request_title": "Classifier title",
                    }
                    outbox.queue_turn(self.home, TOKEN, "session", str(number), facts, classifier_tags)
                    self.assertEqual(sender.flush(self.home), 1)
                    rows, _ = export.call_args.args
                    state = json.loads(json.loads(rows[0][2])["state"])
                    expected = {**github_tags, **classifier_tags} if number == 7 else classifier_tags
                    self.assertEqual(state["tags"], {**expected, "hooks_ran": "true"})
