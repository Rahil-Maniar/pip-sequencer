# pip-sequencer

[![PyPI version](https://badge.fury.io/py/pip-sequencer.svg)](https://badge.fury.io/py/pip-sequencer)

**Snapshot and roll back Python virtualenvs.** pip-sequencer (`pseq`) records the pip and uv changes that you or your AI coding agent make, and restores the exact earlier versions when one breaks something.

```console
$ pseq init claude        # record everything Claude Code installs in this project (or: pseq init codex)
$ pseq status             # see what changed, and what failed
$ pseq rollback --dry-run # preview undoing the last change (add --json for agents)
$ pseq rollback           # undo it, dependencies included
```

Here, an upgrade breaks a Flask 2.2.2 app, and one command brings it back:

```console
$ pseq install werkzeug --reason "agent upgrade" -- --upgrade
Successfully installed werkzeug-3.1.9
$ python app.py
ImportError: cannot import name 'url_quote' from 'werkzeug.urls'
$ pseq rollback
Successfully installed werkzeug-2.2.3
$ python app.py
app OK
```

**When you don't need it:** if your project has an up-to-date `uv.lock`, `git checkout` and `uv sync` already undo a bad install. pseq is for environments without one, such as pip projects and machine learning setups that are slow to rebuild. It also keeps what a lockfile doesn't: what was tried, why, and what failed.

## Common questions

**How do I undo a `pip install`?** pip has no undo. If the install was made with `pseq install`, or by an agent set up with `pseq init`, run `pseq rollback`. It restores the earlier versions and removes the dependencies that came along.

**How do I snapshot a virtualenv and restore it later?** `pseq checkpoint NAME` saves the state of the venv, and `pseq rollback NAME` returns to it, even after changes made with plain pip or uv.

**How do I see the history of pip and uv changes?** `pseq status` lists them, including failed installs. The full record is in `.pip_sequence.json`.

**Can it undo a change that was made before pseq was set up?** No. It needs a checkpoint from before the change.

## For AI coding agents

Agents try packages, abandon them, and leave their dependencies behind. Lockfiles don't tell you what was tried, what failed, or how to get back.

### Set up Claude Code or Codex

```bash
uv tool install pip-sequencer   # or: pipx install pip-sequencer
cd your-project
pseq init claude                # or: pseq init codex
```

From the next session on, hooks compare the environment before and after each `pip` or `uv` command that the agent runs:

* Every change is recorded in `.pip_sequence.json`, including upgraded and added dependencies.
* A checkpoint is saved before each change, so `pseq rollback` can undo it.
* Failed installs are recorded too, and the agent is told about them when its next session starts, so it doesn't have to repeat them.

The agent's commands are never modified or blocked.

**Claude Code:** The hooks go into your personal `.claude/settings.local.json`. Use `pseq init claude --shared` to put them into `.claude/settings.json` for everyone on the project (who then need `pseq` in their PATH), and `--remove` to remove them.

**Codex:** The hooks go into `.codex/hooks.json`. Codex only runs them after you approve them: start it in the project, trust the project if asked, and review the hooks with `/hooks`. To commit the file, use `pseq init codex --shared`, because otherwise it contains a path on your computer. `--remove` removes the hooks. On Windows, plain `pip` can hang in Codex's sandbox, so Codex is told to use `pseq install` there.

Not recorded: installs that run in the background, inside scripts, or through `uv run`, poetry or conda. Run `pseq checkpoint` before those to be able to undo them.

### Teach your agent when to use it

The [pip-sequencer skill](https://github.com/Rahil-Maniar/pip-sequencer/blob/master/plugin/skills/pip-sequencer/SKILL.md) tells an agent when to check the history, save a checkpoint or roll back. In Claude Code, install it as a plugin:

```bash
claude plugin marketplace add Rahil-Maniar/pip-sequencer
claude plugin install pip-sequencer@pip-sequencer
```

In Codex:

```bash
codex plugin marketplace add Rahil-Maniar/pip-sequencer
codex plugin add pip-sequencer@pip-sequencer
```

It contains instructions only, so run `pseq init claude` or `pseq init codex` too if you want everything recorded automatically.

### Other agents

Copy the skill's folder to where your agent looks for skills, or add this to your `AGENTS.md`:

```markdown
When a pip or uv install breaks imports or tests, run `pseq status --json` to see what changed and `pseq rollback --json` to undo it, instead of guessing at downgrades.
Install Python packages with `pseq install <package> --reason "<why>" --json` (or `pseq uv install ...`).
Check `pseq status --json` for installs that failed before.
```

With `--json`, stdout contains only the result, and everything else goes to stderr. All commands exit with a nonzero code when they fail.

## Undoing changes

```bash
pseq rollback --dry-run     # show what would change; add --json for machine-readable output
pseq rollback               # undo the last change; repeat to go further back
pseq checkpoint before-ml   # save the current state under a name
pseq rollback before-ml     # return to it, even after changes made without pseq
pseq rollback -- --index-url https://download.pytorch.org/whl/cu121   # pass options to the installer
```

A rollback restores the exact version of every package. With pip 22.2+ or uv, it first checks that they can all still be installed, and otherwise changes nothing. That check stops after 10 minutes, or after the number of seconds in `PSEQ_CHECK_TIMEOUT`. `pip` and `pip-sequencer` themselves are left alone. Checkpoints are kept in `.pseq/`, which ignores itself in Git; the last 50 automatic ones are kept.

**In an agent's sandbox on Windows** (such as Codex's), pip can hang because it may not write to its cache or temporary folders. pseq detects this, and runs pip in a way that works there.

## Which environment is used

If pseq is installed in a virtual environment, it uses that one. Otherwise (e.g. after `uv tool install`), it uses the activated environment, or else the nearest `.venv` in the current directory or its parents. Choose another with `--python PATH`.

## Project description

Standard `pip freeze > requirements.txt` captures the final state of your environment but loses the *history* and *sequence* of how packages were installed. In complex projects, the order in which packages are installed can sometimes affect dependency resolution, leading to subtle differences or "works on my machine" issues when setting up the environment elsewhere.

`pip-sequencer` (aliased as `pseq`) acts as a wrapper around `pip install`/`uninstall` or `uv pip install`/`uninstall`. It meticulously logs:

* **Which packages you explicitly install** and the exact versions the backend (`pip` or `uv`) resolves for them.
* **Which packages you explicitly uninstall**, and which installs failed.
* **The order** in which you perform these actions.

This recorded history allows you to recreate the environment by replaying the installations *in the same sequence*, using the backend you choose, significantly increasing reproducibility.

## Key Features

* **Undo:** Restores the environment to any checkpoint (`rollback` command).
* **Agent Integration:** Records what Claude Code and Codex install (`init` command).
* **Sequential Recording:** Logs `install` and `uninstall` operations chronologically.
* **Version Pinning:** Automatically records the installed version during `install` actions.
* **User-Selectable Backend:** Choose to execute installs/uninstalls/replays using either `pip` (default) or `uv` (if installed).
* **Command Alias:** Use the shorter `pseq` command for convenience.
* **History File:** Stores the detailed sequence in a human-readable JSON file (`.pip_sequence.json`).
* **Environment Replay:** Reinstalls packages sequentially using the recorded history or an export file, with your chosen backend (`replay` command).
* **State Export:** Generates a filtered sequence file (`pip_sequence_export.json`) containing only the install steps relevant to the *currently installed* packages (`export` command).
* **Standard Freeze Output:** Creates a regular `requirements_frozen.txt` alongside the export for compatibility.
* **Command-Line Interface:** Simple wrapper commands (`pseq install`, `pseq uv install`, `pseq uninstall`, etc.).

## Installation

Install `pip-sequencer` directly from PyPI:

```bash
pip install pip-sequencer
```

To use the `uv` backend, you also need to install `uv` separately:

```bash
# Example using pip:
pip install uv
# Or follow official uv installation instructions: https://github.com/astral-sh/uv
```

## Usage Guide

**Important:** Always use `pseq` (or `pip-sequencer`) within an activated Python virtual environment for the project you want to manage.

**Command Structure:**

```
pseq [BACKEND] ACTION [OPTIONS] [PACKAGES] [-- <backend_args>]
```

* **`pseq`**: The command (or use `pip-sequencer`).
* **`[BACKEND]`**: Optional. Specify `uv` or `pip`. If omitted, defaults to `pip` for actions that need a backend.
* **`ACTION`**: Required. One of `install`, `uninstall`, `rollback`, `replay`, `checkpoint`, `status`, `export`, `init`.
* **`[OPTIONS]`**: Options specific to the `pseq` ACTION (e.g., `--from-export`, `--start`).
* **`[PACKAGES]`**: Packages for `install`/`uninstall`.
* **`-- <backend_args>`**: Optional. Arguments passed directly to the underlying `pip` or `uv pip` command (must come after `--`).

### 1. Activate Your Environment:

```bash
# Example:
# python -m venv .venv
# source .venv/bin/activate  # Linux/macOS
# .\ .venv\Scripts\activate  # Windows
```

### 2. Recording Installations

Use `pseq [BACKEND] install ...`

```bash
# Install using pip (default backend)
pseq install requests
pseq install "flask>=2.0,<3.0"

# Install using uv backend (requires uv installed)
pseq uv install django djangorestframework

# Install using pip explicitly, passing args to pip install
pseq pip install colorama -- --no-cache-dir --upgrade

# Install from requirements file using uv
pseq uv install -r requirements.txt
```

* This executes the install using the chosen backend and logs the action to `.pip_sequence.json`.

### 3. Recording Uninstallations

Use `pseq [BACKEND] uninstall ...`

```bash
# Uninstall using pip (default)
pseq uninstall requests

# Uninstall using uv
pseq uv uninstall django djangorestframework

# Explicitly use pip, pass args to pip uninstall
pseq pip uninstall colorama -- --no-save
```

* This executes the uninstall using the chosen backend and logs the action to `.pip_sequence.json`.

### 4. Exporting the Current Sequence (`pseq export`)

This command is backend-independent as it only reads history and checks the environment.

```bash
# Creates pip_sequence_export.json and requirements_frozen.txt
pseq export

# Specify custom output/history files
pseq export -o my_final_sequence.json
pseq --file old_history.json export
```

* Reads history, checks installed packages, creates export files.

### 5. Replaying Installations (`pseq [BACKEND] replay ...`)

Use this command in a **new, clean virtual environment** to recreate the setup. Choose the backend you want to use for the replay installation process.

```bash
# Activate the NEW clean environment first!
# source new_env/bin/activate
# pip install pip-sequencer # Install pseq in the new env
# pip install uv # Optional: Install uv if you want to replay using it

# Option A: Replay installs from history using pip (default)
# (Copies .pip_sequence.json or uses --file)
pseq replay

# Option B: Replay installs from history using uv
pseq uv replay

# Option C: Replay from export file using pip (default)
# (Copies pip_sequence_export.json or uses path)
pseq replay --from-export
pseq replay --from-export my_final_sequence.json

# Option D: Replay from export file using uv
pseq uv replay --from-export

# Replay specific sequence ranges (applies to the file being read)
pseq pip replay --start 5 --end 10 # Explicit pip
pseq uv replay --from-export --start 2
```

* Reads the specified file and runs `pip install` or `uv pip install` sequentially based on the chosen backend.

## Generated Files Explained

* **.pip_sequence.json** (Default name)
  * **For agents:** The first entry says what the file is and how to undo changes, so an agent that opens it knows about `pseq`. It isn't a step, and is never replayed.
  * **Purpose:** Complete log of all recorded `install`/`uninstall` actions performed via `pseq`. Contains timestamps, original commands, reasons, results, and failed installs. Credentials in URLs are removed.
  * **Handling:** **Commit this file to version control.** It's the source of truth for your project's setup history.

* **pip_sequence_export.json** (Default name)
  * **Purpose:** A filtered sequence generated by the `export` command. Contains only the `install` steps from the history whose explicitly recorded packages were still installed at the time of export. Preserves original sequence numbers.
  * **Handling:** **Commit this file to version control.** Useful for recreating the *final* state sequentially.

* **requirements_frozen.txt**
  * **Purpose:** Standard `pip freeze` output generated alongside the export file. Lists all installed packages (including dependencies) with exact versions.
  * **Handling:** Optional. Useful for compatibility or comparison, but **lacks sequence info**. You might commit it or add it to `.gitignore`, depending on whether the export JSON is your primary sequenced definition.

## Limitations & Considerations

* **What Is Tracked:** Only changes made via `pseq`, or by Claude Code or Codex after `pseq init`. Tools like `conda`, `poetry` and `pdm` are not tracked.
* **Backend Availability:** Using the `uv` backend requires `uv` to be installed and accessible in the system's PATH. The tool will error if `uv` is requested but not found.
* **Dependency Nuances:** While sequence helps, the chosen backend's (`pip` or `uv`) dependency resolution can still vary based on package availability changes on PyPI between recording and replay.
* **Rollback Sources:** Packages from another index than PyPI need the same index options for a rollback. Editable installs and local folders are reinstalled from the folder's current contents.
* **Replay Scope:** Replay only installs. It skips recorded uninstalls and rollbacks, so use `export` first to reproduce the current state.
* **Export Scope:** `export` includes the *explicitly* installed packages that are still present, at their current versions. Dependencies are only in `requirements_frozen.txt`.

## Contributing

Contributions, bug reports, and feature requests are welcome! Please check the [Issues page](https://github.com/Rahil-Maniar/pip-sequencer/issues) on GitHub.

To contribute code:
1. Fork the repository.
2. Create a feature branch.
3. Make your changes and add tests if applicable.
4. Submit a pull request.

## License

[MIT](https://github.com/Rahil-Maniar/pip-sequencer/blob/master/LICENSE)
