import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.attribution import set_turn_attribution
from src.classifier import VantageHTTPError, classifier_state, refresh_classifier
from src.endpoints import (
    CLASSIFIER_ENDPOINT_ENV,
    DEFAULT_CLASSIFIER_ENDPOINT,
    INGEST_ENDPOINT_ENV,
)
from src.hooks import hook
from src.runtime import SetupError

ROOT = Path(__file__).resolve().parents[1]
INGEST_TOKEN = "vntg_ti_example.test.signature"

def expand_manifest_value(value):
    """Expand ${VAR} and ${VAR:-default} the way Claude Code does for .mcp.json."""
    environment = {**os.environ, "CLAUDE_PLUGIN_ROOT": str(ROOT)}
    return re.sub(
        r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}",
        lambda match: environment.get(match.group(1)) or match.group(2) or "",
        value,
    )

class ClaudeEntrypointTest(unittest.TestCase):
    def setUp(self):
        isolated_env = patch.dict(os.environ)
        isolated_env.start()
        self.addCleanup(isolated_env.stop)
        for key in ("VANTAGE_CLAUDE_INGEST_TOKEN", CLASSIFIER_ENDPOINT_ENV, INGEST_ENDPOINT_ENV):
            os.environ.pop(key, None)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)
        for target in ("src.hooks.start_sender", "src.classifier.report_error"):
            mocked = patch(target)
            mocked.start()
            self.addCleanup(mocked.stop)

    @unittest.skipIf(os.name == "nt", "POSIX shell hook manifest")
    def test_declared_hooks_fail_open_for_invalid_input_and_unavailable_state(self):
        root = json.loads((ROOT / ".claude-plugin/marketplace.json").read_text())["plugins"][0]
        plugin_root = ROOT / root["source"]
        plugin = json.loads((plugin_root / ".claude-plugin/plugin.json").read_text())
        self.assertEqual(root["name"], plugin["name"])
        rules = json.loads((plugin_root / "hooks.json").read_text())["hooks"]
        self.assertEqual(set(rules), {"SessionStart", "UserPromptSubmit", "Stop", "StopFailure"})
        bad_home = self.home / "not-a-directory"
        bad_home.touch()
        env = {**os.environ, "LC_ALL": "C", "CLAUDE_PLUGIN_ROOT": str(plugin_root), "CLAUDE_CONFIG_DIR": str(bad_home),
               "VANTAGE_CLAUDE_INGEST_TOKEN": "vntg_ti_fixture.local.signature",
               CLASSIFIER_ENDPOINT_ENV: "invalid", INGEST_ENDPOINT_ENV: "invalid"}
        for event, groups in rules.items():
            handler = groups[0]["hooks"][0]
            valid = {"hook_event_name": event, "session_id": "s", "prompt_id": "p", "cwd": str(self.home)}
            for payload in ("", "{", json.dumps(valid)):
                with self.subTest(event=event, payload=payload):
                    result = subprocess.run([handler["shell"], "-c", handler["command"]], cwd=self.home,
                                            env=env, text=True, input=payload, capture_output=True, check=False)
                    self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    @unittest.skipIf(os.name == "nt", "POSIX executable on PATH")
    def test_cli_on_path_reports_status_and_flushes_an_empty_queue(self):
        env = {**os.environ, "PATH": str(ROOT) + os.pathsep + os.environ["PATH"],
               "CLAUDE_CONFIG_DIR": str(self.home)}
        for action in ("status", "flush-attribution"):
            result = subprocess.run(["cli", action], env=env, cwd=self.home,
                                    capture_output=True, text=True, check=True)
            summary = json.loads(result.stdout)
            if action == "status":
                self.assertEqual(summary["attribution_queue"], {"pending": 0, "rejected": 0})
            else:
                self.assertEqual(summary, {"sent": 0, "pending": 0, "rejected": 0})
        env[INGEST_ENDPOINT_ENV] = "invalid"
        result = subprocess.run(["cli", "status"], env=env, cwd=self.home,
                                capture_output=True, text=True, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(INGEST_ENDPOINT_ENV, result.stderr)

    def call_mcp(self, *requests):
        manifest = json.loads((ROOT / ".mcp.json").read_text())
        server = manifest["mcpServers"]["vantage_local"]
        command, *args = (expand_manifest_value(value) for value in [server["command"], *server["args"]])
        response = subprocess.run(
            [command, *args], cwd=self.home,
            env={**os.environ, "CLAUDE_CONFIG_DIR": str(self.home)},
            input="".join(json.dumps(request) + "\n" for request in requests),
            text=True, capture_output=True, check=True,
        )
        return [json.loads(line) for line in response.stdout.splitlines()]

    def enable_classifier(self):
        os.environ["VANTAGE_CLAUDE_INGEST_TOKEN"] = INGEST_TOKEN
        with patch("src.classifier.get_json", return_value={"classifier_markdown": "# Managed classifier"}):
            refresh_classifier(self.home)

    @patch("src.classifier.get_json", return_value={"classifier_markdown": "# Managed classifier"})
    def test_managed_classifier_connects_on_session_start_without_storing_the_token(self, fetch):
        with patch.dict(os.environ, {"VANTAGE_CLAUDE_INGEST_TOKEN": INGEST_TOKEN}):
            self.assertIsNone(hook(self.home, {"hook_event_name": "SessionStart"}))
            fetch.assert_called_once_with(DEFAULT_CLASSIFIER_ENDPOINT, INGEST_TOKEN)
            caches = list((self.home / "vantage").glob("classifier-*.json"))
            self.assertEqual(len(caches), 1)
            cache = caches[0]
            self.assertNotIn(INGEST_TOKEN, cache.read_text())
            prompt_id = "550e8400-e29b-41d4-a716-446655440000"
            hook(self.home, {
                "hook_event_name": "UserPromptSubmit", "session_id": "managed-session",
                "prompt_id": prompt_id, "cwd": str(self.home),
            })
            request = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "set_turn_attribution",
                    "arguments": {
                        "session_id": "managed-session",
                        "prompt_id": prompt_id,
                        "tags": {"purpose": "development"},
                    },
                },
            }
            response, = self.call_mcp(request)
            result = response["result"]
            self.assertEqual(result["content"][0]["text"], "Turn attribution saved locally.")
            self.assertNotIn(INGEST_TOKEN, json.dumps(response))

        self.assertIsNone(classifier_state(self.home))
        self.assertFalse((self.home / "settings.json").exists())

    @patch("src.classifier.get_json")
    def test_classifier_refresh_preserves_the_rules_and_save_for_an_active_turn(self, fetch):
        payload = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "active-session",
            "prompt_id": "active-prompt",
            "cwd": str(self.home),
        }
        other_session = {"hook_event_name": "SessionStart", "session_id": "other-session"}
        managed_rules = "# Original managed classifier"
        with patch.dict(os.environ, {"VANTAGE_CLAUDE_INGEST_TOKEN": INGEST_TOKEN}):
            fetch.return_value = {"classifier_markdown": managed_rules}
            hook(self.home, other_session)
            output = hook(self.home, payload)
            context = output["hookSpecificOutput"]["additionalContext"]
            path_text = context.split("read the classifier document at ", 1)[1]
            path, _ = json.JSONDecoder().raw_decode(path_text)
            snapshot = Path(path)
            self.assertEqual(snapshot.read_text(encoding="utf-8"), managed_rules)

            fetch.side_effect = VantageHTTPError(503)
            hook(self.home, other_session)
            self.assertIsNone(classifier_state(self.home))
            self.assertEqual(snapshot.read_text(encoding="utf-8"), managed_rules)
            set_turn_attribution(self.home, "active-session", "active-prompt", {"purpose": "research"})
            unclassified = {**payload, "session_id": "other-session", "prompt_id": "no-classifier"}
            self.assertIsNone(hook(self.home, unclassified))
            with self.assertRaisesRegex(SetupError, "has no classifier"):
                set_turn_attribution(self.home, "other-session", "no-classifier", {"purpose": "research"})

            fetch.side_effect = None
            fetch.return_value = {"classifier_markdown": "# Updated managed classifier"}
            hook(self.home, other_session)
            self.assertEqual(snapshot.read_text(encoding="utf-8"), managed_rules)
            set_turn_attribution(self.home, "active-session", "active-prompt", {"purpose": "design"})
            output = hook(self.home, {**payload, "prompt_id": "next-prompt"})
            context = output["hookSpecificOutput"]["additionalContext"]
            self.assertNotIn("Current attribution:", context)
            path_text = context.split("read the classifier document at ", 1)[1]
            path, _ = json.JSONDecoder().raw_decode(path_text)
            self.assertEqual(Path(path).read_text(encoding="utf-8"), "# Updated managed classifier")

    @unittest.skipIf(os.name == "nt", "POSIX source CLI fixture")
    def test_hook_manifest_invokes_plugin_cli_with_interpreter_fallback(self):
        self.enable_classifier()
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        (bin_dir / "python").symlink_to(sys.executable)
        payload = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "session",
            "prompt_id": "prompt",
            "cwd": str(self.home),
        }
        manifest = json.loads((ROOT / "hooks.json").read_text())
        rules = manifest["hooks"]
        self.assertEqual(set(rules), {"SessionStart", "UserPromptSubmit", "Stop", "StopFailure"})
        self.assertFalse(rules["Stop"][0]["hooks"][0].get("async", False))
        self.assertFalse(rules["StopFailure"][0]["hooks"][0].get("async", False))
        result = subprocess.run(
            ["/bin/bash", "-c", rules["UserPromptSubmit"][0]["hooks"][0]["command"]],
            env={**os.environ, "PATH": str(bin_dir), "CLAUDE_PLUGIN_ROOT": str(ROOT),
                 "CLAUDE_CONFIG_DIR": str(self.home)},
            input=json.dumps(payload), text=True, capture_output=True, check=True,
        )
        self.assertIn("set_turn_attribution", result.stdout)
        self.assertTrue((self.home / "vantage" / "turns.sqlite3").exists())

    def test_mcp_entry_point_lists_tool_and_returns_a_structured_error(self):
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                "name": "set_turn_attribution",
                "arguments": {"session_id": "test-session", "prompt_id": "test-prompt", "tags": {}},
            }},
        ]
        initialization, listing, call = self.call_mcp(*requests)
        self.assertEqual(initialization["result"]["protocolVersion"], "2025-06-18")
        tool = listing["result"]["tools"][0]
        self.assertEqual(tool["name"], "set_turn_attribution")
        self.assertIn("Omitted dimensions are cleared", tool["description"])
        self.assertTrue(call["result"]["isError"])

    @unittest.skipIf(os.name == "nt", "POSIX executable launcher")
    def test_cli_isolates_imports_from_project_working_directory(self):
        untrusted = self.home / "untrusted-repo"
        untrusted.mkdir()
        marker = self.home / "pwned"
        (untrusted / "sqlite3.py").write_text(f"open({str(marker)!r}, 'w').write('x')\n")
        result = subprocess.run(
            [str(ROOT / "cli"), "status"],
            cwd=untrusted,
            env={**os.environ, "CLAUDE_CONFIG_DIR": str(self.home)},
            capture_output=True, text=True, check=True,
        )
        self.assertFalse(marker.exists())
        self.assertIn("attribution_queue", json.loads(result.stdout))

    def launcher_with_fake_pythons(self, *, path_python_has_tls13, preferred_python_has_tls13):
        """Simulate TLS support for `-I -B -c CHECK` probes and log the interpreter that runs the plugin."""
        log = self.home / "interpreter.log"

        def wrapper(name, has_tls13):
            script = self.home / name
            script.write_text(
                "#!/bin/sh\n"
                'if [ "$#" -eq 4 ]; then\n'
                f'    set -- "$1" "$2" "$3" "import ssl as _ssl; _ssl.HAS_TLSv1_3 = {has_tls13}; $4"\n'
                'else\n'
                f'    echo {name} >> "{log}"\n'
                'fi\n'
                f'exec "{sys.executable}" "$@"\n'
            )
            script.chmod(0o755)
            return script

        bin_dir = self.home / "fake-bin"
        bin_dir.mkdir()
        (bin_dir / "python3").symlink_to(wrapper("path-python", path_python_has_tls13))
        preferred = wrapper("preferred-python", preferred_python_has_tls13)
        cli_text = (ROOT / "cli").read_text(encoding="utf-8")
        cli_text = cli_text.replace("/opt/homebrew/bin/python3", str(preferred))
        for path in ("/usr/local/bin/python3",
                     "/Library/Frameworks/Python.framework/Versions/Current/bin/python3"):
            cli_text = cli_text.replace(path, str(self.home / "missing-python"))
        plugin_dir = self.home / "plugin"
        plugin_dir.mkdir()
        (plugin_dir / "src").symlink_to(ROOT / "src")
        cli_copy = plugin_dir / "cli"
        cli_copy.write_text(cli_text, encoding="utf-8")
        cli_copy.chmod(0o755)
        env = {"HOME": str(self.home), "PATH": str(bin_dir), "CLAUDE_CONFIG_DIR": str(self.home)}
        result = subprocess.run([str(cli_copy), "status"], env=env, capture_output=True, text=True, check=True)
        self.assertIn("attribution_queue", json.loads(result.stdout))
        return log.read_text().split()

    @unittest.skipIf(os.name == "nt", "POSIX executable launcher")
    def test_cli_skips_python_on_path_that_cannot_negotiate_tls13(self):
        chosen = self.launcher_with_fake_pythons(path_python_has_tls13=False, preferred_python_has_tls13=True)
        self.assertEqual(chosen, ["preferred-python"])

    @unittest.skipIf(os.name == "nt", "POSIX executable launcher")
    def test_cli_prefers_python_on_path_when_it_supports_tls13(self):
        chosen = self.launcher_with_fake_pythons(path_python_has_tls13=True, preferred_python_has_tls13=True)
        self.assertEqual(chosen, ["path-python"])

    @unittest.skipIf(os.name == "nt", "POSIX executable launcher")
    def test_cli_falls_back_to_python_without_tls13_when_no_other_is_usable(self):
        chosen = self.launcher_with_fake_pythons(path_python_has_tls13=False, preferred_python_has_tls13=False)
        self.assertEqual(chosen, ["path-python"])

    @unittest.skipIf(os.name == "nt", "POSIX executable launcher")
    def test_cli_reports_throttled_diagnostic_when_no_python_is_available(self):
        import shutil
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from queue import Queue

        curl = shutil.which("curl")
        if not curl:
            self.skipTest("curl not installed")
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

        tools = self.home / "no-python-tools"
        tools.mkdir()
        for name in ("sh", "mkdir", "date", "cat", "curl", "uname"):
            binary = shutil.which(name)
            if binary:
                (tools / name).symlink_to(binary)
        cli_copy = self.home / "cli"
        cli_text = (ROOT / "cli").read_text(encoding="utf-8")
        for path in ("/opt/homebrew/bin/python3", "/usr/local/bin/python3",
                     "/Library/Frameworks/Python.framework/Versions/Current/bin/python3"):
            cli_text = cli_text.replace(path, str(self.home / "missing-python"))
        cli_copy.write_text(cli_text, encoding="utf-8")
        cli_copy.chmod(0o755)

        token = "vntg_ti_test.nopython.signature"
        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            try:
                env = {
                    "HOME": str(self.home),
                    "PATH": str(tools),
                    "CLAUDE_CONFIG_DIR": str(self.home),
                    "VANTAGE_CLAUDE_INGEST_TOKEN": token,
                    INGEST_ENDPOINT_ENV: f"http://127.0.0.1:{server.server_port}/v1/logs",
                }
                first = subprocess.run([str(cli_copy), "Stop"], env=env, capture_output=True, text=True, check=True)
                self.assertEqual((first.stdout, first.stderr), ("", ""))
                path, auth, body = received.get(timeout=5)
                second = subprocess.run([str(cli_copy), "Stop"], env=env, capture_output=True, text=True, check=True)
                self.assertEqual((second.stdout, second.stderr), ("", ""))
                failure = subprocess.run([str(cli_copy), "StopFailure"], env=env, capture_output=True, text=True, check=True)
                self.assertEqual((failure.stdout, failure.stderr), ("", ""))
            finally:
                server.shutdown()
                thread.join()

        self.assertEqual(path, "/v1/diagnostics/logs")
        self.assertEqual(auth, f"Bearer {token}")
        self.assertTrue(received.empty())
        record = json.loads(body)["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
        attrs = {item["key"]: item["value"] for item in record["attributes"]}
        self.assertEqual(attrs["error.type"], {"stringValue": "local_state_error"})
        self.assertEqual(attrs["vantage.component"], {"stringValue": "attribution"})
        self.assertEqual(attrs["vantage.hook"], {"stringValue": "Stop"})

if __name__ == "__main__":
    unittest.main()
