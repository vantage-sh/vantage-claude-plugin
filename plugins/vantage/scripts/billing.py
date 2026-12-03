import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from configuration import SetupError, read_json


# `claude auth status` also reports the account email and organization. Keep only these.
AUTH_FIELDS = {
    "authMethod": "auth_method",
    "apiProvider": "api_provider",
    "apiKeySource": "api_key_source",
    "subscriptionType": "subscription_type",
}
VALUE = re.compile(r"[A-Za-z0-9._ /-]{1,64}", re.ASCII)
# Every token is billed: to the API account, or to the cloud account for Bedrock, Vertex, and Foundry.
PAY_AS_YOU_GO = {"api_key", "api_key_helper", "third_party"}
# Included in the plan unless extra usage is on and the plan limits are used up. Claude Code does not expose that.
PLAN = {"claude.ai", "oauth_token"}
API_KEY_ENV = "ANTHROPIC_API_KEY"


def auth_status(env):
    executable = shutil.which("claude", path=env.get("PATH"))
    if not executable:
        return {}
    try:
        result = subprocess.run(
            [executable, "auth", "status", "--json"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
            check=False,
        )
        status = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
        return {}
    if not isinstance(status, dict):
        return {}
    return {
        name: status[key] for key, name in AUTH_FIELDS.items()
        if isinstance(status.get(key), str) and VALUE.fullmatch(status[key])
    }


def api_key_response(home):
    """Whether the user approved ANTHROPIC_API_KEY when Claude Code offered to use it."""
    key = os.environ.get(API_KEY_ENV, "")
    if not key:
        return None
    # Claude Code keeps .claude.json in CLAUDE_CONFIG_DIR when set, otherwise in the home directory.
    config = home / ".claude.json" if os.environ.get("CLAUDE_CONFIG_DIR") else Path.home() / ".claude.json"
    try:
        responses = read_json(config).get("customApiKeyResponses")
    except (SetupError, OSError):
        return None
    if not isinstance(responses, dict):
        return None
    for response in ("approved", "rejected"):
        keys = responses.get(response)
        if isinstance(keys, list) and key[-20:] in keys:
            return response
    return None


def billing_observation(home):
    env = dict(os.environ)
    billing = auth_status(env)
    if billing.get("auth_method") == "api_key" and billing.get("api_key_source") == API_KEY_ENV:
        # `claude auth status` reports an ANTHROPIC_API_KEY the user rejected,
        # though the session then signs in with the stored subscription login.
        response = api_key_response(home)
        if response == "rejected":
            billing = auth_status({key: value for key, value in env.items() if key != API_KEY_ENV})
        if response:
            billing["api_key_response"] = response
    method = billing.get("auth_method")
    if method in PAY_AS_YOU_GO:
        billing["basis"] = "pay_as_you_go"
    elif method in PLAN:
        billing["basis"] = "plan"
    return billing
