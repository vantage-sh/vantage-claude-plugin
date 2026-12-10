import json
import sys

from .attribution import set_turn_attribution
from .runtime import LOCAL_ERRORS, SetupError, plugin_version

SERVER_NAME = "vantage_local"
SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")

TOOL = {
    "name": "set_turn_attribution",
    "description": (
        "Replace the complete local attribution for the current Claude Code turn using the hook's "
        "session_id and prompt_id. Pass every selected classifier dimension as a key with a string "
        "value, including dimensions described as command-line flags. Omitted dimensions are cleared. "
        "An empty tags object clears all dimensions. A failed or blocked call means attribution was "
        "not saved. Report that failure to the user."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "session_id": {"type": "string", "description": "Session ID from the Vantage hook."},
            "prompt_id": {"type": "string", "description": "Claude prompt ID from the Vantage hook."},
            "tags": {"type": "object", "additionalProperties": {"type": "string"}},
        },
        "required": ["session_id", "prompt_id", "tags"],
        "additionalProperties": False,
    },
}

def mcp_result(home, method, params):
    if method == "initialize":
        requested = params.get("protocolVersion")
        return {
            "protocolVersion": requested if requested in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[-1],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": plugin_version()},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [TOOL]}
    if method != "tools/call":
        return None
    try:
        if params.get("name") != TOOL["name"]:
            raise SetupError("Unknown Vantage tool.")
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict) or arguments.keys() != set(TOOL["inputSchema"]["required"]):
            raise SetupError("Provide session_id, prompt_id, and the complete tags object.")
        set_turn_attribution(home, **arguments)
    except LOCAL_ERRORS as error:
        message = str(error) if isinstance(error, SetupError) else "Local Vantage state is unavailable."
        return {"content": [{"type": "text", "text": message}], "isError": True}
    return {"content": [{"type": "text", "text": "Turn attribution saved locally."}]}

def mcp(home):
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            reply = {"id": None, "error": {"code": -32700, "message": "Invalid JSON"}}
        else:
            if not isinstance(message, dict) or not isinstance(message.get("method"), str):
                reply = {"id": None, "error": {"code": -32600, "message": "Invalid request"}}
            elif "id" not in message:
                continue
            else:
                params = message.get("params", {})
                result = mcp_result(home, message["method"], params) if isinstance(params, dict) else None
                reply = {"id": message["id"]}
                if result is None:
                    code = -32601 if isinstance(params, dict) else -32602
                    reply["error"] = {"code": code, "message": "Unsupported request"}
                else:
                    reply["result"] = result
        print(json.dumps({"jsonrpc": "2.0", **reply}), flush=True)
