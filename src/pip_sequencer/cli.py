"""The pseq command line."""
import argparse
import contextlib
import json
import sys

from . import agents, recorder
from .environment import PseqError
from .history import get_export_path, get_history_path


class PseqArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that leaves backend arguments alone.

    With passthrough, everything except pseq's own options goes to the backend, because
    argparse rejects options it doesn't know, such as the -r in 'install -r requirements.txt'.
    With takes_backend_args, only what follows '--' does.
    """

    def __init__(self, *args, passthrough=False, takes_backend_args=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.passthrough = passthrough
        self.takes_backend_args = passthrough or takes_backend_args

    def parse_known_args(self, args=None, namespace=None):
        if not self.takes_backend_args:
            return super().parse_known_args(args, namespace)

        args = list(args or [])
        split_at = args.index("--") if "--" in args else len(args)
        args, backend_args = args[:split_at], args[split_at + 1:]
        if self.passthrough:
            namespace = argparse.Namespace(**self._defaults)
            namespace.packages = self._take_own_options(args, namespace)
            if not namespace.packages and not backend_args:
                self.error("the following arguments are required: packages")
            extras = []
        else:
            namespace, extras = super().parse_known_args(args, namespace)
        namespace.backend_args = backend_args
        return namespace, extras

    def _take_own_options(self, args, namespace):
        """Stores pseq's own options in the namespace and returns the other arguments."""
        namespace.json, namespace.reason, namespace.python = False, None, None
        rest = []
        args = iter(args)
        for arg in args:
            name, has_value, value = arg.partition("=")
            if arg in ("-h", "--help"):
                self.print_help()
                self.exit()
            elif arg == "--json":
                namespace.json = True
            elif name in ("--reason", "--python"):
                value = value if has_value else next(args, None)
                if not value:
                    self.error(f"argument {name}: expected one argument")
                setattr(namespace, name[2:], value)
            else:
                rest.append(arg)
        return rest


# --- Argument definitions ---

def add_common_options(parser):
    parser.add_argument("--json", action="store_true", help="Print the result as JSON, and everything else to stderr.")
    parser.add_argument("--python", metavar="PATH", help="Interpreter or virtual environment to use.")


def add_backend_actions(subparsers, backend):
    """Adds the actions that use a backend. For rollback, None picks whichever is available."""
    label = backend or "pip"

    for action in ("install", "uninstall"):
        parser = subparsers.add_parser(
            action, passthrough=True,
            help=f"{action.capitalize()} packages using '{label}' and record it.",
            description=f"Wraps '{label} {action}'. Any of its options can be used too.",
        )
        # Only for the help: see PseqArgumentParser
        parser.add_argument("packages", nargs="+", help="Packages, or -r FILE for a requirements file.")
        parser.add_argument("--reason", metavar="TEXT", help="Why, to be saved in the history.")
        add_common_options(parser)
        parser.set_defaults(backend=label)

    parser = subparsers.add_parser(
        "replay",
        help=f"Replay installs from history or an export using '{label}'.",
        description="Installs the recorded packages again, in the same order.",
    )
    parser.add_argument(
        "--from-export", metavar="EXPORT_FILE", nargs="?", const=get_export_path(),
        help="Replay an export file instead of the history. Without a path: pip_sequence_export.json.",
    )
    parser.add_argument("--start", type=int, default=1, metavar="N", help="First sequence number to replay.")
    parser.add_argument("--end", type=int, metavar="N", help="Last sequence number to replay.")
    add_common_options(parser)
    parser.set_defaults(backend=label)

    parser = subparsers.add_parser(
        "rollback", takes_backend_args=True,
        help="Undo the last change, or restore a checkpoint.",
        description="Restores every package, dependencies included. Without a checkpoint, undoes the last "
                    "change; repeat to go further back. Put install options such as --index-url after '--'.",
    )
    parser.add_argument("checkpoint", nargs="?", help="Checkpoint ID or name, as shown by 'pseq status'.")
    parser.add_argument("--dry-run", action="store_true", help="Show what would change, without doing it.")
    add_common_options(parser)
    parser.set_defaults(backend=backend)


def build_parser():
    parser = PseqArgumentParser(
        prog="pseq",
        description="Snapshot a Python virtualenv, record its pip/uv changes, and roll them back.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  pseq install requests              # Install using pip (default)
  pseq uv install flask              # Install using uv
  pseq rollback --dry-run --json     # Preview undoing the last change
  pseq rollback                      # Undo it, restoring the exact earlier versions
  pseq status                        # Show changes, failures and checkpoints
  pseq init claude                   # Record what Claude Code installs (or: pseq init codex)
  pseq export -o my_sequence.json    # Export the current state
  pseq replay --from-export my_sequence.json
""",
    )
    parser.add_argument("--file", "-f", metavar="HISTORY_FILE", default=get_history_path(),
                        help="History file (default: .pip_sequence.json in the current directory).")
    subparsers = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    add_backend_actions(subparsers, None)

    for backend in ("pip", "uv"):
        backend_parser = subparsers.add_parser(backend, help=f"Use {backend} for the action that follows.")
        add_backend_actions(backend_parser.add_subparsers(dest="command", required=True, metavar="ACTION"), backend)

    checkpoint = subparsers.add_parser("checkpoint", help="Save the environment's current state, to roll back to.")
    checkpoint.add_argument("name", nargs="?", help="Name to use with 'pseq rollback'.")
    add_common_options(checkpoint)

    status = subparsers.add_parser("status", help="Show recent changes, failed installs and checkpoints.")
    status.add_argument("--limit", type=int, default=10, metavar="N", help="How many of each (default: 10).")
    add_common_options(status)

    export = subparsers.add_parser(
        "export", help=f"Export the current state's install sequence and {recorder.FREEZE_FILE_NAME}.")
    export.add_argument("--output", "-o", metavar="EXPORT_FILE", default=get_export_path(),
                        help="Export file (default: pip_sequence_export.json in the current directory).")
    add_common_options(export)

    init = subparsers.add_parser("init", help="Record the package changes of a coding agent automatically.")
    init.add_argument("agent", choices=list(agents.AGENTS), help="The agent to set up, in the current project.")
    init.add_argument("--shared", action="store_true",
                      help="Write settings that can be committed, for everyone who has pseq in their PATH.")
    init.add_argument("--remove", action="store_true", help="Remove the hooks again.")
    init.add_argument("--json", action="store_true", help="Print the result as JSON.")

    hook = subparsers.add_parser("hook", description="Called by the hooks that 'pseq init' sets up.")
    hook.add_argument("agent", choices=list(agents.AGENTS))
    return parser


# --- Running ---

def run(args):
    """Runs the requested command and returns its result."""
    if args.command in ("install", "uninstall"):
        record = recorder.record_install if args.command == "install" else recorder.record_uninstall
        return record(args.backend, args.packages, args.backend_args, args.file, args.python, args.reason)
    if args.command == "replay":
        return recorder.replay_install(args.backend, args.file, args.start, args.end, args.from_export, args.python)
    if args.command == "rollback":
        return recorder.rollback(args.backend, args.checkpoint, args.dry_run, args.backend_args, args.file, args.python)
    if args.command == "checkpoint":
        return recorder.create_checkpoint(args.name, args.file, args.python)
    if args.command == "status":
        return recorder.status(args.file, args.python, args.limit)
    if args.command == "export":
        return recorder.export_sequence(args.file, args.output, args.python)
    return agents.init_agent(args.agent, args.shared, args.remove)


def main():
    # Backend output may not be printable in a Windows console's encoding
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError):
            stream.reconfigure(errors="replace")

    args = build_parser().parse_args()
    if args.command == "hook":
        agents.run_hook(args.agent)
        sys.exit(0)

    try:
        with contextlib.redirect_stdout(sys.stderr) if args.json else contextlib.nullcontext():
            result = run(args)
    except (PseqError, OSError, ValueError) as e:
        result = {"ok": False, "error": str(e)}
        print(f"Error: {e}", file=sys.stderr)
    if args.json:
        print(json.dumps(result, indent=2))
    sys.exit(0 if result["ok"] else 1)


if __name__ == "__main__":
    main()
