# Vantage for Claude Code

The Claude Code plugin and marketplace for [Vantage Tokenomics](https://docs.vantage.sh/vantage_tokenomics).

[Vantage](https://www.vantage.sh) is a cloud cost management platform. Tokenomics is the part of Vantage that shows what your team's AI coding tools cost, who is driving that spend, and what it produced, such as pull requests. Usage appears in Vantage within minutes.

> *Vantage Tokenomics is in Private Preview. To get access, [request interest here](https://www.vantage.sh/lp/tokenomics).*

## What the Plugin Does

Claude Code already sends token usage and cost to Vantage over OpenTelemetry. This plugin adds the context that ties that spend to work:

- Downloads your organization's [classifier](https://docs.vantage.sh/vantage_tokenomics#classifier) from Vantage at the start of each session.
- Asks Claude to tag each turn using the classifier, for example, with a purpose or feature.
- Captures the Git repository, branch, and commit for each turn.
- If the [GitHub CLI](https://cli.github.com/) is installed and signed in, looks up the GitHub pull request for the branch with the developer's existing `gh` login.
- Sends these attribution records to Vantage in the background, retrying later if a send fails.

Set `VANTAGE_CLAUDE_INGEST_TOKEN` in Claude Code’s managed settings to fetch the classifier and send attribution.

If the classifier does not set a ticket ID, the plugin uses the ticket ID from the Git branch name
when the branch contains exactly one distinct ID, such as `VAN-1234`.

> *The plugin never sends prompts, responses, code, or tool output. GitHub credentials stay with `gh`.*

## Install

Don't install this plugin by hand. A Vantage admin sets up Tokenomics in the Vantage console, and a Claude Team or Enterprise admin adds the plugin to Claude Code managed settings. Each developer gets it at the start of their next session.

Follow [Set Up Tokenomics for Claude Code](https://docs.vantage.sh/tokenomics_claude_code).

## Runtime dependencies

The plugin uses only the Python standard library (`Python >= 3.8` with `sqlite3`, zero third-party packages). `pyproject.toml` and `uv.lock` at the repository root declare development tooling only and are not copied into plugin installs.

The launcher prefers a Python installation that supports TLS 1.3, which Vantage requires to download your organization's classifier.
Some Python versions bundled with macOS support only TLS 1.2. In that case, the plugin can still record turns and send attribution without classifier tags.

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

## Repository Contents

| Path | Contents |
| --- | --- |
| [`.claude-plugin`](.claude-plugin) | The `vantage-claude-plugin` marketplace and the `vantage` plugin manifest. |
| [`hooks.json`](hooks.json) | The Claude Code hooks the plugin registers. |
| [`.mcp.json`](.mcp.json) | The local MCP server Claude uses to record tags. |
| [`cli`](cli) | The launcher that the hooks and MCP server run. |
| [`src`](src) | The plugin's Python code. |
| [`tests`](tests) | Tests. |

## Development

```sh
uv run --locked pytest
uv run --locked ruff check .
```

## Links

- [Vantage Tokenomics documentation](https://docs.vantage.sh/vantage_tokenomics)
- [Set Up Tokenomics for Claude Code](https://docs.vantage.sh/tokenomics_claude_code)
- [Troubleshooting](https://docs.vantage.sh/tokenomics_claude_code#troubleshooting)
- [Vantage console](https://console.vantage.sh)

## License

[MIT](LICENSE)
