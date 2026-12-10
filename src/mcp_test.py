import json
from io import StringIO

import pytest

from .mcp import mcp


def test_rpc_errors_do_not_interrupt_subsequent_requests(tmp_path, monkeypatch, capsys):
    requests = [
        "{",
        "[]",
        '{"jsonrpc":"2.0","id":1,"method":"unknown"}',
        '{"jsonrpc":"2.0","id":2,"method":"ping","params":[]}',
        '{"jsonrpc":"2.0","method":"notifications/initialized"}',
        '{"jsonrpc":"2.0","id":3,"method":"ping"}',
    ]
    monkeypatch.setattr("sys.stdin", StringIO("\n".join(requests)))
    mcp(tmp_path)
    *errors, pong = map(json.loads, capsys.readouterr().out.splitlines())
    assert [(item["id"], item["error"]["code"]) for item in errors] == [
        (None, -32700), (None, -32600), (1, -32601), (2, -32602),
    ]
    assert pong == {"jsonrpc": "2.0", "id": 3, "result": {}}

@pytest.mark.parametrize(("params", "message"), [
    ({"name": "other"}, "Unknown Vantage tool."),
    ({"name": "set_turn_attribution", "arguments": []}, "Provide session_id"),
])
def test_invalid_tool_calls_return_a_tool_error(params, message, tmp_path, monkeypatch, capsys):
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    monkeypatch.setattr("sys.stdin", StringIO(json.dumps(request)))
    mcp(tmp_path)
    result = json.loads(capsys.readouterr().out)["result"]
    assert result["isError"]
    assert message in result["content"][0]["text"]
