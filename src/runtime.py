"""Local files, plugin metadata and worker processes shared by the entry points."""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from functools import lru_cache
from pathlib import Path

HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "Stop", "StopFailure")
RECEIPT_LIFETIME_SECONDS = 7 * 24 * 60 * 60

class SetupError(Exception):
    pass

LOCAL_ERRORS = (SetupError, OSError, UnicodeError, sqlite3.Error)

def claude_home():
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(configured).expanduser().resolve() if configured else Path.home() / ".claude"

def start_background(module, *args, env=None):
    options = (
        {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
        if os.name == "nt" else {"start_new_session": True}
    )
    repo_root = str(Path(__file__).resolve().parents[1])
    launcher = "import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); runpy.run_module(sys.argv.pop(1), run_name='__main__', alter_sys=True)"
    environment = dict(os.environ if env is None else env)
    subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", launcher, repo_root, module, *args],
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **options,
    )

def private_dir(home):
    directory = home / "vantage"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or not directory.is_dir():
        raise SetupError("The Vantage state path must be a directory.")
    if os.name != "nt":
        directory.chmod(0o700)
    return directory

def write_private_text(path, value):
    if path.is_symlink():
        raise SetupError("The settings file is a symlink. Configure its target directly.")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".vantage-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            output.write(value)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)

def read_json(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (ValueError, UnicodeError) as error:
        raise SetupError(f"{path.name} must contain valid JSON.") from error
    if not isinstance(value, dict):
        raise SetupError(f"{path.name} must contain a JSON object.")
    return value

def write_json(path, value):
    write_private_text(path, json.dumps(value, indent=2, ensure_ascii=False) + "\n")

def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()

@lru_cache(maxsize=None)
def plugin_version(default="unknown"):
    manifest = Path(__file__).with_name("plugin.json")
    if not manifest.is_file():
        manifest = Path(__file__).resolve().parents[1] / ".claude-plugin" / "plugin.json"
    return read_json(manifest).get("version", default)
