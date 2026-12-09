# Vantage for Claude Code

The Claude Code plugin and marketplace for [Vantage Tokenomics](https://docs.vantage.sh/vantage_tokenomics).

[Vantage](https://www.vantage.sh) is a cloud cost management platform. Tokenomics is the part of Vantage that shows what your team's AI coding tools cost, who is driving that spend, and what it produced, such as pull requests. Usage appears in Vantage within minutes.

> *Vantage Tokenomics is in Private Preview. To get access, [request interest here](https://www.vantage.sh/lp/tokenomics).*

## What the Plugin Does

Claude Code already sends token usage and cost to Vantage over OpenTelemetry. This plugin adds the context that ties that spend to work:

- Downloads your organization's [Classifier](https://docs.vantage.sh/vantage_tokenomics#classifier) from Vantage at the start of each session.
- Has Claude tag each turn using the Classifier, for example, with a purpose or ticket ID.
- Records the Git repository, branch, and commit for each turn.
- Looks up the GitHub pull request for the branch with the developer's existing `gh` login.
- Sends these attribution records to Vantage in the background, retrying later if a send fails.

> *The plugin never sends prompts, responses, code, or tool output. GitHub credentials stay with `gh`.*

## Install

Don't install this plugin by hand. A Vantage admin sets up Tokenomics in the Vantage console, and a Claude Team or Enterprise admin adds the plugin to Claude Code managed settings. Each developer gets it at the start of their next session.

Follow [Set Up Tokenomics for Claude Code](https://docs.vantage.sh/tokenomics_claude_code).

## Requirements

- Claude Code, with the plugin distributed through managed settings.
- Python 3.9 or later with SQLite, available as `python3`.
- The [GitHub CLI](https://cli.github.com/), signed in, for pull request attribution.

## Repository Contents

| Path | Contents |
| --- | --- |
| [`.claude-plugin/marketplace.json`](.claude-plugin/marketplace.json) | The `vantage-claude-plugin` marketplace. |
| [`plugins/vantage`](plugins/vantage) | The `vantage` plugin: hooks, local MCP server, and scripts. See its [README](plugins/vantage/README.md) for how it works. |
| [`tests`](tests) | Unit tests. Run them with `bin/test`. |

## Links

- [Vantage Tokenomics documentation](https://docs.vantage.sh/vantage_tokenomics)
- [Set Up Tokenomics for Claude Code](https://docs.vantage.sh/tokenomics_claude_code)
- [Troubleshooting](https://docs.vantage.sh/tokenomics_claude_code#troubleshooting)
- [Vantage console](https://console.vantage.sh)

## License

[MIT](plugins/vantage/LICENSE)
