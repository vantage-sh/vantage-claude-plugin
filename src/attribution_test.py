import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from .attribution import set_turn_attribution
from .hooks import hook
from .runtime import SetupError


class AttributionTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)

    @patch("src.hooks.classifier_state", return_value={"credential": "fixture", "markdown": "# Rules"})
    def test_hook_inherits_tags_and_rejects_stale_references(self, _classifier):
        payload = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "session-1",
            "prompt_id": "550e8400-e29b-41d4-a716-446655440000",
            "cwd": str(self.home),
            "prompt": "do not persist this message",
            "transcript_path": "/example/secret.jsonl",
        }
        self.assertIsNone(hook(self.home, {key: value for key, value in payload.items() if key != "prompt_id"}))
        output = hook(self.home, payload)
        self.assertEqual(output["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertNotIn(payload["prompt"], json.dumps(output))
        database_path = self.home / "vantage" / "turns.sqlite3"
        self.assertNotIn(payload["prompt"].encode(), database_path.read_bytes())
        self.assertNotIn(payload["transcript_path"].encode(), database_path.read_bytes())
        prompt_id = payload["prompt_id"]
        additional_context = output["hookSpecificOutput"]["additionalContext"]
        self.assertIn(json.dumps({"session_id": "session-1", "prompt_id": prompt_id}), additional_context)
        self.assertNotIn("Current attribution:", additional_context)
        self.assertIn("set_turn_attribution", additional_context)
        self.assertIn("Handle routine attribution silently", additional_context)
        self.assertIn("credentials, personal data, or local file paths", additional_context)
        self.assertIn("read the classifier document", additional_context)

        set_turn_attribution(self.home, "session-1", prompt_id, {"purpose": "development"})
        output = hook(self.home, {**payload, "prompt_id": "next-prompt"})
        context = output["hookSpecificOutput"]["additionalContext"]
        self.assertIn('Current attribution: {"purpose": "development"}', context)
        self.assertIn("Reuse it without reading the classifier or calling the tool", context)
        with self.assertRaisesRegex(SetupError, "no longer current"):
            set_turn_attribution(self.home, "session-1", prompt_id, {"purpose": "research"})
        set_turn_attribution(self.home, "session-1", "next-prompt", {})
        output = hook(self.home, {**payload, "prompt_id": "third-prompt"})
        self.assertIn("Current attribution: {}", output["hookSpecificOutput"]["additionalContext"])
        output = hook(self.home, {**payload, "prompt_id": "fourth-prompt", "cwd": str(self.home / "another-project")})
        self.assertNotIn("Current attribution:", output["hookSpecificOutput"]["additionalContext"])

    @patch("src.hooks.classifier_state", return_value={"credential": "fixture", "markdown": "# Rules"})
    def test_tag_validation_matches_codex_limits(self, _classifier):
        hook(self.home, {"hook_event_name": "UserPromptSubmit", "session_id": "session",
                         "prompt_id": "prompt", "cwd": str(self.home)})
        set_turn_attribution(self.home, "session", "prompt", {"purpose": "a" * 512})
        for tags in ({"Purpose": "research"}, {"purpose": "a" * 513}, {"purpose": "a\nb"}):
            with self.subTest(tags=tags), self.assertRaises(SetupError):
                set_turn_attribution(self.home, "session", "prompt", tags)
