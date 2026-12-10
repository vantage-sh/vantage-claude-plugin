import json
import os
import sqlite3
import subprocess
import tempfile
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from queue import Queue
from threading import Thread
from unittest.mock import patch

from src import outbox, sender
from src.attribution import connect, set_turn_attribution
from src.classifier import classifier_state
from src.endpoints import INGEST_ENDPOINT_ENV
from src.hooks import hook

TOKEN = "vntg_ti_test.attribution.signature"

class Receiver(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/plugins/classifier":
            self.send_error(404)
        elif self.headers.get("Authorization") != f"Bearer {TOKEN}":
            self.send_error(401)
        else:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"classifier_markdown": "# Team classifier"}')

    def do_POST(self):
        if self.path != "/v1/logs":
            self.send_error(404)
            return
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.requests.put((self.headers.get("Authorization"), body))
        self.send_response(self.server.status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass

class TurnDeliveryTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        self.receiver = HTTPServer(("127.0.0.1", 0), Receiver)
        self.receiver.status = 200
        self.receiver.requests = Queue()
        self.addCleanup(self.receiver.server_close)
        thread = Thread(target=self.receiver.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.receiver.shutdown)
        os.environ["VANTAGE_CLAUDE_INGEST_TOKEN"] = TOKEN
        os.environ[INGEST_ENDPOINT_ENV] = f"http://127.0.0.1:{self.receiver.server_port}/v1/logs"
        os.environ["VANTAGE_CLASSIFIER_ENDPOINT"] = f"http://127.0.0.1:{self.receiver.server_port}/plugins/classifier"
        os.environ.pop("VANTAGE_CLASSIFIER_TOKEN", None)
        report = patch("src.sender.report_error")
        self.report_error = report.start()
        self.addCleanup(report.stop)

        self.repo = self.home / "core"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.commit()
        self.head = self.git("rev-parse", "HEAD")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True).strip()

    def commit(self):
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                 "-c", "commit.gpgsign=false", "commit", "-qm", "fixture", "--allow-empty")

    def receive(self):
        authorization, body = self.receiver.requests.get(timeout=10)
        self.assertEqual(authorization, f"Bearer {TOKEN}")
        records = json.loads(body)["resourceLogs"][0]["scopeLogs"][0]["logRecords"]
        self.assertEqual(len(records), 1)
        fields = {item["key"]: next(iter(item["value"].values())) for item in records[0]["attributes"]}
        return fields, body

    @patch("src.hooks.start_sender")
    @patch("src.hooks.classifier_state", return_value={"credential": "managed", "markdown": "# Classifier"})
    def test_stop_sends_completed_tags_once_and_excludes_hook_content(self, _classifier, wake):
        prompt_id = "550e8400-e29b-41d4-a716-446655440000"
        hook(self.home, {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "session",
            "prompt_id": prompt_id,
            "cwd": str(self.repo),
        })
        set_turn_attribution(self.home, "session", prompt_id, {"ticket": "EXAMPLE-123"})
        payload = {
            "hook_event_name": "Stop",
            "session_id": "session",
            "prompt_id": prompt_id,
            "last_assistant_message": "private response",
            "transcript_path": "/private/transcript.jsonl",
        }
        hook(self.home, {
            "hook_event_name": "UserPromptSubmit", "session_id": "session",
            "prompt_id": "next-prompt", "cwd": str(self.repo),
        })
        pending_at_launch = []
        wake.side_effect = lambda home: pending_at_launch.append(outbox.queue_status(home)["pending"])
        hook(self.home, {**payload, "prompt_id": "stale-prompt"})
        hook(self.home, {**payload, "prompt_id": None})
        self.assertEqual(outbox.queue_status(self.home)["pending"], 0)
        hook(self.home, payload)
        hook(self.home, payload)
        self.assertEqual(pending_at_launch, [0, 1, 1])
        self.assertEqual(outbox.queue_status(self.home)["pending"], 1)
        self.assertEqual(sender.flush(self.home), 1)
        hook(self.home, payload)
        self.assertEqual(sender.flush(self.home), 0)
        event, body = self.receive()
        self.assertTrue(self.receiver.requests.empty())
        for private in (TOKEN, payload["last_assistant_message"], payload["transcript_path"]):
            self.assertNotIn(private.encode(), body)
        self.assertEqual(event["prompt.id"], prompt_id)
        self.assertEqual(event["turn.id"], prompt_id)
        self.assertEqual(event["agent"], "claude_code")
        state = json.loads(event["state"])
        self.assertEqual(state["tags"], {
            "ticket": "EXAMPLE-123", "hooks_ran": "true", "classifier_ran": "true",
        })
        self.assertIs(state["hooks_ran"], True)
        self.assertIs(state["classifier_ran"], True)
        self.assertEqual(state["git"][0]["facts"]["branch"], "main")
        self.assertEqual(state["git"][0]["facts"]["repository"], "core")

    @patch("src.hooks.start_sender")
    def test_stop_exports_git_context_for_a_turn_without_a_classifier(self, _wake):
        reference = {"session_id": "session", "prompt_id": "prompt"}
        self.assertIsNone(hook(self.home, {
            **reference, "hook_event_name": "UserPromptSubmit", "cwd": str(self.repo),
        }))
        hook(self.home, {**reference, "hook_event_name": "Stop"})
        self.assertEqual(sender.flush(self.home), 1)
        fields, _ = self.receive()
        state = json.loads(fields["state"])
        self.assertEqual(state["tags"], {"hooks_ran": "true"})
        self.assertIs(state["hooks_ran"], True)
        self.assertNotIn("classifier_ran", state)
        self.assertEqual(state["git"][0]["facts"]["branch"], "main")
        self.assertEqual(state["git"][0]["facts"]["head"], self.head)

    @patch("src.hooks.start_sender")
    def test_stop_attributes_a_pr_opened_during_the_turn(self, _wake):
        reference = {"session_id": "session", "prompt_id": "prompt"}
        self.git("remote", "add", "origin", "git@github.com:org/core.git")
        hook(self.home, {**reference, "hook_event_name": "UserPromptSubmit", "cwd": str(self.repo)})
        self.git("checkout", "-qb", "feature")
        self.commit()
        head = self.git("rev-parse", "HEAD")
        responses = [
            {"fork": False, "full_name": "org/core", "parent": None},
            [{
                "number": 7, "repo": "org/core", "ref": "feature", "sha": head,
                "state": "open", "created_at": "2026-11-04T10:00:00Z", "title": "Fix attribution lookup",
            }],
        ]
        run = subprocess.run
        github_calls = []

        def run_with_fixture_github(command, **kwargs):
            if command[0] != "gh":
                return run(command, **kwargs)
            github_calls.append(command)
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(responses[len(github_calls) - 1]))

        with patch.object(subprocess, "run", side_effect=run_with_fixture_github):
            hook(self.home, {**reference, "hook_event_name": "Stop", "cwd": str(self.repo)})
            self.assertEqual(github_calls, [])
            self.receiver.status = 503
            self.assertEqual(sender.flush(self.home), 0)
            self.assertEqual(len(github_calls), 2)
            self.assertIn("head=org:feature", github_calls[-1])
            self.assertIn("title", github_calls[-1][-1])
            self.receiver.status = 200
            with patch("src.sender.time.time", return_value=time.time() + 60):
                self.assertEqual(sender.flush(self.home), 1)
            self.assertEqual(len(github_calls), 2)

        payload, first_body = self.receive()
        _, retry_body = self.receive()
        self.assertEqual(retry_body, first_body)
        self.assertNotIn("pending_github_pr", payload)
        state = json.loads(payload["state"])
        self.assertEqual(state["tags"], {
            "hooks_ran": "true",
            "pull_request_id": "org/core#7",
            "pull_request_url": "https://github.com/org/core/pull/7",
            "pull_request_provider": "github",
            "pull_request_opened_at": "2026-11-04T10:00:00Z",
            "pull_request_title": "Fix attribution lookup",
        })
        facts = state["git"][0]["facts"]
        self.assertEqual(facts["repository"], "github.com/org/core")
        self.assertEqual(facts["branch"], "feature")
        self.assertEqual(facts["head"], head)

    def test_session_start_delivers_a_turn_left_pending_by_a_previous_session(self):
        reference = {"session_id": "previous-session", "prompt_id": "pending-turn"}
        hook(self.home, {**reference, "hook_event_name": "UserPromptSubmit", "cwd": str(self.repo)})
        with patch("src.hooks.start_sender"):
            hook(self.home, {**reference, "hook_event_name": "Stop"})

        with patch.dict(os.environ, {
            "VANTAGE_CLASSIFIER_TOKEN": "vntg_cr_legacy.local.signature",
            "VANTAGE_CLAUDE_INGEST_TOKEN": f" {TOKEN} ",
        }):
            hook(self.home, {"hook_event_name": "SessionStart", "session_id": "next-session"})
            self.assertEqual(classifier_state(self.home)["markdown"], "# Team classifier")
        fields, _ = self.receive()
        self.assertEqual(fields["session.id"], reference["session_id"])
        self.assertEqual(fields["prompt.id"], reference["prompt_id"])
        # Let the detached process finish its transaction before removing its temporary home.
        deadline = time.monotonic() + 5
        while outbox.queue_status(self.home)["pending"] and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(outbox.queue_status(self.home)["pending"], 0)

    @patch("src.hooks.start_sender")
    def test_delayed_stop_keeps_superseded_turn_git_observation(self, _wake):
        self.git("checkout", "-qb", "feature/OLD-123")
        hook(self.home, {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "session",
            "prompt_id": "turn-a",
            "cwd": str(self.repo),
        })
        self.git("checkout", "-qb", "feature/NEW-456")
        hook(self.home, {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "session",
            "prompt_id": "turn-b",
            "cwd": str(self.repo),
        })
        hook(self.home, {
            "hook_event_name": "Stop",
            "session_id": "session",
            "prompt_id": "turn-a",
            "cwd": str(self.repo),
        })
        self.assertEqual(sender.flush(self.home), 1)
        fields, _ = self.receive()
        state = json.loads(fields["state"])
        self.assertEqual(state["git"][0]["facts"]["branch"], "feature/OLD-123")
        self.assertEqual(state["tags"], {"ticket_id": "OLD-123", "hooks_ran": "true"})

    @patch("src.hooks.start_sender")
    @patch("src.hooks.classifier_state", return_value={"credential": "managed", "markdown": "# Classifier"})
    def test_hooks_upgrade_legacy_turns_database_without_losing_data(self, _classifier, _wake):
        database = self.home / "vantage" / "turns.sqlite3"
        database.parent.mkdir()
        legacy = sqlite3.connect(str(database))
        try:
            legacy.executescript("""
                CREATE TABLE turns (
                    session_id TEXT PRIMARY KEY, turn_id TEXT NOT NULL, scope TEXT NOT NULL,
                    classifier TEXT NOT NULL, observation TEXT NOT NULL, tags TEXT
                );
                CREATE TABLE previous_turns (
                    session_id TEXT NOT NULL, turn_id TEXT NOT NULL, observation TEXT NOT NULL,
                    tags TEXT, superseded_at INTEGER NOT NULL, PRIMARY KEY (session_id, turn_id)
                );
            """)
            with legacy:
                legacy.execute(
                    "INSERT INTO turns VALUES (?, ?, ?, ?, ?, ?)",
                    ("active", "old-active", "repo", "rev", "{}", json.dumps({"purpose": "research"})),
                )
                legacy.execute(
                    "INSERT INTO previous_turns VALUES (?, ?, ?, ?, ?)",
                    ("session", "old-turn", "{}", json.dumps({"purpose": "development"}), int(time.time())),
                )
        finally:
            legacy.close()

        hook(self.home, {"hook_event_name": "Stop", "session_id": "session", "prompt_id": "old-turn"})
        hook(self.home, {"hook_event_name": "Stop", "session_id": "active", "prompt_id": "old-active"})
        submit = {
            "hook_event_name": "UserPromptSubmit", "session_id": "session",
            "prompt_id": "new-turn", "cwd": str(self.repo),
        }
        hook(self.home, submit)
        set_turn_attribution(self.home, "session", "new-turn", {})
        hook(self.home, {**submit, "hook_event_name": "Stop"})
        reused_submit = {**submit, "prompt_id": "reused-turn"}
        hook(self.home, reused_submit)
        hook(self.home, {**reused_submit, "hook_event_name": "Stop"})
        self.assertEqual(sender.flush(self.home), 4)

        states = [json.loads(self.receive()[0]["state"]) for _ in range(4)]
        self.assertEqual(states[0]["tags"], {"purpose": "development", "hooks_ran": "true"})
        self.assertNotIn("classifier_ran", states[0])
        self.assertEqual(states[1]["tags"], {"purpose": "research", "hooks_ran": "true"})
        self.assertNotIn("classifier_ran", states[1])
        self.assertEqual(states[2]["tags"], {"hooks_ran": "true", "classifier_ran": "true"})
        self.assertIs(states[2]["classifier_ran"], True)
        self.assertEqual(states[3]["tags"], {"hooks_ran": "true", "classifier_ran": "true"})
        self.assertIs(states[3]["classifier_ran"], True)
        with connect(self.home) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 1)

    @patch("src.hooks.start_sender")
    @patch("src.hooks.classifier_state", return_value={"credential": "managed", "markdown": "# Classifier"})
    def test_continued_turn_supersedes_pending_and_revises_after_flush(self, _classifier, _wake):
        reference = {"session_id": "session", "prompt_id": "continued-turn"}
        hook(self.home, {**reference, "hook_event_name": "UserPromptSubmit", "cwd": str(self.repo)})
        set_turn_attribution(self.home, "session", "continued-turn", {"purpose": "research"})
        hook(self.home, {**reference, "hook_event_name": "Stop", "cwd": str(self.repo)})
        # Another hook tells Claude to continue; branch and tags update before flush.
        self.git("checkout", "-qb", "feature/VAN-42")
        self.commit()
        head_1 = self.git("rev-parse", "HEAD")
        set_turn_attribution(self.home, "session", "continued-turn", {"purpose": "development"})
        hook(self.home, {**reference, "hook_event_name": "Stop", "cwd": str(self.repo)})
        self.assertEqual(outbox.queue_status(self.home), {"pending": 1, "rejected": 0})
        self.assertEqual(sender.flush(self.home), 1)

        first, _ = self.receive()
        self.assertEqual(first["revision"], "1")
        first_state = json.loads(first["state"])
        self.assertEqual(first_state["git"][0]["facts"]["branch"], "feature/VAN-42")
        self.assertEqual(first_state["git"][0]["facts"]["head"], head_1)
        self.assertEqual(first_state["tags"], {
            "ticket_id": "VAN-42", "purpose": "development", "hooks_ran": "true", "classifier_ran": "true",
        })

        # Identical Stop after flush is ignored; a new commit emits revision 2.
        hook(self.home, {**reference, "hook_event_name": "Stop", "cwd": str(self.repo)})
        self.assertEqual(sender.flush(self.home), 0)
        self.commit()
        head_2 = self.git("rev-parse", "HEAD")
        hook(self.home, {**reference, "hook_event_name": "Stop", "cwd": str(self.repo)})
        hook(self.home, {**reference, "hook_event_name": "Stop", "cwd": str(self.repo)})
        self.assertEqual(sender.flush(self.home), 1)

        second, _ = self.receive()
        self.assertTrue(self.receiver.requests.empty())
        self.assertEqual(second["revision"], "2")
        self.assertNotEqual(first["event_id"], second["event_id"])
        self.assertEqual(second["prompt.id"], "continued-turn")
        second_state = json.loads(second["state"])
        self.assertEqual(second_state["git"][0]["facts"]["head"], head_2)

    @patch("src.hooks.start_sender")
    @patch("src.hooks.classifier_state", return_value={"credential": "managed", "markdown": "# Classifier"})
    def test_stop_failure_queues_accumulated_attribution(self, _classifier, _wake):
        hook(self.home, {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "session",
            "prompt_id": "errored-with-id",
            "cwd": str(self.repo),
        })
        set_turn_attribution(self.home, "session", "errored-with-id", {"purpose": "debugging"})
        hook(self.home, {
            "hook_event_name": "StopFailure",
            "session_id": "session",
            "prompt_id": "errored-with-id",
            "cwd": str(self.repo),
            "error": "rate_limit",
        })
        hook(self.home, {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "session-no-prompt-id",
            "prompt_id": "errored-active",
            "cwd": str(self.repo),
        })
        set_turn_attribution(self.home, "session-no-prompt-id", "errored-active", {"purpose": "research"})
        hook(self.home, {
            "hook_event_name": "StopFailure",
            "session_id": "session-no-prompt-id",
            "cwd": str(self.repo),
            "error": "api_error",
        })
        self.assertEqual(sender.flush(self.home), 2)

        first, _ = self.receive()
        second, _ = self.receive()
        self.assertEqual(first["prompt.id"], "errored-with-id")
        self.assertEqual(first["vantage.capture.source"], "StopFailure")
        self.assertEqual(json.loads(first["state"])["tags"], {
            "purpose": "debugging", "hooks_ran": "true", "classifier_ran": "true",
        })
        self.assertEqual(second["prompt.id"], "errored-active")
        self.assertEqual(second["vantage.capture.source"], "StopFailure")
        self.assertEqual(json.loads(second["state"])["tags"], {
            "purpose": "research", "hooks_ran": "true", "classifier_ran": "true",
        })

    @patch("src.hooks.start_sender")
    @patch("src.hooks.classifier_state", return_value={"credential": "managed", "markdown": "# Classifier"})
    def test_stop_failure_without_prompt_id_does_not_reemit_completed_turn(self, _classifier, _wake):
        hook(self.home, {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "session",
            "prompt_id": "completed-turn",
            "cwd": str(self.repo),
        })
        set_turn_attribution(self.home, "session", "completed-turn", {"purpose": "development"})
        hook(self.home, {
            "hook_event_name": "Stop",
            "session_id": "session",
            "prompt_id": "completed-turn",
            "cwd": str(self.repo),
        })
        self.assertEqual(sender.flush(self.home), 1)
        first, _ = self.receive()
        self.assertEqual(first["vantage.capture.source"], "Stop")

        # Even if Git state changes later, a StopFailure without prompt_id must not revise the previous completed turn.
        self.commit()
        hook(self.home, {
            "hook_event_name": "StopFailure",
            "session_id": "session",
            "cwd": str(self.repo),
            "error": "api_error",
        })
        self.assertEqual(outbox.queue_status(self.home), {"pending": 0, "rejected": 0})
        self.assertEqual(sender.flush(self.home), 0)
        self.assertTrue(self.receiver.requests.empty())
