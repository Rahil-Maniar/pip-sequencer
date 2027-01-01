import atexit
import contextlib
import functools
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

from pip_sequencer import cli
from pip_sequencer.environment import snapshot, venv_python


def write(path, content):
    with open(path, "w", encoding="utf-8") as f:
        f.write(content if isinstance(content, str) else json.dumps(content))


def make_wheel(directory, name, version, requires=(), files=None):
    """Creates a minimal wheel."""
    info = f"{name}-{version}.dist-info"
    files = dict(files or {f"{name}.py": f"version = '{version}'\n"})
    files[f"{info}/METADATA"] = "\n".join(
        ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"] + [f"Requires-Dist: {r}" for r in requires]) + "\n"
    files[f"{info}/WHEEL"] = "Wheel-Version: 1.0\nGenerator: tests\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    files[f"{info}/RECORD"] = "".join(f"{path},,\n" for path in [*files, f"{info}/RECORD"])
    with zipfile.ZipFile(os.path.join(directory, f"{name}-{version}-py3-none-any.whl"), "w") as wheel:
        for path, content in files.items():
            wheel.writestr(path, content)


@functools.lru_cache(maxsize=None)
def make_environment():
    """Creates a virtual environment and some wheels, shared by all tests. Returns their paths."""
    tmp = tempfile.TemporaryDirectory()
    atexit.register(tmp.cleanup)
    wheels = os.path.join(tmp.name, "wheels")
    os.mkdir(wheels)
    make_wheel(wheels, "app", "1.0", ["lib"])
    make_wheel(wheels, "app", "2.0", ["lib"])
    make_wheel(wheels, "lib", "1.0")
    make_wheel(wheels, "one", "1.0", files={"shared.py": "owner = 'one'\n"})
    make_wheel(wheels, "two", "1.0", files={"shared.py": "owner = 'two'\n"})
    venv = os.path.join(tmp.name, "venv")
    subprocess.run([sys.executable, "-m", "venv", venv], check=True)
    return venv, wheels


class PseqTestCase(unittest.TestCase):
    """Runs pseq in a temporary directory against a real virtual environment, without network access.

    Available packages: app 1.0 and 2.0 (which need lib), lib 1.0, and one and two, which share a file.
    """

    @classmethod
    def setUpClass(cls):
        cls.venv, cls.wheels = make_environment()
        cls.python = venv_python(cls.venv)
        cls.env = mock.patch.dict(os.environ, {
            "PIP_NO_INDEX": "1", "PIP_FIND_LINKS": cls.wheels,
            "UV_NO_INDEX": "1", "UV_FIND_LINKS": cls.wheels, "UV_OFFLINE": "1",
        })
        cls.env.start()
        for name in ("VIRTUAL_ENV", "CONDA_PREFIX", "CLAUDE_PROJECT_DIR"):
            os.environ.pop(name, None)

    @classmethod
    def tearDownClass(cls): # addClassCleanup needs Python 3.8
        cls.env.stop()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        self.dir = os.path.realpath(tmp.name)
        os.chdir(self.dir)
        self.addCleanup(self.pip, "uninstall", "-y", "app", "lib", "one", "two")

    def pip(self, *args, check=True):
        result = subprocess.run([self.python, "-m", "pip", *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        output = result.stdout.decode("utf-8", "replace")
        if check:
            self.assertEqual(result.returncode, 0, output)
        return output

    def pseq(self, *args, expect=0):
        """Runs the CLI, checks its exit code, and returns its stdout."""
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["pseq", *args]), contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as cm:
            cli.main()
        self.assertEqual(cm.exception.code, expect, stdout.getvalue() + stderr.getvalue())
        return stdout.getvalue()

    def pseq_json(self, *args, expect=0):
        """Like pseq, but uses the test environment and returns the parsed JSON output."""
        end = args.index("--") if "--" in args else len(args)
        return json.loads(self.pseq(*args[:end], "--python", self.venv, "--json", *args[end:], expect=expect))

    def installed(self):
        packages = snapshot(self.python)["packages"]
        return {n: p["version"] for n, p in packages.items() if n not in ("pip", "setuptools")}

    def history(self):
        """Returns the recorded steps, without the entry that describes the file."""
        with open(".pip_sequence.json", encoding="utf-8") as f:
            about, *steps = json.load(f)
        self.assertEqual((about["sequence"], about["action"]), (0, "about"))
        return steps
