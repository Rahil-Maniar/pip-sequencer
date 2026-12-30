"""Snapshots of an environment that can be restored.

Each checkpoint's parent is the one to go back to after it, and "head" is where
undo starts for each environment. This keeps repeated rollbacks moving backwards
instead of bouncing between the last two states.
"""
import json
import os
from datetime import datetime, timezone

from .environment import PseqError
from .history import write_json

STATE_DIR_NAME = ".pseq"
MAX_AUTOMATIC = 50


def state_dir(history_path):
    """Returns the directory for local state, which is kept next to the history file."""
    path = os.path.join(os.path.dirname(os.path.abspath(history_path)), STATE_DIR_NAME)
    os.makedirs(path, exist_ok=True)
    ignore = os.path.join(path, ".gitignore")
    if not os.path.exists(ignore): # Checkpoints describe this machine only
        with open(ignore, "w", encoding="utf-8") as f:
            f.write("*\n")
    return path


def _env_key(snap):
    return os.path.normcase(os.path.realpath(snap["prefix"]))


class CheckpointStore:
    def __init__(self, history_path):
        self.path = os.path.join(state_dir(history_path), "checkpoints.json")
        self.data = {"next": 1, "head": {}, "checkpoints": []}
        if os.path.exists(self.path):
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    self.data = json.load(f)
            except ValueError as e:
                raise PseqError(f"Could not read {self.path}: {e}. Move it away to start fresh.")

    def get(self, checkpoint_id):
        return next((c for c in self.data["checkpoints"] if c["id"] == checkpoint_id), None)

    def for_env(self, snap):
        return [c for c in self.data["checkpoints"] if c["env"] == _env_key(snap)]

    def find(self, ref, snap):
        """Returns the checkpoint with an ID or name in the environment of a snapshot."""
        matches = [c for c in self.for_env(snap) if str(c["id"]) == ref or c["name"] == ref]
        if not matches:
            raise PseqError(f"No checkpoint '{ref}' for the environment {snap['prefix']}. See 'pseq status'.")
        return matches[-1]

    def add(self, snap, kind="auto", name=None):
        """Saves a snapshot and returns its checkpoint, reusing the last one if nothing changed."""
        env = _env_key(snap)
        head = self.data["head"].get(env)
        if kind == "auto":
            latest = self.get(head)
            if latest and latest["packages"] == snap["packages"]:
                return latest

        checkpoint = {
            "id": self.data["next"],
            "name": name,
            "kind": kind,
            "created": datetime.now(timezone.utc).isoformat(),
            "env": env,
            "parent": head,
            "packages": snap["packages"],
        }
        self.data["next"] += 1
        self.data["checkpoints"].append(checkpoint)
        if kind != "before-rollback":
            self.data["head"][env] = checkpoint["id"]
        self._prune()
        self.save()
        return checkpoint

    def set_head(self, checkpoint):
        self.data["head"][checkpoint["env"]] = checkpoint["id"]
        self.save()

    def undo_target(self, snap):
        """Returns the most recent earlier state that differs from the current one."""
        checkpoint = self.get(self.data["head"].get(_env_key(snap)))
        while checkpoint and checkpoint["packages"] == snap["packages"]:
            checkpoint = self.get(checkpoint["parent"])
        if not checkpoint:
            raise PseqError(f"Nothing to undo: no earlier checkpoint differs from the environment {snap['prefix']}.")
        return checkpoint

    def _prune(self):
        automatic = [c for c in self.data["checkpoints"] if c["kind"] != "named"]
        heads = set(self.data["head"].values())
        dropped = {c["id"] for c in automatic[:-MAX_AUTOMATIC]} - heads
        self.data["checkpoints"] = [c for c in self.data["checkpoints"] if c["id"] not in dropped]

    def save(self):
        write_json(self.data, self.path)
