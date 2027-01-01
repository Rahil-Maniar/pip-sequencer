"""The actions behind the pseq commands.

Each returns a dict with at least "ok", which the CLI turns into an exit code and,
with --json, prints.
"""
import os
import shlex
import subprocess
import sys

from .checkpoints import CheckpointStore
from .environment import (
    PseqError,
    diff,
    install_args,
    is_uv_available,
    redact,
    resolve_python,
    run_backend,
    snapshot,
    summarize_error,
)
from .history import (
    add_history_entry,
    get_export_path,
    get_history_path,
    load_history,
    write_json,
)
from .packages import normalize_name, parse_requested_names

FREEZE_FILE_NAME = "requirements_frozen.txt"


def rollback_command(python, history_path, ref=None):
    """Returns the command that undoes a change, for the same environment and history file.

    Options that the plain command would pick by itself are left out.
    """
    def same(a, b):
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))

    def portable(path): # Git Bash would drop unquoted backslashes
        return os.path.abspath(path).replace("\\", "/") if os.name == "nt" else os.path.abspath(path)

    command = ["pseq"]
    if not same(history_path, get_history_path()):
        command += ["--file", portable(history_path)]
    command.append("rollback")
    if ref is not None:
        command.append(str(ref))
    try:
        default = resolve_python()
    except PseqError:
        default = None
    if not default or not same(python, default):
        command += ["--python", portable(python)]
    return subprocess.list2cmdline(command) if os.name == "nt" else " ".join(map(shlex.quote, command))


# --- install / uninstall ---

def record_install(backend, packages, pip_args=None, history_path=None, python=None, reason=None):
    """Installs packages and records the outcome, including failures."""
    return _run_and_record("install", backend, packages, pip_args or [], history_path, python, reason)


def record_uninstall(backend, packages, pip_args=None, history_path=None, python=None, reason=None):
    """Uninstalls packages and records the outcome, including failures."""
    return _run_and_record("uninstall", backend, packages, pip_args or [], history_path, python, reason)


def _run_and_record(action, backend, packages, pip_args, history_path, python, reason):
    history_path = get_history_path(history_path)
    load_history(history_path) # Fail before changing anything if it can't be recorded
    python = resolve_python(backend, python)
    before = snapshot(python)
    checkpoint = CheckpointStore(history_path).add(before)

    all_args = packages + pip_args
    requested = parse_requested_names(all_args)
    backend_args = pip_args + packages
    if action == "uninstall":
        # Never prompt. uv doesn't prompt, and rejects this option
        backend_args = [arg for arg in backend_args if arg.lower() not in ("-y", "--yes")]
        if backend == "pip":
            backend_args.insert(0, "-y")
    exit_code, output = run_backend(backend, python, action, backend_args)

    after = snapshot(python)
    result = {"ok": exit_code == 0, "python": python, "checkpoint": checkpoint["id"]}
    details = {"reason": reason, "changes": diff(before["packages"], after["packages"])}
    if exit_code != 0:
        details.update(requested=requested, exit_code=exit_code, error=summarize_error(output))
        print(f"{action.capitalize()} failed with exit code {exit_code}.", file=sys.stderr)
    elif action == "install":
        details["installed"] = [
            dict(package=name, **after["packages"][name])
            for name in requested if name in after["packages"]
        ]
    else:
        details["uninstalled_requested"] = requested

    entry_action = action if exit_code == 0 else f"{action}_failed"
    entry = add_history_entry(entry_action, [redact(a) for a in all_args], details, history_path)
    if exit_code == 0 and any(details["changes"].values()):
        print(f"To undo this, run: {rollback_command(python, history_path)} (add --dry-run to preview)")
    result.update(entry)
    return result


# --- checkpoint / rollback ---

def create_checkpoint(name=None, history_path=None, python=None):
    """Saves the current state of the environment."""
    snap = snapshot(resolve_python(explicit=python))
    store = CheckpointStore(get_history_path(history_path))
    if name and (name.isdigit() or any(c["name"] == name for c in store.for_env(snap))):
        raise PseqError(f"Can't use '{name}' as a name: it is a number or already taken.")
    checkpoint = store.add(snap, kind="named", name=name)
    label = f" '{name}'" if name else ""
    print(f"Saved checkpoint {checkpoint['id']}{label} with {len(snap['packages'])} packages.")
    return {"ok": True, "checkpoint": checkpoint["id"], "name": name, "packages": len(snap["packages"])}


def _kept_packages(snap):
    """Returns packages that rollback must leave alone: the installer, and pseq if it lives here."""
    kept = {"pip", "pip-sequencer"}
    if os.path.realpath(snap["prefix"]) == os.path.realpath(sys.prefix):
        kept.add("packaging")
    return kept


def _rollback_plan(current, target, kept):
    """Returns (packages to install, names to remove) to get from one state to another."""
    install = {n: p for n, p in target.items() if current.get(n) != p and n not in kept}
    remove = [n for n in current if n not in target and n not in kept]
    return install, remove


def rollback(backend=None, ref=None, dry_run=False, pip_args=None, history_path=None, python=None):
    """Restores the environment to a checkpoint, by default the state before the last change."""
    history_path = get_history_path(history_path)
    load_history(history_path)
    python = resolve_python(backend or "pip", python)
    before = snapshot(python)
    store = CheckpointStore(history_path)
    target = store.find(ref, before) if ref else store.undo_target(before)

    if not backend:
        backend = "pip" if "pip" in before["packages"] or not is_uv_available() else "uv"
    kept = _kept_packages(before)
    install, remove = _rollback_plan(before["packages"], target["packages"], kept)
    result = {
        "ok": True, "action": "rollback", "python": python, "checkpoint": target["id"], "dry_run": dry_run,
        "install": {n: p.get("source") or p["version"] for n, p in install.items()}, "remove": remove,
    }
    print(f"Rolling back {python} to checkpoint {target['id']} from {target['created']}:")
    for name, version in result["install"].items():
        print(f"  install {name} {version}")
    for name in remove:
        print(f"  remove  {name}")
    if not install and not remove:
        print("  nothing to change")
    if dry_run:
        return result

    specs = [arg for name, package in install.items() for arg in install_args(name, package)]
    # The checkpoint is already resolved, so dependencies must not be resolved again
    options = ["--no-deps", "--force-reinstall"] + (pip_args or [])
    if specs:
        # Check that everything is still available before changing anything
        exit_code, output = run_backend(backend, python, "install", ["--dry-run"] + options + specs, check=True)
        if exit_code != 0 and "no such option: --dry-run" not in output: # pip before 22.2
            raise PseqError("Rollback stopped before changing anything, because some packages can't be "
                            f"installed: {summarize_error(output)}")

    undo = store.add(before, kind="before-rollback")
    errors = []
    # Remove first: packages can share files, so removing last could break restored ones
    for action, args in (("uninstall", remove), ("install", specs)):
        if not args:
            continue
        args = ["-y"] + args if (action, backend) == ("uninstall", "pip") else args
        exit_code, output = run_backend(backend, python, action, options + args if action == "install" else args)
        if exit_code != 0:
            errors.append(summarize_error(output))

    after = snapshot(python)
    left_to_install, left_to_remove = _rollback_plan(after["packages"], target["packages"], kept)
    if left_to_install or left_to_remove:
        result["ok"] = False
        errors.append("Not restored: " + ", ".join([*left_to_install, *left_to_remove]))
        result["error"] = "\n".join(errors)
        print(f"Rollback incomplete. {result['error']}", file=sys.stderr)
    else:
        store.set_head(target)
        print(f"Restored checkpoint {target['id']}. To reverse this, run: "
              f"{rollback_command(python, history_path, undo['id'])}")
    result["undo_checkpoint"] = undo["id"]
    entry = add_history_entry("rollback" if result["ok"] else "rollback_failed", [str(target["id"])], {
        "changes": diff(before["packages"], after["packages"]), "error": result.get("error"),
    }, history_path)
    result["sequence"] = entry["sequence"]
    return result


# --- status ---

def unresolved_failures(history):
    """Returns the latest failed install of each package that hasn't been installed since."""
    failures = {}
    for entry in history:
        if entry.get("action") == "install_failed":
            for name in entry.get("requested") or [" ".join(entry["command"])]:
                failures.pop(name, None) # Keep the most recent last
                failures[name] = entry
        for item in entry.get("installed") or []:
            failures.pop(normalize_name(item["package"]), None)
    return [{"package": n, "sequence": e["sequence"], "error": e.get("error")} for n, e in failures.items()]


def status(history_path=None, python=None, limit=10):
    """Shows the environment, recent changes, failed installs and checkpoints."""
    history_path = get_history_path(history_path)
    history = load_history(history_path)
    snap = snapshot(resolve_python(explicit=python))
    checkpoints = CheckpointStore(history_path).for_env(snap)
    result = {
        "ok": True,
        "python": snap["python"],
        "packages": len(snap["packages"]),
        "recent": history[-limit:],
        "failures": unresolved_failures(history)[-limit:],
        "checkpoints": [
            {key: c[key] for key in ("id", "name", "kind", "created")} for c in checkpoints[-limit:]
        ],
    }

    print(f"Environment: {result['python']} ({result['packages']} packages)")
    print("\nRecent changes:" if result["recent"] else "\nNo recorded changes.")
    for entry in result["recent"]:
        reason = f"  ({entry['reason']})" if entry.get("reason") else ""
        print(f"  {entry['sequence']:>3}  {entry['action']:<16} {' '.join(entry['command'])}{reason}")
    if result["failures"]:
        print("\nFailed installs:")
        for failure in result["failures"]:
            print(f"  {failure['sequence']:>3}  {failure['package']}: {(failure['error'] or '').splitlines()[0]}")
    if result["checkpoints"]:
        print("\nCheckpoints (restore with 'pseq rollback ID', preview with --dry-run):")
        for c in result["checkpoints"]:
            print(f"  {c['id']:>3}  {c['created'][:19]}  {c['name'] or c['kind']}")
    return result


# --- replay ---

def _replay_specs(entry):
    """Returns the install arguments for each package of a history or export entry, or None if malformed."""
    # Export entries have no action; recognise them by shape, since the file can have any name
    items = entry.get("packages") if entry.get("action") is None else entry.get("installed")
    if not isinstance(items, list) or not items:
        return None
    specs = []
    for item in items:
        if not isinstance(item, dict) or not item.get("package"):
            return None
        if item.get("version"):
            specs.append(install_args(item["package"], item))
        else:
            print(f"Warning: Version missing for '{item['package']}'. Installing without constraint.")
            specs.append([item["package"]])
    return specs


def replay_install(backend, history_path=None, start_step=1, end_step=None, target_file=None, python=None):
    """Replays the installation sequence.

    Succeeds only if at least one step was replayed and none failed.
    """
    path = target_file or get_history_path(history_path)
    if not os.path.exists(path):
        raise PseqError(f"Replay file not found: {path}")
    history = load_history(path)
    python = resolve_python(backend, python)
    print(f"Replaying {path} using the '{backend}' backend")

    result = {"ok": False, "action": "replay", "python": python, "file": path, "steps": [], "skipped": []}
    for entry in history:
        seq = entry.get("sequence", 0)
        if seq < start_step or (end_step is not None and seq > end_step):
            continue
        if entry.get("action") not in (None, "install"):
            print(f"Skipping step {seq}: Action '{entry['action']}' is not replayed.")
            continue
        specs = _replay_specs(entry)
        if specs is None:
            print(f"Skipping step {seq}: No valid package list found.")
            result["skipped"].append(seq)
            continue

        print(f"\n--- Replaying step {seq} ---")
        for spec in specs:
            exit_code, output = run_backend(backend, python, "install", spec)
            if exit_code != 0:
                result.update(failed_step=seq, error=f"Step {seq} failed on {spec[-1]}: {summarize_error(output)}")
                print(f"Replay stopped after {len(result['steps'])} step(s). {result['error']}", file=sys.stderr)
                return result
        result["steps"].append(seq)

    if not result["steps"]:
        raise PseqError(f"No install steps to replay in {path}.")
    result["ok"] = True
    print(f"\nReplay completed: {len(result['steps'])} step(s).")
    return result


# --- export ---

def export_sequence(history_path=None, export_file_path=None, python=None):
    """Exports the install steps of the packages that are still installed, at their current versions."""
    history_path = get_history_path(history_path)
    history = load_history(history_path)
    if not history:
        raise PseqError(f"History file '{history_path}' is empty or not found. Cannot export.")
    python = resolve_python(explicit=python)
    installed = snapshot(python)["packages"]

    sequence = []
    exported = set()
    for entry in history:
        if entry.get("action") != "install":
            continue
        names = [normalize_name(i["package"]) for i in entry.get("installed") or [] if i.get("package")]
        # Skip packages that were removed since, or are covered by an earlier step
        new = [name for name in dict.fromkeys(names) if name in installed and name not in exported]
        if new:
            exported.update(new)
            sequence.append({
                "sequence": entry["sequence"],
                "packages": [dict(package=name, **installed[name]) for name in new],
            })
    if not sequence:
        raise PseqError("No recorded install matches the currently installed packages. Nothing exported.")

    export_path = get_export_path(export_file_path)
    write_json(sequence, export_path)
    print(f"Exported {len(sequence)} steps with {len(exported)} packages to {export_path}")

    freeze = _freeze(python, "pip" in installed)
    with open(FREEZE_FILE_NAME, "w", encoding="utf-8") as f:
        f.write(freeze)
    print(f"Saved all installed packages (no sequence) to {FREEZE_FILE_NAME}")
    return {"ok": True, "action": "export", "file": export_path, "steps": len(sequence), "packages": sorted(exported)}


def _freeze(python, has_pip):
    command = [python, "-m", "pip", "freeze"] if has_pip else ["uv", "pip", "freeze", "--python", python]
    try:
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                universal_newlines=True, encoding="utf-8", errors="replace")
    except OSError as e:
        raise PseqError(f"Could not create {FREEZE_FILE_NAME}: {e}")
    if result.returncode != 0:
        raise PseqError(f"Could not create {FREEZE_FILE_NAME}: {summarize_error(result.stderr)}")
    return result.stdout
