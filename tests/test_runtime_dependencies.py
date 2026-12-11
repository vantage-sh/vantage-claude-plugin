import ast
import json
import pkgutil
import subprocess
import sys
import sysconfig
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src"

def stdlib_modules():
    if hasattr(sys, "stdlib_module_names"):
        return set(sys.stdlib_module_names)
    paths = sysconfig.get_paths()
    stdlib_dirs = []
    candidates = [
        Path(paths["stdlib"]).resolve(),
        Path(paths["platstdlib"]).resolve(),
        Path(paths["platstdlib"]).resolve() / "lib-dynload",
        Path(paths["stdlib"]).resolve() / "lib-dynload",
        Path(sys.base_prefix).resolve() / "DLLs",
    ]
    for directory in candidates:
        if directory.is_dir() and directory not in stdlib_dirs:
            stdlib_dirs.append(directory)
    names = set(sys.builtin_module_names)
    for module in pkgutil.iter_modules([str(directory) for directory in stdlib_dirs]):
        if module.name != "site-packages":
            names.add(module.name)
    return names

def imported_top_level_modules(path):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules.add(node.module.split(".", 1)[0])
    return modules

class RuntimeDependenciesTest(unittest.TestCase):
    def test_runtime_scripts_only_import_standard_library_and_local_modules(self):
        runtime_files = [path for path in sorted(PACKAGE.glob("*.py")) if not path.name.endswith("_test.py")]
        self.assertTrue(runtime_files)
        allowed = stdlib_modules() | {"src"} | {path.stem for path in runtime_files}
        for path in runtime_files:
            disallowed = imported_top_level_modules(path) - allowed
            self.assertEqual(disallowed, set(), f"{path.name} imports non-stdlib modules: {sorted(disallowed)}")

    def test_mcp_boundary_loads_only_mcp_attribution_and_runtime(self):
        script = (
            "import io, json, pathlib, sys; "
            f"sys.path.insert(0, {str(ROOT)!r}); "
            "from src import __main__ as cli; "
            "home = pathlib.Path(sys.argv[1]); "
            "from src.attribution import record_turn; "
            "record_turn(home, 's', 'p', 'scope', {}, 'rev'); "
            "reqs = ["
            "  {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'},"
            "  {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'set_turn_attribution', 'arguments': {'session_id': 's', 'prompt_id': 'p', 'tags': {'purpose': 'dev'}}}},"
            "]; "
            "sys.stdin = io.StringIO('\\n'.join(json.dumps(r) for r in reqs)); "
            "sys.argv = ['cli', 'mcp']; "
            "import os; os.environ['CLAUDE_CONFIG_DIR'] = str(home); "
            "cli.main(); "
            "loaded = sorted(m for m in sys.modules if m == 'src' or m.startswith('src.')); "
            "print('LOADED:' + json.dumps(loaded))"
        )
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-c", script, tmp],
                capture_output=True, text=True, check=True,
            )
        lines = result.stdout.splitlines()
        loaded = json.loads(lines[-1].split("LOADED:", 1)[1])
        self.assertEqual(loaded, ["src", "src.__main__", "src.attribution", "src.mcp", "src.runtime"])

    def test_outbox_boundary_does_not_import_sender_or_otel(self):
        script = (
            "import json, pathlib, sys; "
            f"sys.path.insert(0, {str(ROOT)!r}); "
            "from src.outbox import queue_status, queue_turn; "
            "home = pathlib.Path(sys.argv[1]); "
            "queue_turn(home, 'vntg_ti_fixture.local.signature', 's', 'p', {}, {}); "
            "assert queue_status(home) == {'pending': 1, 'rejected': 0}; "
            "loaded = sorted(m for m in sys.modules if m == 'src' or m.startswith('src.')); "
            "print(json.dumps(loaded))"
        )
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-c", script, tmp],
                capture_output=True, text=True, check=True,
            )
        loaded = json.loads(result.stdout.strip())
        self.assertEqual(loaded, ["src", "src.endpoints", "src.outbox", "src.runtime"])

if __name__ == "__main__":
    unittest.main()
