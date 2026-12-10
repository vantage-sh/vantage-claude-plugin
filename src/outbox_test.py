from contextlib import contextmanager
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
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

    @patch("src.sender.export_record")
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

    @patch("src.sender.export_record")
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

    @patch("src.sender.export_record")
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

    @patch("src.sender.export_record", side_effect=ExportRejected())
    def test_rejected_events_remain_available_without_another_send(self, export):
        outbox.queue_turn(self.home, TOKEN, "session", "turn", {}, {})
        with self.managed():
            self.assertEqual(sender.flush(self.home), 0)
            self.assertEqual(sender.flush(self.home), 0)
        export.assert_called_once()
        self.assertEqual(outbox.queue_status(self.home), {"pending": 0, "rejected": 1})

    @patch("src.sender.export_record")
    def test_one_rejected_record_does_not_quarantine_its_neighbors(self, export):
        for prompt in ("first", "rejected", "last"):
            outbox.queue_turn(self.home, TOKEN, "session", prompt, {}, {})
        export.side_effect = [None, ExportRejected(), None]
        with self.managed():
            self.assertEqual(sender.flush(self.home), 2)
            self.assertEqual(sender.flush(self.home), 0)
        self.assertEqual(outbox.queue_status(self.home), {"pending": 0, "rejected": 1})
        self.assertEqual([json.loads(call.args[1])["prompt.id"] for call in export.call_args_list],
                         ["first", "rejected", "last"])

    @patch("src.sender.export_record")
    def test_flush_reaches_pending_turn_after_a_full_batch_of_rejections(self, export):
        with self.managed(), patch.object(sender, "BATCH_SIZE", 2):
            for prompt in ("bad-1", "bad-2", "good"):
                outbox.queue_turn(self.home, TOKEN, "session", prompt, {}, {})
            export.side_effect = [ExportRejected(), ExportRejected(), None]
            self.assertEqual(sender.flush(self.home), 1)
            self.assertEqual(outbox.queue_status(self.home), {"pending": 0, "rejected": 2})

    @patch("src.sender.export_record")
    def test_classifier_ticket_overrides_branch_ticket(self, export):
        with self.managed():
            outbox.queue_turn(
                self.home, TOKEN, "session", "prompt",
                {"branch": "feature/ACME-1", "ticket": "ACME-1"},
                {"ticket_id": "ACME-2", "hooks_ran": "false", "classifier_ran": "true"},
            )
            self.assertEqual(sender.flush(self.home), 1)
        _, payload, _ = export.call_args.args
        state = json.loads(json.loads(payload)["state"])
        self.assertEqual(state["tags"], {"ticket_id": "ACME-2", "hooks_ran": "true"})
        self.assertNotIn("classifier_ran", state)

    @patch("src.sender.export_record")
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
                    _, payload, _ = export.call_args.args
                    state = json.loads(json.loads(payload)["state"])
                    expected = {**github_tags, **classifier_tags} if number == 7 else classifier_tags
                    self.assertEqual(state["tags"], {**expected, "hooks_ran": "true"})

    @patch("src.sender.export_record")
    def test_transient_github_failure_preserves_pending_lookup_for_retry(self, export):
        github_tags = {
            "pull_request_id": "org/core#7",
            "pull_request_url": "https://github.com/org/core/pull/7",
            "pull_request_provider": "github",
        }
        facts = {"repository": "github.com/org/core", "branch": "feature"}
        outbox.queue_turn(self.home, TOKEN, "session", "prompt", facts, {})
        with self.managed(), patch.object(sender, "github_pr_tags", side_effect=[None, github_tags]) as lookup, patch(
            "src.sender.time.time", return_value=100
        ) as now:
            export.side_effect = [ExportUnavailable(retry_after=0), None]
            self.assertEqual(sender.flush(self.home), 0)
            now.return_value = 110
            self.assertEqual(sender.flush(self.home), 1)
        self.assertEqual(lookup.call_count, 2)
        _, data, _ = export.call_args.args
        payload = json.loads(data)
        self.assertNotIn("pending_github_pr", payload)
        state = json.loads(payload["state"])
        self.assertEqual(state["tags"], {**github_tags, "hooks_ran": "true"})

    @patch("src.sender.export_record")
    def test_continued_turn_supersedes_pending_row_and_keeps_identical_retries_idempotent(self, export):
        with self.managed():
            outbox.queue_turn(
                self.home, TOKEN, "session", "prompt",
                {"branch": "main", "commit": "aaa"}, {"purpose": "research"},
            )
            # Identical retry is a no-op even when time advances.
            outbox.queue_turn(
                self.home, TOKEN, "session", "prompt",
                {"branch": "main", "commit": "aaa"}, {"purpose": "research"},
            )
            self.assertEqual(outbox.queue_status(self.home), {"pending": 1, "rejected": 0})
            # Changed snapshot/tags supersedes the pending row in place with revision 1.
            outbox.queue_turn(
                self.home, TOKEN, "session", "prompt",
                {"branch": "feature/VAN-9", "commit": "bbb", "ticket": "VAN-9"},
                {"purpose": "development"},
                classifier_ran=True,
            )
            self.assertEqual(outbox.queue_status(self.home), {"pending": 1, "rejected": 0})
            self.assertEqual(sender.flush(self.home), 1)
            self.assertEqual(sender.flush(self.home), 0)
        export.assert_called_once()
        payload = json.loads(export.call_args.args[1])
        self.assertEqual(payload["revision"], 1)
        self.assertEqual(payload["event_id"], outbox._turn_event_id("session", "prompt", 1))
        state = json.loads(payload["state"])
        self.assertEqual(state["git"][0]["facts"]["branch"], "feature/VAN-9")
        self.assertEqual(state["git"][0]["facts"]["head"], "bbb")
        self.assertEqual(state["tags"], {
            "ticket_id": "VAN-9", "purpose": "development", "hooks_ran": "true", "classifier_ran": "true",
        })

    @patch("src.sender.export_record")
    def test_continued_turn_emits_next_revision_after_send_and_deduplicates_repeats(self, export):
        with self.managed():
            outbox.queue_turn(self.home, TOKEN, "session", "prompt", {"commit": "aaa"}, {"purpose": "research"})
            self.assertEqual(sender.flush(self.home), 1)
            # Identical retry after send does not emit a new revision.
            outbox.queue_turn(self.home, TOKEN, "session", "prompt", {"commit": "aaa"}, {"purpose": "research"})
            self.assertEqual(outbox.queue_status(self.home), {"pending": 0, "rejected": 0})
            # Changed snapshot after send emits revision 2 with a distinct event_id.
            outbox.queue_turn(self.home, TOKEN, "session", "prompt", {"commit": "bbb"}, {"purpose": "development"})
            outbox.queue_turn(self.home, TOKEN, "session", "prompt", {"commit": "bbb"}, {"purpose": "development"})
            self.assertEqual(outbox.queue_status(self.home), {"pending": 1, "rejected": 0})
            self.assertEqual(sender.flush(self.home), 1)
            self.assertEqual(sender.flush(self.home), 0)
        self.assertEqual(export.call_count, 2)
        first = json.loads(export.call_args_list[0].args[1])
        second = json.loads(export.call_args_list[1].args[1])
        self.assertEqual((first["revision"], second["revision"]), (1, 2))
        self.assertNotEqual(first["event_id"], second["event_id"])
        self.assertEqual(first["prompt.id"], second["prompt.id"])
        self.assertEqual(json.loads(second["state"])["tags"], {"purpose": "development", "hooks_ran": "true"})

    @patch("src.sender.export_record")
    def test_continued_turn_emits_next_revision_when_sender_is_active(self, export):
        with self.managed():
            outbox.queue_turn(self.home, TOKEN, "session", "prompt", {"commit": "aaa"}, {"purpose": "research"})
            with outbox.sender_lock(self.home) as acquired:
                self.assertTrue(acquired)
                outbox.queue_turn(self.home, TOKEN, "session", "prompt", {"commit": "bbb"}, {"purpose": "development"})
            self.assertEqual(outbox.queue_status(self.home), {"pending": 2, "rejected": 0})
            self.assertEqual(sender.flush(self.home), 2)
        revisions = [json.loads(call.args[1])["revision"] for call in export.call_args_list]
        self.assertEqual(revisions, [1, 2])

    @patch("src.sender.export_record")
    def test_flush_prunes_expired_rejected_stale_pending_and_sent_rows(self, export):
        base_ns = 1_000_000_000_000_000_000
        lifetime_ns = sender.RECEIPT_LIFETIME_SECONDS * 1_000_000_000
        with self.managed():
            with patch("src.outbox.time.time_ns", return_value=base_ns):
                outbox.queue_turn(self.home, TOKEN, "session", "old-sent", {}, {})
                outbox.queue_turn(self.home, TOKEN, "session", "old-rejected", {}, {})
                outbox.queue_turn(self.home, TOKEN, "session", "old-pending", {}, {})
            export.side_effect = [None, ExportRejected(), ExportUnavailable(retry_after=0)]
            with patch("src.sender.time.time_ns", return_value=base_ns), patch("src.sender.time.time", return_value=100):
                self.assertEqual(sender.flush(self.home), 1)
            self.assertEqual(outbox.queue_status(self.home), {"pending": 1, "rejected": 1})

            recent_ns = base_ns + lifetime_ns - 60 * 1_000_000_000
            with patch("src.outbox.time.time_ns", return_value=recent_ns):
                outbox.queue_turn(self.home, TOKEN, "session", "fresh-rejected", {}, {})
            export.side_effect = [ExportRejected()]
            # Advance past the lifetime of the old rows while keeping fresh-rejected within lifetime.
            now_ns = base_ns + lifetime_ns + 1
            with patch("src.sender.time.time_ns", return_value=now_ns), patch("src.sender.time.time", return_value=1000):
                self.assertEqual(sender.flush(self.home), 0)
            self.assertEqual(outbox.queue_status(self.home), {"pending": 0, "rejected": 1})
            with outbox.outbox(self.home) as connection:
                remaining_events = [row[0] for row in connection.execute("SELECT event_id FROM events").fetchall()]
                remaining_revisions = [row[0] for row in connection.execute("SELECT prompt_id FROM turn_revisions").fetchall()]
            self.assertEqual(remaining_events, [outbox._turn_event_id("session", "fresh-rejected", 1)])
            self.assertEqual(remaining_revisions, ["fresh-rejected"])

    def forget_revisions(self):
        # Simulate rows queued by a plugin version that predates turn_revisions.
        with outbox.outbox(self.home) as connection:
            connection.execute("DELETE FROM turn_revisions")

    @patch("src.sender.export_record")
    def test_changed_legacy_pending_row_is_superseded_in_place(self, export):
        with self.managed():
            outbox.queue_turn(self.home, TOKEN, "session", "prompt", {"commit": "aaa"}, {"purpose": "research"})
            self.forget_revisions()
            outbox.queue_turn(self.home, TOKEN, "session", "prompt", {"commit": "aaa"}, {"purpose": "research"})
            outbox.queue_turn(self.home, TOKEN, "session", "prompt", {"commit": "bbb"}, {"purpose": "development"})
            self.assertEqual(outbox.queue_status(self.home), {"pending": 1, "rejected": 0})
            self.assertEqual(sender.flush(self.home), 1)
        payload = json.loads(export.call_args.args[1])
        self.assertEqual(payload["revision"], 1)
        self.assertEqual(json.loads(payload["state"])["git"][0]["facts"]["head"], "bbb")

    @patch("src.sender.export_record")
    def test_changed_legacy_sent_row_emits_next_revision(self, export):
        with self.managed():
            outbox.queue_turn(self.home, TOKEN, "session", "prompt", {"commit": "aaa"}, {"purpose": "research"})
            self.assertEqual(sender.flush(self.home), 1)
            self.forget_revisions()
            outbox.queue_turn(self.home, TOKEN, "session", "prompt", {"commit": "bbb"}, {"purpose": "development"})
            outbox.queue_turn(self.home, TOKEN, "session", "prompt", {"commit": "bbb"}, {"purpose": "development"})
            self.assertEqual(outbox.queue_status(self.home), {"pending": 1, "rejected": 0})
            self.assertEqual(sender.flush(self.home), 1)
        revisions = [json.loads(call.args[1])["revision"] for call in export.call_args_list]
        self.assertEqual(revisions, [1, 2])

    @patch("src.sender.export_record")
    def test_stop_failure_with_the_same_snapshot_is_not_a_new_revision(self, export):
        with self.managed():
            outbox.queue_turn(self.home, TOKEN, "session", "prompt", {"commit": "aaa"}, {"purpose": "research"})
            self.assertEqual(sender.flush(self.home), 1)
            outbox.queue_turn(
                self.home, TOKEN, "session", "prompt", {"commit": "aaa"}, {"purpose": "research"},
                capture_source="StopFailure",
            )
            self.assertEqual(outbox.queue_status(self.home), {"pending": 0, "rejected": 0})
        export.assert_called_once()

    def test_superseded_payload_is_committed_before_the_sender_lock_is_released(self):
        outbox.queue_turn(self.home, TOKEN, "session", "prompt", {"commit": "aaa"}, {})
        real_lock = outbox.sender_lock
        observed = []

        @contextmanager
        def observing_lock(home):
            with real_lock(home) as idle:
                yield idle
            # A sender could take the lock here and read the row.
            reader = sqlite3.connect(str(self.home / "vantage" / "attribution-outbox.sqlite3"))
            try:
                observed.append(reader.execute("SELECT payload FROM events").fetchone()[0])
            finally:
                reader.close()

        with patch("src.outbox.sender_lock", observing_lock):
            outbox.queue_turn(self.home, TOKEN, "session", "prompt", {"commit": "bbb"}, {})
        self.assertEqual(len(observed), 1)
        self.assertEqual(json.loads(json.loads(observed[0])["state"])["git"][0]["facts"]["head"], "bbb")
