import argparse
import json
import sys

from .runtime import HOOK_EVENTS, LOCAL_ERRORS, SetupError, claude_home


def _report_hook_error(home, hook_event):
    if home is not None:
        from .diagnostics import report_error

        report_error(home, "local_state_error", "attribution", hook=hook_event)

def main():
    parser = argparse.ArgumentParser(description="Connect Claude Code to Vantage.")
    parser.add_argument(
        "action",
        choices=["status", "flush-attribution", "hook", "mcp", *HOOK_EVENTS],
    )
    action = parser.parse_args().action
    is_hook = action == "hook" or action in HOOK_EVENTS
    home = None
    hook_event = action if action in HOOK_EVENTS else None
    try:
        home = claude_home()
        if is_hook:
            from .hooks import hook

            payload = json.load(sys.stdin)
            if isinstance(payload, dict) and isinstance(payload.get("hook_event_name"), str):
                hook_event = payload["hook_event_name"]
            if action in HOOK_EVENTS and (not isinstance(payload, dict) or payload.get("hook_event_name") != action):
                raise SetupError(f"Expected a {action} hook payload.")
            result = hook(home, payload)
            if result:
                print(json.dumps(result))
        elif action == "mcp":
            from .mcp import mcp

            mcp(home)
        elif action == "flush-attribution":
            from .outbox import queue_status
            from .sender import flush

            sent = 0
            while count := flush(home):
                sent += count
            print(json.dumps({"sent": sent, **queue_status(home)}, indent=2))
        elif action == "status":
            from .classifier import classifier_state
            from .endpoints import ingest_endpoint, ingest_token
            from .outbox import queue_status

            print(json.dumps({
                "classifier": "managed" if classifier_state(home) else "unavailable",
                "classifier_reporting": "export" if ingest_token() else "local",
                "ingest_endpoint": ingest_endpoint(),
                "attribution_queue": queue_status(home),
            }, indent=2))
    except (ValueError, *LOCAL_ERRORS) as error:
        if is_hook:
            _report_hook_error(home, hook_event)
            return 0
        message = str(error) if isinstance(error, SetupError) else "Local Vantage state is unavailable."
        print(message, file=sys.stderr)
        return 1
    except Exception:
        if is_hook:
            _report_hook_error(home, hook_event)
            return 0
        raise
    return 0

if __name__ == "__main__":
    sys.exit(main())
