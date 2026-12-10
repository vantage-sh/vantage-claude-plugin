# Vantage for Claude Code

The Vantage plugin classifies Claude Code turns using your organization's classifier and sends attribution data to Vantage.

Set `VANTAGE_CLAUDE_INGEST_TOKEN` in Claude Code’s managed settings to fetch the classifier and send attribution. Existing setups can still fetch the classifier with `VANTAGE_CLASSIFIER_TOKEN` when no valid ingest token is configured.

If the classifier does not set a ticket ID, the plugin uses the ticket ID from the Git branch name
when the branch contains exactly one distinct ID, such as `VAN-1234`.

## Runtime dependencies

The plugin uses only the Python standard library (`Python >= 3.8` with `sqlite3`, zero third-party packages). `pyproject.toml` and `uv.lock` at the repository root declare development tooling only and are not copied into plugin installs.

## Windows

Claude Code runs hooks with Git Bash on Windows. It starts the local MCP server with
`${CLAUDE_CODE_GIT_BASH_PATH:-bash}`. A bare `bash` on Windows resolves to the WSL launcher
in `System32`, not Git Bash, so set `CLAUDE_CODE_GIT_BASH_PATH` in the managed settings `env` block:

```json
{
  "env": {
    "CLAUDE_CODE_GIT_BASH_PATH": "C:\\Program Files\\Git\\bin\\bash.exe"
  }
}
```

Without it, hooks and Git attribution still work, but the MCP server does not start, so turns are not
classified. Claude Code does not export this variable when it detects Git Bash on its own.

## Development

```sh
uv run --locked pytest
uv run --locked ruff check .
```
