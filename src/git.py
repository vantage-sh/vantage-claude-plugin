"""Read Git checkout facts, branch scope, and GitHub PR metadata."""
import json
import os
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit

from .runtime import digest

GIT_TIMEOUT_SECONDS = 1
GITHUB_PR_TIMEOUT_SECONDS = 1.5
GITHUB_PER_PAGE = 100
MAX_PR_TITLE_LENGTH = 512

GIT_OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}", re.ASCII)
TICKET = re.compile(r"(?<![A-Za-z0-9])[A-Z][A-Z0-9]+-[0-9]+(?![A-Za-z0-9])", re.ASCII)
GITHUB_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/(?!\.{1,2}$)[A-Za-z0-9_.-]+", re.ASCII)
GIT_ENV_OVERRIDES = {
    "GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_NAMESPACE", "GIT_CEILING_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_IMPLICIT_WORK_TREE", "GIT_SHALLOW_FILE",
    "GIT_REPLACE_REF_BASE", "GIT_NO_REPLACE_OBJECTS", "GIT_GRAFT_FILE",
}

def git(cwd, *arguments):
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), *arguments],
            env={
                key: value for key, value in os.environ.items()
                if key not in GIT_ENV_OVERRIDES and not key.startswith("GIT_CONFIG")
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
        return result.stdout.strip() if result.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return ""

def github_repository(cwd):
    remote = git(cwd, "remote", "get-url", "origin")
    if "://" not in remote:
        remote = re.sub(r"^([\w.-]+@)?([\w.-]+):", r"ssh://\2/", remote)
    try:
        url = urlsplit(remote)
        repo = url.path.strip("/")
        if repo.endswith(".git"):
            repo = repo[:-len(".git")]
        if (
            url.hostname == "github.com"
            and url.scheme in {"https", "http", "ssh", "git"}
            and GITHUB_REPOSITORY.fullmatch(repo)
        ):
            return f"github.com/{repo}"
    except ValueError:
        pass
    return ""

def git_observation(cwd):
    layout = git(cwd, "rev-parse", "--path-format=absolute", "--show-toplevel",
                 "--git-dir", "--git-common-dir").splitlines()
    if len(layout) != 3:
        return digest(str(cwd)), {}
    root, git_dir, common_dir = map(Path, layout)
    repository = root.name
    if git_dir != common_dir:
        repository = common_dir.parent.name if common_dir.name == ".git" else common_dir.stem

    branch = git(cwd, "symbolic-ref", "--quiet", "HEAD")
    if branch.startswith("refs/heads/"):
        branch = branch[len("refs/heads/"):]
    commit = git(cwd, "rev-parse", "--quiet", "--verify", "HEAD^{commit}")
    if not GIT_OID.fullmatch(commit):
        commit = ""
    default_ref = git(cwd, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    if default_ref.startswith("refs/remotes/origin/"):
        default_ref = default_ref[len("refs/remotes/"):]
    else:
        default_ref = ""
    tickets = set(TICKET.findall(branch))
    scope = digest(f"{git_dir}\0{branch or commit}")
    observation = {
        "repository": repository,
        "branch": branch or None,
        "commit": commit or None,
        "default_ref": default_ref or None,
        "ticket": tickets.pop() if len(tickets) == 1 else None,
    }
    github_repo = github_repository(cwd)
    if github_repo:
        observation["repository"] = github_repo
    return scope, observation

def github_pr_tags(repository, branch, head):
    if not branch:
        return {}
    if not repository or not repository.startswith("github.com/"):
        return {}
    source = repository[len("github.com/"):]
    if not GITHUB_REPOSITORY.fullmatch(source):
        return {}

    deadline = time.monotonic() + GITHUB_PR_TIMEOUT_SECONDS

    def api(endpoint, *fields):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            result = subprocess.run(
                ["gh", "api", "--hostname", "github.com", "--method", "GET", endpoint, *fields],
                env={**os.environ, "GH_PROMPT_DISABLED": "1"},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=remaining,
                check=False,
            )
            return json.loads(result.stdout) if result.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return None

    repo = api(f"repos/{source}", "--jq", "{full_name, fork, parent: .parent.full_name}")
    if repo is None:
        return None
    if not isinstance(repo, dict):
        return {}
    base = repo.get("parent") if repo.get("fork") else repo.get("full_name")
    if not isinstance(base, str) or not GITHUB_REPOSITORY.fullmatch(base):
        return {}

    candidates = api(
        f"repos/{base}/pulls",
        "-f", f"head={source.split('/')[0]}:{branch}",
        "-f", "state=all",
        "-f", f"per_page={GITHUB_PER_PAGE}",
        "--jq", "map({number, state, title, created_at, repo: .head.repo.full_name, ref: .head.ref, sha: .head.sha})",
    )
    if candidates is None:
        return None
    if not isinstance(candidates, list) or len(candidates) >= GITHUB_PER_PAGE:
        return {}
    matches = [
        pr for pr in candidates
        if isinstance(pr, dict) and isinstance(pr.get("repo"), str)
        and pr["repo"].lower() == source.lower() and pr.get("ref") == branch
    ]
    exact = [pr for pr in matches if head and pr.get("sha") == head]
    matches = exact or [pr for pr in matches if pr.get("state") == "open"]
    if len(matches) != 1:
        return {}
    number = matches[0].get("number")
    if type(number) is not int or number <= 0:
        return {}
    tags = {
        "pull_request_id": f"{base}#{number}",
        "pull_request_url": f"https://github.com/{base}/pull/{number}",
        "pull_request_provider": "github",
    }
    opened_at = matches[0].get("created_at")
    if isinstance(opened_at, str) and opened_at:
        tags["pull_request_opened_at"] = opened_at
    title = matches[0].get("title")
    if (
        isinstance(title, str) and 1 <= len(title) <= MAX_PR_TITLE_LENGTH
        and title.strip() and all(ord(character) >= 32 and ord(character) != 127 for character in title)
    ):
        tags["pull_request_title"] = title
    return tags
