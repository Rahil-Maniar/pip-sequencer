# pip-sequencer for coding agents

A skill that teaches your agent to use [`pseq`](https://github.com/Rahil-Maniar/pip-sequencer), which records pip and uv changes in a Python environment and can undo them. The agent uses it when an install breaks imports or tests, and before risky upgrades.

The skill needs the `pseq` command, which you install yourself:

```bash
uv tool install pip-sequencer   # or: pipx install pip-sequencer
```

The plugin contains instructions only. It has no hooks and sends no data anywhere. To record every pip and uv command that Claude Code runs without relying on the skill, run `pseq init claude` in your project. For Codex, run `pseq init codex`.
