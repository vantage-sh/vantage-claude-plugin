import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from . import hooks

CLASSIFIER_TOKEN = "vntg_cr_example.test.signature"

class McpLauncherCheckTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.git_bash = self.home / "bash.exe"
        self.git_bash.touch()
        environment = patch.dict(os.environ, {"VANTAGE_CLASSIFIER_TOKEN": CLASSIFIER_TOKEN})
        environment.start()
        os.environ.pop("VANTAGE_CLAUDE_INGEST_TOKEN", None)
        self.addCleanup(environment.stop)
        os.environ.pop(hooks.GIT_BASH_PATH_ENV, None)
        report = patch("src.hooks.report_error")
        self.report_error = report.start()
        self.addCleanup(report.stop)

    def check(self, platform="windows", sys_platform="win32"):
        with patch("src.hooks.os_type", return_value=platform), patch("src.hooks.sys.platform", sys_platform):
            hooks.check_mcp_launcher(self.home)

    def test_windows_without_git_bash_path_reports_a_warning(self):
        self.check()
        self.report_error.assert_called_once_with(
            self.home, "mcp_launcher_unavailable", "configuration", hook="SessionStart", severity="warn",
        )

    def test_windows_with_a_missing_git_bash_file_reports_a_warning(self):
        os.environ[hooks.GIT_BASH_PATH_ENV] = str(self.home / "missing" / "bash.exe")
        self.check()
        self.report_error.assert_called_once()

    def test_windows_with_git_bash_path_is_quiet(self):
        os.environ[hooks.GIT_BASH_PATH_ENV] = str(self.git_bash)
        self.check()
        self.report_error.assert_not_called()

    def test_other_platforms_and_deployments_without_a_classifier_are_quiet(self):
        self.check(platform="darwin", sys_platform="darwin")
        self.check(platform="linux", sys_platform="linux")
        del os.environ["VANTAGE_CLASSIFIER_TOKEN"]
        self.check()
        self.report_error.assert_not_called()

    def test_session_start_runs_the_check(self):
        with patch("src.hooks.start_sender"), patch("src.hooks.refresh_classifier"), \
                patch("src.hooks.check_mcp_launcher") as check:
            hooks.hook(self.home, {"hook_event_name": "SessionStart"})
        check.assert_called_once_with(self.home)

if __name__ == "__main__":
    unittest.main()
