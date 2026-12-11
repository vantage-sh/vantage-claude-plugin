"""Install the repository marketplace and run one Claude Code turn against loopback fixtures."""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Queue
from threading import Thread

TOOL = "mcp__plugin_vantage_vantage_local__set_turn_attribution"
PURPOSE = {"purpose": "research"}

def turn_reference(request):
    marker = "Vantage local turn reference: "
    messages = [request.get("system", []), *(item["content"] for item in request["messages"])]
    for content in reversed(messages):
        blocks = [{"text": content}] if isinstance(content, str) else content
        for block in reversed(blocks):
            _, found, tail = block.get("text", "").rpartition(marker)
            if found:
                reference, _ = json.JSONDecoder().raw_decode(tail)
                return {key: reference[key] for key in ("session_id", "prompt_id")}
    return None

class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def json_response(self, data):
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/plugins/classifier":
            self.json_response({"classifier_markdown": "Record the purpose of this turn."})
        else:
            self.send_error(404)

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/v1/logs":
            self.server.records.put(request)
            self.json_response({})
        elif self.path.startswith("/v1/messages/count_tokens"):
            self.json_response({"input_tokens": 10})
        elif self.path.startswith("/v1/messages"):
            self.model_response(request)
        else:
            self.send_error(404)

    def model_response(self, request):
        # The first model response calls the installed MCP tool. The second ends the turn.
        content = request["messages"][-1]["content"]
        completed = isinstance(content, list) and any(block.get("type") == "tool_result" for block in content)
        block = {"type": "text", "text": ""}
        delta = {"type": "text_delta", "text": "Finished."}
        reason = "end_turn"
        if not completed:
            has_tool = TOOL in [tool["name"] for tool in request.get("tools", [])]
            if has_tool:
                reference = turn_reference(request)
                if reference is None:
                    self.send_error(400, "Expected a turn reference from the installed prompt hook")
                    return
                self.server.reference = reference
                self.server.used_mcp = True
                args = {**reference, "tags": PURPOSE}
                block = {"type": "tool_use", "id": "toolu_attribution", "name": TOOL, "input": {}}
                delta = {"type": "input_json_delta", "partial_json": json.dumps(args)}
                reason = "tool_use"
            elif self.server.require_mcp:
                self.send_error(400, "Expected the installed MCP tool to be available")
                return
            else:
                self.server.used_mcp = False

        usage = {"input_tokens": 10, "output_tokens": 5}
        message = {"type": "message", "id": "msg_fixture", "role": "assistant", "model": request["model"],
                   "content": [], "usage": usage, "stop_reason": None, "stop_sequence": None}
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for event in [
            {"type": "message_start", "message": message},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": reason, "stop_sequence": None}, "usage": usage},
            {"type": "message_stop"},
        ]:
            self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())

def posix_environment(root, home, host_python):
    tools = root / "tools"
    tools.mkdir()
    for name in ["bash", "sh", "zsh", "git", "env", "which", "uname", "ps", "pwd", "id", "cat", "sed", "tr", "dirname", "basename", "sleep"]:
        (tools / name).symlink_to(shutil.which(name))
    if host_python:
        (tools / "python3").symlink_to(sys.executable)
    return {"HOME": str(home), "PATH": str(tools), "SHELL": "/bin/bash"}

def windows_environment(home, host_python, git_bash_env, config):
    """Model a default Git for Windows install: Git\\cmd on PATH, Git\\bin and Git\\usr\\bin not.

    System32 stays on PATH as it does for every user, including its WSL bash.exe when present.
    """
    git_root = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Git"
    git_bash = git_root / "bin" / "bash.exe"
    if not git_bash.is_file():
        raise SystemExit(f"Git Bash was not found at {git_bash}.")
    hidden_dirs = {git_root / "bin", git_root / "usr" / "bin", git_root / "mingw64" / "bin"}
    python_dir = Path(sys.executable).parent
    kept = []
    for entry in filter(None, os.environ.get("PATH", "").split(os.pathsep)):
        directory = Path(entry)
        if directory in hidden_dirs:
            continue
        if not host_python and directory != python_dir and any(
            (directory / name).is_file() for name in ("python.exe", "python3.exe", "py.exe")
        ):
            continue
        kept.append(entry)
    path = os.pathsep.join(kept)
    env = {**os.environ, "PATH": path, "HOME": str(home), "USERPROFILE": str(home)}
    env.pop("CLAUDE_CODE_GIT_BASH_PATH", None)
    if git_bash_env == "process":
        env["CLAUDE_CODE_GIT_BASH_PATH"] = str(git_bash)
    elif git_bash_env == "settings":
        # How managed deployments set it: the env block of Claude Code settings.
        config.mkdir(parents=True, exist_ok=True)
        (config / "settings.json").write_text(json.dumps({"env": {"CLAUDE_CODE_GIT_BASH_PATH": str(git_bash)}}))
    print(f"bash on PATH: {shutil.which('bash', path=path)}; git: {shutil.which('git', path=path)}; "
          f"python: {shutil.which('python', path=path)}; CLAUDE_CODE_GIT_BASH_PATH from: {git_bash_env}")
    return env

def check_turn(marketplace, root, server, host_python, git_bash_env="process"):
    claude = shutil.which("claude")
    if not claude:
        raise SystemExit("Install Claude Code to run the repository smoke test.")
    config = root / "Claude config"
    home = root / "home"
    home.mkdir()
    endpoint = f"http://127.0.0.1:{server.server_port}"
    common = {
        "CLAUDE_CONFIG_DIR": str(config),
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1",
        "ENABLE_TOOL_SEARCH": "false", "ANTHROPIC_BASE_URL": endpoint, "ANTHROPIC_API_KEY": "local-test",
        "VANTAGE_CLASSIFIER_TOKEN": "vntg_cr_fixture.local.signature",
        "VANTAGE_CLASSIFIER_ENDPOINT": endpoint + "/plugins/classifier",
        "VANTAGE_CLAUDE_INGEST_TOKEN": "vntg_ti_fixture.local.signature",
        "VANTAGE_CLAUDE_INGEST_ENDPOINT": endpoint + "/v1/logs",
    }
    if os.name == "nt":
        env = {**windows_environment(home, host_python, git_bash_env, config), **common}
    else:
        env = {**posix_environment(root, home, host_python), **common}
    server.records = Queue()
    server.require_mcp = host_python
    server.used_mcp = False
    server.reference = None
    repo = root / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "example/DEMO-123"], cwd=repo, env=env, check=True)
    subprocess.run([claude, "plugin", "install", "vantage", "--marketplace", str(marketplace)],
                   cwd=repo, env=env, check=True, timeout=45)
    # Show whether the installed MCP server starts, so a failed turn below is easy to diagnose.
    subprocess.run([claude, "mcp", "list"], cwd=repo, env=env, stdin=subprocess.DEVNULL, check=False, timeout=45)
    subprocess.run([claude, "-p", "Record attribution for this turn.", "--model", "sonnet", "--allowedTools", TOOL],
                   cwd=repo, env=env, stdin=subprocess.DEVNULL, check=True, timeout=60)

    logs = server.records.get(timeout=10)["resourceLogs"][0]["scopeLogs"][0]["logRecords"]
    assert len(logs) == 1
    fields = {item["key"]: next(iter(item["value"].values())) for item in logs[0]["attributes"]}
    manifest = marketplace / ".claude-plugin" / "plugin.json"
    assert fields["vantage.plugin.version"] == json.loads(manifest.read_text())["version"]
    assert fields["event.name"] == "vantage.turn_attribution" and fields["vantage.capture.source"] == "Stop"
    if server.reference is not None:
        assert fields["session.id"] == server.reference["session_id"]
        assert fields["prompt.id"] == server.reference["prompt_id"]
        assert fields["turn.id"] == server.reference["prompt_id"]
    state = json.loads(fields["state"])
    expected_tags = {"ticket_id": "DEMO-123", "hooks_ran": "true"}
    if server.used_mcp:
        expected_tags.update({**PURPOSE, "classifier_ran": "true"})
    assert state["tags"] == expected_tags and state["git"][-1]["facts"]["branch"] == "example/DEMO-123"
    print("Received the tagged turn from the detached sender.")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("marketplace", type=Path, nargs="?", default=Path(__file__).resolve().parents[1])
    parser.add_argument("--no-host-python", action="store_true", help="Run Claude without Python on PATH")
    parser.add_argument("--git-bash-env", choices=["process", "settings", "unset"], default="process",
                        help="On Windows, where CLAUDE_CODE_GIT_BASH_PATH is set for Claude Code")
    args = parser.parse_args()
    marketplace = args.marketplace.resolve()
    with tempfile.TemporaryDirectory(prefix="repository turn ") as directory, ThreadingHTTPServer(
        ("127.0.0.1", 0), FixtureHandler
    ) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            check_turn(marketplace, Path(directory), server, host_python=not args.no_host_python,
                       git_bash_env=args.git_bash_env)
        finally:
            server.shutdown()
