import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "plugins" / "vantage" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from billing import billing_observation


KEY = "sk-ant-api03-" + "x" * 60 + "TAILTAILTAILTAILTAIL"
SUBSCRIPTION = {
    "loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
    "subscriptionType": "enterprise", "email": "person@example.com", "orgName": "Example",
    "orgId": "00000000-0000-0000-0000-000000000000",
}
API_KEY = {
    "loggedIn": True, "authMethod": "api_key", "apiProvider": "firstParty",
    "apiKeySource": "ANTHROPIC_API_KEY",
}


class BillingTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        env = patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("ANTHROPIC_API_KEY", None)
        which = patch("billing.shutil.which", return_value="/usr/local/bin/claude")
        which.start()
        self.addCleanup(which.stop)

    def statuses(self, *statuses):
        calls = []

        def run(arguments, **options):
            calls.append(options["env"])
            self.assertEqual(arguments, ["/usr/local/bin/claude", "auth", "status", "--json"])
            return subprocess.CompletedProcess(arguments, 0, stdout=json.dumps(statuses[len(calls) - 1]))

        return patch("billing.subprocess.run", side_effect=run), calls

    def responses(self, **responses):
        (self.home / ".claude.json").write_text(json.dumps({"customApiKeyResponses": responses}))

    def test_subscription_login_is_plan_and_drops_identity(self):
        runner, _ = self.statuses(SUBSCRIPTION)
        with runner:
            billing = billing_observation(self.home)
        self.assertEqual(billing, {
            "auth_method": "claude.ai", "api_provider": "firstParty",
            "subscription_type": "enterprise", "basis": "plan",
        })

    def test_approved_api_key_is_pay_as_you_go(self):
        os.environ["ANTHROPIC_API_KEY"] = KEY
        self.responses(approved=[KEY[-20:]], rejected=[])
        runner, calls = self.statuses(API_KEY)
        with runner:
            billing = billing_observation(self.home)
        self.assertEqual(len(calls), 1)
        self.assertEqual(billing, {
            "auth_method": "api_key", "api_provider": "firstParty", "api_key_source": "ANTHROPIC_API_KEY",
            "api_key_response": "approved", "basis": "pay_as_you_go",
        })
        self.assertNotIn(KEY, json.dumps(billing))

    def test_rejected_api_key_falls_back_to_the_subscription_login(self):
        os.environ["ANTHROPIC_API_KEY"] = KEY
        self.responses(approved=[], rejected=[KEY[-20:]])
        runner, calls = self.statuses(API_KEY, SUBSCRIPTION)
        with runner:
            billing = billing_observation(self.home)
        self.assertEqual(["ANTHROPIC_API_KEY" in env for env in calls], [True, False])
        self.assertEqual(os.environ["ANTHROPIC_API_KEY"], KEY)
        self.assertEqual(billing["basis"], "plan")
        self.assertEqual(billing["api_key_response"], "rejected")
        self.assertEqual(billing["subscription_type"], "enterprise")

    def test_api_key_without_a_recorded_response_is_pay_as_you_go(self):
        os.environ["ANTHROPIC_API_KEY"] = KEY
        runner, _ = self.statuses(API_KEY)
        with runner:
            billing = billing_observation(self.home)
        self.assertEqual(billing["basis"], "pay_as_you_go")
        self.assertNotIn("api_key_response", billing)

    def test_cloud_providers_and_key_helpers_are_pay_as_you_go(self):
        for method in ("third_party", "api_key_helper"):
            runner, _ = self.statuses({"authMethod": method})
            with self.subTest(method=method), runner:
                self.assertEqual(billing_observation(self.home)["basis"], "pay_as_you_go")

    def test_unknown_or_unavailable_status_has_no_basis(self):
        runner, _ = self.statuses({"loggedIn": False, "authMethod": "none"})
        with runner:
            self.assertEqual(billing_observation(self.home), {"auth_method": "none"})
        with patch("billing.subprocess.run", side_effect=subprocess.TimeoutExpired("claude", 2)):
            self.assertEqual(billing_observation(self.home), {})
        with patch("billing.shutil.which", return_value=None):
            self.assertEqual(billing_observation(self.home), {})
        with patch("billing.subprocess.run", return_value=subprocess.CompletedProcess([], 1, stdout="not json")):
            self.assertEqual(billing_observation(self.home), {})


if __name__ == "__main__":
    unittest.main()
