---
name: pip-sequencer
description: Fix a Python environment that a package change broke. Use FIRST, before guessing which version to downgrade, on an ImportError, ModuleNotFoundError, version conflict or failing test in code that worked before, or after any pip or uv install, upgrade or uninstall went wrong. Shows what changed and restores the exact earlier versions with pseq. Also use to undo or explain package changes, or to snapshot a virtualenv before a risky upgrade and roll it back.
---

# Undo and track Python package changes

`pseq` records pip and uv changes to a Python environment and can restore an earlier state with exact versions.

## First, check that it fits

- If the project has a `uv.lock` that matches the state you want, prefer `git checkout` of `pyproject.toml` and `uv.lock`, then `uv sync`. Use pseq when there is no such lockfile.
- Run `pseq status --json`. If the command is missing, tell the user about it and ask before installing it (`uv tool install pip-sequencer` or `pipx install pip-sequencer`).
- pseq can only undo changes it recorded, or return to a checkpoint. If `status` lists no checkpoints, a past change can't be rolled back.

## An install broke something

1. `pseq status --json` shows recent changes, failed installs and checkpoints.
2. `pseq rollback --dry-run --json` shows exactly what undoing the last change would install and remove, without doing it.
3. `pseq rollback` undoes it, dependencies included. Repeat to go further back, or pass a checkpoint ID or name.
4. Run the import or test that failed, to confirm the fix.

## Before changing packages

Record each change and why it was made:

```bash
pseq install "httpx>=0.27" --reason "async client for the API" --json
pseq uv install httpx --reason "async client for the API" --json   # with uv
pseq uninstall requests --json
```

Before several related changes, or anything pseq won't see (install scripts, `uv run`, poetry, conda), save a state to return to:

```bash
pseq checkpoint before-upgrade
pseq rollback before-upgrade
```

If the project was set up with `pseq init claude` or `pseq init codex`, that agent's plain `pip` and `uv` commands are recorded already, so don't wrap them. In Codex's sandbox on Windows, plain pip can hang, but `pseq install` and `pseq rollback` work.

## Good to know

- Without `--python PATH`, pseq uses the activated environment, or else the nearest `.venv`. Check the environment that `status` reports before rolling back.
- With `--json`, stdout holds only the result. A nonzero exit code means the command failed.
- Pass installer options after `--`, for example `pseq install torch -- --index-url URL`. A rollback of those packages needs the same option.
- `pseq init claude` and `pseq init codex` change the project's settings for that agent. Suggest it to the user, and run it only if they agree.
