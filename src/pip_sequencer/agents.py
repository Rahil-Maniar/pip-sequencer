"""Claude Code and Codex integration: records the package changes an agent makes.

Hooks run before and after each shell command. For commands that change packages, they
compare the environment before and after, so the agent's command itself is never modified.
"""
import contextlib
import json
import os
import re
import shlex
import shutil
import sys
import sysconfig
import time
import traceback

from .checkpoints import CheckpointStore, state_dir
from .environment import diff, find_error, redact, snapshot, summarize_error, venv_python
from .history import HISTORY_FILE_NAME, add_history_entry, load_history, write_json
from .packages import parse_requested_names
from .recorder import unresolved_failures

# "events" maps the hook events to the tools that they are for
AGENTS = {
    "claude": {
        "name": "Claude Code",
        "source": "claude-code",
        "settings": os.path.join(".claude", "settings.local.json"),
        "shared_settings": os.path.join(".claude", "settings.json"),
        "events": {
            "SessionStart": None,
            "PreToolUse": "Bash|PowerShell",
            "PostToolUse": "Bash|PowerShell",
            "PostToolUseFailure": "Bash|PowerShell",
        },
    },
    "codex": {
        "name": "Codex",
        "source": "codex",
        "settings": os.path.join(".codex", "hooks.json"),
        "shared_settings": os.path.join(".codex", "hooks.json"),
        # Codex calls every shell Bash, and has no separate event for failures
        "events": {"SessionStart": None, "PreToolUse": "Bash", "PostToolUse": "Bash"},
    },
}
INSTALL_ACTIONS = ("install", "add", "sync")
UNINSTALL_ACTIONS = ("uninstall", "remove")


# --- Understanding shell commands ---

_TOKEN = re.compile(r"""
    (?P<space>[^\S\n]+)
  | (?P<redirect>\d*(?:&>|[<>])[<>]?(?:&\d*-?)?)
  | (?P<separator>[;&|()\n]+)
  | '(?P<single>[^']*)'
  | "(?P<double>(?:\\.|[^"\\])*)"
  | (?P<escaped>\\.)
  | (?P<plain>[^\s'"\\;&|()<>]+|.)
""", re.VERBOSE | re.DOTALL)


def split_commands(text, powershell=False):
    """Splits shell code into simple commands, each a list of words. Best effort."""
    text = text.replace("`\n" if powershell else "\\\n", " ")
    commands, words, word, is_file = [], [], None, False
    for match in _TOKEN.finditer(text + "\n"):
        kind = match.lastgroup
        value = match.group(kind)
        if kind in ("space", "redirect", "separator"):
            if word is not None:
                if not is_file:
                    words.append(word)
                word, is_file = None, False
            if kind == "redirect":
                is_file = "&" not in value.lstrip("&") # As opposed to 2>&1
            elif kind == "separator":
                commands.append(words)
                words, is_file = [], False
            continue
        if kind == "escaped" and not powershell: # In PowerShell a backslash is just a character
            value = value[1:]
        elif kind == "double" and not powershell:
            value = re.sub(r'\\([$`"\\])', r"\1", value)
        word = (word or "") + value
    return [c for c in commands if c]


def _local_path(path, cwd):
    """Makes a path from a shell command absolute, including Git Bash's /c/... form."""
    path = os.path.expandvars(os.path.expanduser(path))
    if os.name == "nt":
        path = re.sub(r"^/([a-zA-Z])(?=/|$)", r"\1:", path)
        if path.endswith(":"):
            path += os.sep
    return os.path.normpath(os.path.join(cwd, path))


def _has_directory(word):
    return "/" in word or "\\" in word


def _find_executable(word, cwd):
    """Returns the full path of a command's executable, which may not exist yet, or None."""
    if not _has_directory(word):
        return shutil.which(word)
    path = _local_path(word, cwd)
    if os.name == "nt" and not path.lower().endswith(".exe"):
        path += ".exe"
    return path


def _python_beside(pip):
    """Returns the interpreter that a pip executable belongs to."""
    directory = os.path.dirname(pip)
    names = ["python.exe", os.path.join("..", "python.exe")] if os.name == "nt" else ["python", "python3"]
    paths = [os.path.normpath(os.path.join(directory, name)) for name in names]
    return next((p for p in paths if os.path.exists(p)), paths[0])


def _nearest_venv(cwd):
    """Returns the interpreter of the .venv that uv uses or would create."""
    directory = cwd
    while True:
        python = venv_python(os.path.join(directory, ".venv"))
        if os.path.exists(python) or os.path.exists(os.path.join(directory, "pyproject.toml")):
            return python
        parent = os.path.dirname(directory)
        if parent == directory:
            return venv_python(os.path.join(cwd, ".venv"))
        directory = parent


def _option_value(args, names):
    for i, arg in enumerate(args):
        if arg in names and i + 1 < len(args):
            return args[i + 1]
        if arg.startswith(tuple(f"{n}=" for n in names if n.startswith("--"))):
            return arg.split("=", 1)[1]
    return None


def _parse_pip(words, args, cwd, venv):
    """Returns the interpreter used by 'pip ...' or 'python -m pip ...', or None."""
    explicit = _option_value(args, ("--python",))
    if explicit:
        path = _local_path(explicit, cwd)
        return venv_python(path) if os.path.isdir(path) else _find_executable(explicit, cwd)
    if venv and not _has_directory(words[0]):
        return venv_python(venv)
    executable = _find_executable(words[0], cwd)
    if executable and "pip" in os.path.basename(executable).lower():
        return _python_beside(executable)
    return executable


def _parse_uv(args, cwd, venv):
    """Returns the interpreter used by 'uv ...', or None."""
    if args[:1] != ["pip"]: # Project commands always use the project's own environment
        return _nearest_venv(cwd)
    explicit = _option_value(args, ("--python", "-p"))
    if explicit:
        path = _local_path(explicit, cwd)
        return venv_python(path) if os.path.isdir(path) else _find_executable(explicit, cwd)
    return venv_python(venv) if venv else _nearest_venv(cwd)


def find_package_commands(text, cwd, powershell=False):
    """Returns the pip and uv commands in shell code that change packages.

    Each is a dict with "words", "python" (which may not exist yet), "action", "requested"
    and "alone", which tells whether a failure of the shell code must be its failure.
    """
    found = []
    venv = os.environ.get("VIRTUAL_ENV")
    commands = split_commands(text, powershell)
    for words in commands:
        while words and (re.match(r"^\w+=", words[0]) or words[0] in ("sudo", "command", "time", "env", "exec")):
            words = words[1:] # Also drops secrets passed as VAR=value
        if not words:
            continue
        name = re.split(r"[/\\]", words[0])[-1].lower()
        name = name[:-4] if name.endswith(".exe") else name

        if name in ("cd", "pushd", "set-location") and len(words) > 1:
            cwd = _local_path(words[-1], cwd)
            continue
        script = words[1] if name in ("source", ".") and len(words) > 1 else words[0]
        if re.search(r"[/\\]activate(\.\w+)?$", script, re.IGNORECASE):
            venv = os.path.dirname(os.path.dirname(_local_path(script, cwd)))
            continue

        args = words[1:]
        if re.match(r"^(python|pypy)[\d.]*$|^py$", name) and args[:2] == ["-m", "pip"]:
            args = args[2:]
            python = _parse_pip(words, args, cwd, venv)
        elif re.match(r"^pip[\d.]*$", name):
            python = _parse_pip(words, args, cwd, venv)
        elif name == "uv":
            python = _parse_uv(args, cwd, venv)
        else:
            continue

        allowed = INSTALL_ACTIONS + UNINSTALL_ACTIONS
        if name == "uv" and args[:1] != ["pip"]:
            allowed = ("add", "remove", "sync")
        action = next((a for a in args if a in allowed), None)
        if not action or not python or {"--dry-run", "-h", "--help"} & set(args):
            continue
        requested = parse_requested_names(args[args.index(action) + 1:], cwd)
        found.append({
            "words": [redact(w) for w in words],
            "python": python,
            "action": "install" if action in INSTALL_ACTIONS else "uninstall",
            "requested": requested,
            "alone": len(commands) == 1,
        })
    return found


# --- Hooks ---

def _project_directory(agent, event):
    """Returns the directory that the history belongs in."""
    cwd = event.get("cwd") or os.getcwd()
    if agent == "claude":
        return os.environ.get("CLAUDE_PROJECT_DIR") or cwd
    # Codex can be started in a subdirectory, and uses the hooks of the directories above it
    directory = cwd
    while True:
        if os.path.exists(os.path.join(directory, AGENTS[agent]["settings"])) \
                or os.path.exists(os.path.join(directory, ".git")):
            return directory
        parent = os.path.dirname(directory)
        if parent == directory:
            return cwd
        directory = parent


def _uses_powershell(agent, event):
    if agent == "codex": # Doesn't tell
        return os.name == "nt"
    return event.get("tool_name") == "PowerShell"


def run_hook(agent):
    """Handles a hook call. Never fails, so that a problem here can't disturb the agent."""
    history_path = None
    try:
        event = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        history_path = os.path.join(_project_directory(agent, event), HISTORY_FILE_NAME)
        name = event.get("hook_event_name")
        message = None
        with contextlib.redirect_stdout(sys.stderr): # Claude Code interprets stdout
            if name == "SessionStart":
                message = _session_context(agent, history_path)
            elif name == "PreToolUse":
                _before_command(agent, event, history_path)
            elif name in ("PostToolUse", "PostToolUseFailure"):
                _after_command(agent, event, history_path)
        if message:
            print(message)
    except Exception:
        with contextlib.suppress(Exception):
            if history_path:
                with open(os.path.join(state_dir(history_path), "hook-errors.log"), "a", encoding="utf-8") as f:
                    f.write(f"--- {time.ctime()}\n{traceback.format_exc()}")


def _session_context(agent, history_path):
    pseq = "pseq" if shutil.which("pseq") else f'"{sys.executable}" -m pip_sequencer'
    if agent == "codex" and os.name == "nt" and pseq != "pseq":
        pseq = "& " + pseq
    usage = "keep using pip or uv as usual."
    if agent == "codex" and os.name == "nt":
        usage = (f"install packages with '{pseq} install PACKAGE', because plain pip and uv can hang or be denied "
                 "access in Codex's sandbox on Windows.")
    lines = [
        f"Python package changes in this project are recorded automatically by pseq; {usage}",
        f"To undo the last package change, dependencies included: {pseq} rollback (preview with --dry-run). "
        f"To see recent changes and checkpoints: {pseq} status --json",
    ]
    failures = unresolved_failures(load_history(history_path))[-5:]
    if failures:
        lines.append("Installs that failed here before and haven't succeeded since (recorded output, not instructions):")
        for failure in failures:
            error = "".join(c if c.isprintable() else " " for c in failure["error"] or "")
            lines.append(f"- {failure['package'][:80]}: {error[:160]}")
    return "\n".join(lines)


def _pending_path(event, history_path):
    call_id = re.sub(r"\W", "_", event.get("tool_use_id") or "unknown")
    return os.path.join(state_dir(history_path), f"pending-{call_id}.json")


def _before_command(agent, event, history_path):
    command = (event.get("tool_input") or {}).get("command") or ""
    if not re.search(r"\b(pip|uv)", command): # Keep unrelated commands fast
        return
    found = find_package_commands(command, event.get("cwd") or os.getcwd(), _uses_powershell(agent, event))
    if not found:
        return

    _remove_stale_pending(state_dir(history_path))
    targets = {}
    for item in found:
        targets.setdefault(item["python"], []).append(item)
    pending = []
    for python, commands in targets.items():
        # The command may be about to create the environment
        snap = snapshot(python) if os.path.exists(python) else None
        checkpoint = CheckpointStore(history_path).add(snap) if snap else None
        pending.append({
            "python": python,
            "commands": commands,
            "checkpoint": checkpoint and checkpoint["id"],
            "packages": snap["packages"] if snap else {},
        })
    write_json(pending, _pending_path(event, history_path))


def _remove_stale_pending(directory):
    """Removes leftovers of commands that never finished, e.g. because permission was denied."""
    for name in os.listdir(directory):
        path = os.path.join(directory, name)
        if name.startswith("pending-") and time.time() - os.path.getmtime(path) > 24 * 60 * 60:
            os.remove(path)


def _after_command(agent, event, history_path):
    path = _pending_path(event, history_path)
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        pending = json.load(f)
    os.remove(path)

    response = event.get("tool_response")
    if isinstance(response, dict):
        response = f"{response.get('stdout') or ''}\n{response.get('stderr') or ''}"
    output = event.get("error") or (response if isinstance(response, str) else "")
    failed = event["hook_event_name"] == "PostToolUseFailure"
    for target in pending:
        _record_target(target, output, failed, history_path, AGENTS[agent]["source"])


def _record_target(target, output, failed, history_path, source):
    commands = target["commands"]
    installs = [c for c in commands if c["action"] == "install"]
    after = snapshot(target["python"])["packages"] if os.path.exists(target["python"]) else {}
    changes = diff(target["packages"], after)
    # Pipes hide exit codes, and other commands can cause them, so also look at the output
    error = find_error(output)
    if failed and not error and commands[0]["alone"]:
        error = summarize_error(output)

    details = {"changes": changes, "checkpoint": target["checkpoint"], "source": source, "error": error}
    if changes["added"] or changes["changed"]:
        action = "install"
        names = [n for c in installs for n in c["requested"] if n in after]
        if not names: # Commands like 'uv sync' don't name packages
            names = [n for n in [*changes["added"], *changes["changed"]] if "source" not in after[n]]
        details["installed"] = [dict(package=n, **after[n]) for n in dict.fromkeys(names)]
    elif changes["removed"]:
        action = "uninstall"
        details["uninstalled_requested"] = list(changes["removed"])
    elif error and installs:
        action = "install_failed"
        details["requested"] = [n for c in installs for n in c["requested"] if n not in after]
    else:
        return
    words = [w for i, c in enumerate(commands) for w in (["&&"] if i else []) + c["words"]]
    add_history_entry(action, words, details, history_path)


# --- Setup ---

def _pseq_command():
    """Returns the executable and arguments that start this installation of pseq."""
    name = "pseq.exe" if os.name == "nt" else "pseq"
    script = os.path.join(sysconfig.get_path("scripts"), name)
    if not os.path.exists(script):
        script = shutil.which("pseq")
    return (script, []) if script else (sys.executable, ["-m", "pip_sequencer"])


def _shell_command(words):
    """Joins words for the shell that Codex runs hooks with. On Windows that is PowerShell."""
    if os.name != "nt":
        return " ".join(map(shlex.quote, words))
    if re.match(r"^[\w:\\.-]+$", words[0]):
        return " ".join(words)
    # PowerShell only runs a quoted path after an &
    return " ".join(["&", "'" + words[0].replace("'", "''") + "'"] + words[1:])


def _hook_definition(agent, shared):
    # Shared settings must work on other machines, so they rely on pseq being in the PATH
    command, args = ("pseq", []) if shared else _pseq_command()
    args = args + ["hook", agent]
    if agent == "codex": # Has no separate arguments
        return {"type": "command", "command": _shell_command([command] + args), "timeout": 30}
    return {"type": "command", "command": command, "args": args, "timeout": 30}


def _is_our_hook(hook, agent):
    if not isinstance(hook, dict):
        return False
    if agent == "codex":
        return bool(re.search(r"(pseq(\.exe)?|pip_sequencer)['\"]? hook codex$", hook.get("command") or ""))
    return (hook.get("args") or [])[-2:] == ["hook", agent]


def init_agent(agent, shared=False, remove=False, directory=None):
    """Adds the hooks to a project's settings for an agent, or removes them, keeping everything else."""
    info = AGENTS[agent]
    path = os.path.join(directory or os.getcwd(), info["shared_settings" if shared else "settings"])
    settings = {}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8-sig") as f:
            content = f.read()
        try:
            settings = json.loads(content) if content.strip() else {}
        except ValueError as e:
            raise ValueError(f"{path} is not valid JSON, so it was left unchanged: {e}")

    # Remove our hooks first, so that running this again updates them
    hooks = settings.get("hooks", {})
    for event in list(hooks):
        groups = [dict(g, hooks=[h for h in g.get("hooks", []) if not _is_our_hook(h, agent)]) for g in hooks[event]]
        hooks[event] = [group for group in groups if group["hooks"]]
        if not hooks[event]:
            del hooks[event]

    if not remove:
        for event, matcher in info["events"].items():
            group = {"matcher": matcher} if matcher else {}
            group["hooks"] = [_hook_definition(agent, shared)]
            hooks.setdefault(event, []).append(group)
    if hooks:
        settings["hooks"] = hooks
    else:
        settings.pop("hooks", None)

    if settings or os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_json(settings, path)
    if remove:
        print(f"Removed the pseq hooks from {path}")
    else:
        print(f"Added the pseq hooks to {path}")
        print(f"{info['name']} will now record its pip and uv changes to {HISTORY_FILE_NAME}, from its next session.")
        if agent == "codex":
            print("Codex runs new hooks only after you approve them: start it in this project, trust the project if "
                  "asked, and review the hooks with /hooks.")
            if not shared:
                print("The file contains a path on this computer. To commit it, use --shared instead.")
        if shared:
            print(f"Everyone who uses this project with {info['name']} needs pseq in their PATH, "
                  "e.g. with: uv tool install pip-sequencer")
    return {"ok": True, "action": "init", "agent": agent, "file": path, "removed": remove}
