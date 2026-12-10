import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
from pathlib import Path
from queue import Queue
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from . import __main__ as cli_main
from . import diagnostics, outbox, sender
from .classifier import VantageHTTPError, refresh_classifier
from .endpoints import INGEST_ENDPOINT_ENV
from .otel import ExportRejected, ExportUnavailable

ROOT = Path(__file__).resolve().parents[1]

TOKEN = "vntg_ti_test.diagnostics.signature"
CLASSIFIER_TOKEN = "vntg_cr_test.classifier.signature"

class FakeResponse:
    def __init__(self, status=200, body=b"{}"):
        self.status = status
        self._body = body

    def read(self, _limit=-1):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

class DiagnosticsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("VANTAGE_CLAUDE_INGEST_TOKEN", None)
        os.environ.pop(INGEST_ENDPOINT_ENV, None)
        os.environ.pop("VANTAGE_CLASSIFIER_TOKEN", None)

    def test_report_error_skips_without_valid_ingest_token(self):
        with patch("src.diagnostics.start_background") as start:
            self.assertFalse(diagnostics.report_error(self.home, "classifier_fetch_failed", "configuration"))
            start.assert_not_called()

    def test_report_error_sends_otlp_json_and_throttles_repeats(self):
        opener = MagicMock()
        opener.open.return_value = FakeResponse()
        with patch.dict(os.environ, {"VANTAGE_CLAUDE_INGEST_TOKEN": TOKEN}), patch(
            "src.diagnostics.urllib.request.build_opener", return_value=opener
        ), patch("src.diagnostics.start_background") as start:
            for expected in (True, False):
                self.assertEqual(diagnostics.report_error(
                    self.home, "classifier_fetch_failed", "configuration", hook="SessionStart", http_status=502,
                ), expected)
            opener.open.assert_not_called()
            start.assert_called_once()
            module, payload = start.call_args.args
            self.assertEqual(module, "src.diagnostics")
            self.assertNotIn(TOKEN, payload)
            self.assertTrue(diagnostics.send_diagnostic(payload.encode("utf-8")))

        request = opener.open.call_args.args[0]
        self.assertEqual(opener.open.call_args.kwargs["timeout"], diagnostics.REQUEST_TIMEOUT_SECONDS)
        self.assertEqual(request.full_url, "https://ingest.vantage.sh/v1/diagnostics/logs")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {TOKEN}")
        self.assertEqual(request.get_header("Content-type"), "application/json")

        payload = json.loads(request.data)
        resource_attrs = {
            item["key"]: item["value"]
            for item in payload["resourceLogs"][0]["resource"]["attributes"]
        }
        self.assertEqual(resource_attrs["service.name"], {"stringValue": "vantage-claude-plugin"})
        self.assertEqual(resource_attrs["process.runtime.name"], {"stringValue": "python"})
        self.assertIn("process.runtime.version", resource_attrs)

        record = payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
        self.assertEqual(record["severityText"], "ERROR")
        self.assertEqual(record["severityNumber"], 17)
        self.assertNotIn("body", record)
        record_attrs = {item["key"]: item["value"] for item in record["attributes"]}
        self.assertEqual(record_attrs["event.name"], {"stringValue": "plugin.error"})
        self.assertEqual(record_attrs["error.type"], {"stringValue": "classifier_fetch_failed"})
        self.assertEqual(record_attrs["vantage.component"], {"stringValue": "configuration"})
        self.assertEqual(record_attrs["vantage.hook"], {"stringValue": "SessionStart"})
        self.assertEqual(record_attrs["http.response.status_code"], {"intValue": "502"})

    def test_send_diagnostic_handles_transport_error(self):
        opener = MagicMock()
        response_body = BytesIO()
        opener.open.side_effect = HTTPError(
            "https://ingest.vantage.sh/v1/diagnostics/logs", 503, "Service Unavailable", {}, response_body
        )
        with patch.dict(os.environ, {"VANTAGE_CLAUDE_INGEST_TOKEN": TOKEN}), patch(
            "src.diagnostics.urllib.request.build_opener", return_value=opener
        ):
            self.assertFalse(diagnostics.send_diagnostic(b"{}"))
        self.assertTrue(response_body.closed)

    def test_concurrent_callers_claim_each_interval_once(self):
        callers = 12
        barrier = threading.Barrier(callers)

        def claim(now):
            barrier.wait(timeout=10)
            return diagnostics.should_send(self.home, "same-key", now)

        expires_at = 100 + diagnostics.THROTTLE_SECONDS
        with ThreadPoolExecutor(max_workers=callers) as pool:
            for now, expected in ((100, 1), (expires_at - 1, 0), (expires_at, 1)):
                self.assertEqual(sum(pool.map(claim, [now] * callers)), expected)

    def test_unavailable_throttle_skips_delivery(self):
        (self.home / "vantage").touch()
        with patch.dict(os.environ, {"VANTAGE_CLAUDE_INGEST_TOKEN": TOKEN}), patch(
            "src.diagnostics.start_background"
        ) as start:
            self.assertFalse(diagnostics.report_error(self.home, "local_state_error", "attribution"))
            start.assert_not_called()

    def test_worker_launch_failure_is_best_effort(self):
        with patch.dict(os.environ, {"VANTAGE_CLAUDE_INGEST_TOKEN": TOKEN}), patch(
            "src.diagnostics.start_background", side_effect=OSError()
        ):
            self.assertFalse(diagnostics.report_error(self.home, "local_state_error", "attribution"))

    def test_refresh_classifier_reports_http_failure(self):
        with patch.dict(os.environ, {"VANTAGE_CLASSIFIER_TOKEN": CLASSIFIER_TOKEN}), patch(
            "src.classifier.get_json", side_effect=VantageHTTPError(503)
        ), patch("src.classifier.report_error") as report:
            refresh_classifier(self.home)
        report.assert_called_once_with(
            self.home,
            "classifier_fetch_failed",
            "configuration",
            hook="SessionStart",
            http_status=503,
        )

    def test_background_worker_delivers_diagnostic_over_http(self):
        received = Queue()

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers["Content-Length"])
                received.put((self.path, self.headers.get("Authorization"), self.rfile.read(length)))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *_args):
                pass

        payload = diagnostics.encode_diagnostic_log("ingest_unavailable", "attribution_sender", http_status=503)
        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            try:
                env = {
                    **os.environ,
                    "VANTAGE_CLAUDE_INGEST_TOKEN": TOKEN,
                    INGEST_ENDPOINT_ENV: f"http://127.0.0.1:{server.server_port}/v1/logs",
                }
                launcher = (
                    "import runpy, sys; "
                    "sys.path.insert(0, sys.argv.pop(1)); "
                    "runpy.run_module(sys.argv.pop(1), run_name='__main__', alter_sys=True)"
                )
                subprocess.run(
                    [sys.executable, "-I", "-B", "-c", launcher, str(ROOT), "src.diagnostics", payload.decode("utf-8")],
                    env=env, check=True, timeout=10,
                )
            finally:
                server.shutdown()
                thread.join()

        path, auth, body = received.get(timeout=5)
        self.assertEqual(path, "/v1/diagnostics/logs")
        self.assertEqual(auth, f"Bearer {TOKEN}")
        record = json.loads(body)["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
        attrs = {item["key"]: item["value"] for item in record["attributes"]}
        self.assertEqual(attrs["error.type"], {"stringValue": "ingest_unavailable"})
        self.assertEqual(attrs["http.response.status_code"], {"intValue": "503"})

    def test_export_failures_commit_before_reporting(self):
        def queue_another_turn(home, *_args, **_kwargs):
            outbox.queue_turn(home, TOKEN, "session", "next-turn", {}, {})

        failures = (
            (ExportUnavailable(http_status=429), "ingest_unavailable", {"pending": 2, "rejected": 0}),
            (ExportRejected(http_status=400), "ingest_rejected", {"pending": 1, "rejected": 1}),
        )
        for error, code, counts in failures:
            home = self.home / code
            with self.subTest(code=code), patch.dict(os.environ, {"VANTAGE_CLAUDE_INGEST_TOKEN": TOKEN}):
                outbox.queue_turn(home, TOKEN, "session", "first-turn", {}, {})
                with patch("src.sender.export_record", side_effect=error), patch(
                    "src.sender.report_error",
                    side_effect=queue_another_turn,
                ) as report:
                    self.assertEqual(sender.flush(home), 0)
                report.assert_called_once_with(home, code, "attribution_sender", http_status=error.http_status)
                self.assertEqual(outbox.queue_status(home), counts)

    def test_unhandled_hook_exception_reports_diagnostic_and_fails_open(self):
        from io import StringIO

        payload = json.dumps({"hook_event_name": "Stop", "session_id": "s", "prompt_id": "p"})
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home)}), patch.object(
            sys, "argv", ["cli", "Stop"]
        ), patch.object(sys, "stdin", StringIO(payload)), patch(
            "src.hooks.hook", side_effect=RuntimeError("boom")
        ), patch("src.diagnostics.report_error") as report:
            self.assertEqual(cli_main.main(), 0)
        report.assert_called_once_with(self.home.resolve(), "local_state_error", "attribution", hook="Stop")

if __name__ == "__main__":
    unittest.main()
