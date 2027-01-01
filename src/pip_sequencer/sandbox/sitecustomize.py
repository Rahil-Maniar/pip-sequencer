"""Lets pip work in the sandboxes of coding agents on Windows, where it can otherwise hang forever.

Recent Python versions give temporary folders permissions that lock out the sandboxed process itself,
and tempfile retries almost endlessly in folders where it may not create files.

Python runs this file at startup if its folder is in PYTHONPATH. run_backend only does that for pip,
and only if it is needed. pip builds packages in other Python processes, which get it as well.
"""
import os
import subprocess
import sys
import tempfile

_folder = os.path.dirname(os.path.abspath(__file__))
_real_mkdir = os.mkdir
_real_popen_init = subprocess.Popen.__init__


def _mkdir(path, mode=0o777, **options):
    _real_mkdir(path, 0o777 if mode == 0o700 else mode, **options)


def _popen_init(self, *args, **options):
    # pip replaces PYTHONPATH for builds
    env = dict(os.environ if options.get("env") is None else options["env"])
    paths = env["PYTHONPATH"].split(os.pathsep) if env.get("PYTHONPATH") else []
    if _folder not in paths:
        env["PYTHONPATH"] = os.pathsep.join([_folder] + paths)
    options["env"] = env
    _real_popen_init(self, *args, **options)


os.mkdir = _mkdir
tempfile.TMP_MAX = 100
subprocess.Popen.__init__ = _popen_init

# Run the sitecustomize that this one hides, if any. pip isolates builds with one
sys.path[:] = [p for p in sys.path if os.path.normcase(os.path.abspath(p)) != os.path.normcase(_folder)]
_this_module = sys.modules.pop("sitecustomize", None)
try:
    import sitecustomize # noqa: F401
except ImportError as e:
    if e.name != "sitecustomize":
        raise
    if _this_module:
        sys.modules["sitecustomize"] = _this_module
