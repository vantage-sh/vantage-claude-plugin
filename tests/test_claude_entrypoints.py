import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from src.attribution import set_turn_attribution
from src.classifier import VantageHTTPError, classifier_state, refresh_classifier
from src.endpoints import (
    CLASSIFIER_ENDPOINT_ENV,
    CLASSIFIER_TOKEN_ENV,
    DEFAULT_CLASSIFIER_ENDPOINT,
    INGEST_ENDPOINT_ENV,
)
from src.hooks import hook
from src.runtime import SetupError

ROOT = Path(__file__).resolve().parents[1]
CLASSIFIER_TOKEN = "vntg_cr_example.test.signature"

class ClaudeEntrypointTest(unittest.TestCase):
    def setUp(self):
        isolated_env = patch.dict(os.environ)
        isolated_env.start()
        self.addCleanup(isolated_env.stop)
        for key in ("VANTAGE_CLAUDE_INGEST_TOKEN", CLASSIFIER_TOKEN_ENV, CLASSIFIER_ENDPOINT_ENV, INGEST_ENDPOINT_ENV):
            os.environ.pop(key, None)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)

    @unittest.skipIf(os.name == "nt", "POSIX shell hook manifest")
    def test_declared_hooks_fail_open_for_invalid_input_and_unavailable_state(self):
        root = json.loads((ROOT / ".claude-plugin/marketplace.json").read_text())["plugins"][0]
        plugin_root = ROOT / root["source"]
        plugin = json.loads((plugin_root / ".claude-plugin/plugin.json").read_text())
        self.assertEqual(root["name"], plugin["name"])
        rules = json.loads((plugin_root / "hooks.json").read_text())["hooks"]
        self.assertEqual(set(rules), {"SessionStart", "UserPromptSubmit", "Stop"})
        bad_home = self.home / "not-a-directory"
        bad_home.touch()
        env = {**os.environ, "LC_ALL": "C", "CLAUDE_PLUGIN_ROOT": str(plugin_root), "CLAUDE_CONFIG_DIR": str(bad_home),
               "VANTAGE_CLAUDE_INGEST_TOKEN": "vntg_ti_fixture.local.signature"}
        for event, groups in rules.items():
            handler = groups[0]["hooks"][0]
            valid = {"hook_event_name": event, "session_id": "s", "prompt_id": "p", "cwd": str(self.home)}
            for payload in ("", "{", json.dumps(valid)):
                with self.subTest(event=event, payload=payload):
                    result = subprocess.run([handler["shell"], "-c", handler["command"]], cwd=self.home,
                                            env=env, text=True, input=payload, capture_output=True)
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
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(INGEST_ENDPOINT_ENV, result.stderr)

    def call_mcp(self, *requests):
        manifest = json.loads((ROOT / ".mcp.json").read_text())
        server = manifest["mcpServers"]["vantage_local"]
        command = server["command"].replace("${CLAUDE_PLUGIN_ROOT}", str(ROOT))
        args = [arg.replace("${CLAUDE_PLUGIN_ROOT}", str(ROOT)) for arg in server["args"]]
        response = subprocess.run(
            [command, *args], cwd=self.home,
            env={**os.environ, "CLAUDE_CONFIG_DIR": str(self.home)},
            input="".join(json.dumps(request) + "\n" for request in requests),
            text=True, capture_output=True, check=True,
        )
        return [json.loads(line) for line in response.stdout.splitlines()]

    def enable_classifier(self):
        os.environ[CLASSIFIER_TOKEN_ENV] = CLASSIFIER_TOKEN
        with patch("src.classifier.get_json", return_value={"classifier_markdown": "# Managed classifier"}):
            refresh_classifier(self.home)

    @patch("src.classifier.get_json", return_value={"classifier_markdown": "# Managed classifier"})
    def test_managed_classifier_connects_on_session_start_without_storing_the_token(self, fetch):
        with patch.dict(os.environ, {CLASSIFIER_TOKEN_ENV: CLASSIFIER_TOKEN}):
            self.assertIsNone(hook(self.home, {"hook_event_name": "SessionStart"}))
            fetch.assert_called_once_with(DEFAULT_CLASSIFIER_ENDPOINT, CLASSIFIER_TOKEN)
            cache = self.home / "vantage" / "classifier.json"
            self.assertFalse((cache.parent / "classifier-token").exists())
            self.assertNotIn(CLASSIFIER_TOKEN, cache.read_text())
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
            self.assertNotIn(CLASSIFIER_TOKEN, json.dumps(response))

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
        with patch.dict(os.environ, {CLASSIFIER_TOKEN_ENV: CLASSIFIER_TOKEN}):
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
        self.assertEqual(set(rules), {"SessionStart", "UserPromptSubmit", "Stop"})
        self.assertFalse(rules["Stop"][0]["hooks"][0].get("async", False))
        result = subprocess.run(
            ["/bin/bash", "-c", rules["UserPromptSubmit"][0]["hooks"][0]["command"]],
            env={**os.environ, "PATH": str(bin_dir), "CLAUDE_PLUGIN_ROOT": str(ROOT),
                 "CLAUDE_CONFIG_DIR": str(self.home)},
            input=json.dumps(payload), text=True, capture_output=True, check=True,
        )
        self.assertEqual(result.stdout, "")
        self.assertTrue((self.home / "vantage" / "turns.sqlite3").exists())
        (bin_dir / "python3").symlink_to(sys.executable)
        result = subprocess.run(
            ["/bin/bash", "-c", rules["UserPromptSubmit"][0]["hooks"][0]["command"]],
            env={**os.environ, "PATH": str(bin_dir), "CLAUDE_PLUGIN_ROOT": str(ROOT),
                 "CLAUDE_CONFIG_DIR": str(self.home)},
            input=json.dumps(payload), text=True, capture_output=True, check=True,
        )
        self.assertIn("set_turn_attribution", result.stdout)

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

if __name__ == "__main__":
    unittest.main()
