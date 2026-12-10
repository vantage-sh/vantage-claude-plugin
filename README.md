# Vantage for Claude Code

The Vantage plugin classifies Claude Code turns using your organization's classifier and sends attribution data to Vantage.

## Runtime dependencies

The plugin under `./plugins/vantage` uses only the Python standard library (`Python >= 3.8` with `sqlite3`, zero third-party packages). `pyproject.toml` and `uv.lock` at the repository root declare development tooling only and are not copied into plugin installs.

## Development

```sh
bin/test
uv run --locked ruff check .
```
