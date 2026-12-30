import json
import os
from datetime import datetime, timezone

HISTORY_FILE_NAME = ".pip_sequence.json"
EXPORT_FILE_NAME = "pip_sequence_export.json"

def get_history_path(path=None):
    """Determines the path to the history file."""
    return path or os.path.join(os.getcwd(), HISTORY_FILE_NAME)

def get_export_path(path=None):
    """Determines the path for the exported sequence file."""
    return path or os.path.join(os.getcwd(), EXPORT_FILE_NAME)

def write_json(data, path):
    """Writes JSON so that an interruption can't leave a half-written file."""
    temp_path = f"{path}.{os.getpid()}.tmp"
    with open(temp_path, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2)
    os.replace(temp_path, path)

def load_history(path=None):
    """Loads the installation history from the JSON file.

    Raises ValueError for an unreadable file, so that it is never overwritten.
    """
    history_path = get_history_path(path)
    if not os.path.exists(history_path):
        return []
    with open(history_path, 'r', encoding='utf-8') as f:
        content = f.read()
    try:
        history = json.loads(content) if content.strip() else []
    except ValueError as e:
        raise ValueError(f"Could not read history file {history_path}: {e}")
    if not isinstance(history, list):
        raise ValueError(f"Could not read history file {history_path}: expected a list of steps")
    return history

def add_history_entry(action, command_args, details, path=None):
    """Appends an entry to the history file and returns it."""
    history = load_history(path)
    entry = {
        "sequence": max((e.get("sequence", 0) for e in history), default=0) + 1,
        "action": action,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "command": command_args,
    }
    entry.update((key, value) for key, value in details.items() if value is not None)
    history.append(entry)
    write_json(history, get_history_path(path))
    print(f"Recorded {action} step {entry['sequence']} to {get_history_path(path)}")
    return entry
