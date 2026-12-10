import json
import os
import subprocess
from unittest.mock import patch

from .git import git_observation, github_pr_tags


def test_git_observes_detached_head_and_ignores_git_environment_overrides(tmp_path):
    repository = tmp_path / "repo"
    repository.mkdir()

    def run_git(*args):
        return subprocess.check_output(["git", "-C", str(repository), *args], text=True).strip()

    run_git("init", "-q", "-b", "main")
    run_git("-c", "user.email=fixture@example.test", "-c", "user.name=Fixture",
            "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "initial")
    run_git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    run_git("checkout", "-qb", "emily/EXAMPLE-123-fixture")
    attached_scope, attached = git_observation(repository)
    assert attached["branch"] == "emily/EXAMPLE-123-fixture"
    assert attached["ticket"] == "EXAMPLE-123"
    for remote in ("git@github.com:org/core.git", "https://user@github.com/org/core.git?param=hidden"):
        run_git("config", "remote.origin.url", remote)
        _, facts = git_observation(repository)
        assert facts["repository"] == "github.com/org/core"
    run_git("checkout", "-q", "--detach")
    _, detached_github = git_observation(repository)
    assert detached_github["repository"] == "github.com/org/core"
    assert detached_github["branch"] is None
    run_git("config", "--unset", "remote.origin.url")
    with patch.dict(os.environ, {"GIT_DIR": "/invalid", "GIT_WORK_TREE": "/invalid",
                                 "GIT_CONFIG_COUNT": "invalid"}):
        detached_scope, detached = git_observation(repository)
    assert detached_scope != attached_scope
    assert detached == {
        "repository": "repo", "branch": None, "commit": run_git("rev-parse", "HEAD"),
        "default_ref": "origin/main", "ticket": None,
    }

    linked_root = tmp_path / "linked"
    run_git("worktree", "add", "-q", str(linked_root), attached["branch"])
    linked_scope, linked = git_observation(linked_root)
    assert linked_scope != attached_scope
    assert linked == attached

def test_matching_commit_disambiguates_two_prs_for_the_same_branch():
    repo = {"full_name": "example/source", "fork": True, "parent": "example/upstream"}
    candidates = [
        {"number": 1, "repo": "example/source", "ref": "feature", "sha": "aaa", "state": "open"},
        {"number": 2, "repo": "example/source", "ref": "feature", "sha": "bbb", "state": "closed"},
    ]
    responses = [subprocess.CompletedProcess([], 0, json.dumps(reply)) for reply in (repo, candidates)]
    with patch("src.git.subprocess.run", side_effect=responses):
        tags = github_pr_tags("github.com/example/source", "feature", "bbb")

    assert tags["pull_request_id"] == "example/upstream#2"

def test_opening_time_is_kept_and_invalid_title_is_omitted():
    repo = {"full_name": "org/repo"}
    pr = {"number": 7, "repo": "org/repo", "ref": "main", "sha": "abc", "state": "open",
          "created_at": "2026-01-01T00:00:00Z", "title": "private\nline"}
    results = [subprocess.CompletedProcess([], 0, json.dumps(reply)) for reply in (repo, [pr])]
    with patch("src.git.subprocess.run", side_effect=results):
        tags = github_pr_tags("github.com/org/repo", "main", "abc")
    assert tags["pull_request_opened_at"] == pr["created_at"]
    assert "pull_request_title" not in tags

def test_full_page_of_candidates_is_ambiguous_even_with_one_matching_head():
    repo = {"full_name": "org/repo"}
    match = {"number": 7, "repo": "org/repo", "ref": "main", "sha": "abc", "state": "open"}
    candidates = [match, *[dict(match, ref="other") for _ in range(99)]]
    results = [subprocess.CompletedProcess([], 0, json.dumps(reply)) for reply in (repo, candidates)]
    with patch("src.git.subprocess.run", side_effect=results):
        assert github_pr_tags("github.com/org/repo", "main", "abc") == {}

def test_unavailable_gh_signals_transient_failure():
    for failure in (FileNotFoundError(), subprocess.TimeoutExpired("gh", 1)):
        with patch("src.git.subprocess.run", side_effect=failure):
            assert github_pr_tags("github.com/org/repo", "main", "abc") is None
