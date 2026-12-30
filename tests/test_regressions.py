"""Run with: python -m unittest discover tests (after installing the package)."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from pip_sequencer import cli, recorder
from pip_sequencer.packages import get_installed_versions, parse_requested_names


class PseqTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)

        patcher = mock.patch.object(recorder, "run_pip_install", return_value=True)
        self.install = patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, path, content):
        with open(path, "w", encoding="utf-8") as f:
            f.write(content if isinstance(content, str) else json.dumps(content))

    def history(self):
        with open(".pip_sequence.json", encoding="utf-8") as f:
            return json.load(f)

    def pseq(self, *args):
        """Runs the CLI and returns its exit code."""
        with mock.patch.object(sys, "argv", ["pseq", *args]), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit) as cm:
            cli.main()
        return cm.exception.code


class ImportTest(unittest.TestCase):
    def test_works_without_pkg_resources(self):
        code = "import sys; sys.modules['pkg_resources'] = None; import pip_sequencer.cli"
        subprocess.run([sys.executable, "-c", code], check=True)

    def test_finds_installed_packages(self):
        self.assertIn("packaging", get_installed_versions())


class InstallTest(PseqTestCase):
    def test_requirements_file(self):
        self.write("r.txt", "packaging\n")
        for prefix in ([], ["pip"]):
            with self.subTest(prefix=prefix):
                self.assertEqual(self.pseq(*prefix, "install", "-r", "r.txt"), 0)
                self.install.assert_called_with("pip", ["-r", "r.txt"], [])
                version = get_installed_versions()["packaging"]
                self.assertEqual(self.history()[-1]["installed"], [{"package": "packaging", "version": version}])

    def test_backend_args(self):
        self.pseq("install", "packaging", "--upgrade", "--", "--no-cache-dir")
        self.install.assert_called_with("pip", ["packaging", "--upgrade"], ["--no-cache-dir"])

    def test_failed_install(self):
        self.install.return_value = False
        self.assertEqual(self.pseq("install", "packaging"), 1)
        self.assertFalse(os.path.exists(".pip_sequence.json"))

    def test_usage(self):
        self.assertEqual(self.pseq("install"), 2)
        self.assertEqual(self.pseq("install", "--help"), 0)


class UninstallTest(PseqTestCase):
    def test_only_pip_gets_yes_option(self):
        for backend, expected in (("pip", ["uninstall", "-y", "six"]), ("uv", ["uninstall", "six"])):
            with self.subTest(backend=backend), \
                    mock.patch.object(recorder.shutil, "which", return_value="uv"), \
                    mock.patch.object(recorder.subprocess, "run") as run:
                self.assertEqual(self.pseq(backend, "uninstall", "six", "-y"), 0)
                self.assertEqual(run.call_args[0][0][-len(expected):], expected)
                self.assertEqual(self.history()[-1]["uninstalled_requested"], ["six"])


class RequestedNamesTest(PseqTestCase):
    def test_skips_options_and_keeps_order(self):
        args = ["Zope.Interface>=5", "-i", "https://example.test", "--upgrade", "a_b[x]==1", "zope-interface"]
        self.assertEqual(parse_requested_names(args), ["zope-interface", "a-b"])

    def test_requirements_file_syntax(self):
        os.mkdir("sub")
        self.write("sub/nested.txt", "nested\n-r ../r.txt\n")
        self.write("r.txt", "\ufeff# comment\none==1.0 \\\n    --hash=sha256:abc\n"
                            "-r sub/nested.txt\n--no-binary :all:\ntwo # note\n"
                            "three; python_version < '3'\nfour @ https://example.test/four.zip#egg=four\n")
        for args in (["-r", "r.txt"], ["-rr.txt"], ["--requirement=r.txt"]):
            with self.subTest(args=args):
                self.assertEqual(parse_requested_names(args), ["one", "nested", "two", "four"])


class ReplayTest(PseqTestCase):
    export = [{"sequence": 2, "packages": [{"package": "six", "version": "1.17.0"}]}]

    def test_export_with_custom_name(self):
        self.write("custom.json", self.export)
        self.assertEqual(self.pseq("replay", "--from-export", "custom.json"), 0)
        self.install.assert_called_once_with("pip", ["six==1.17.0"])

    def test_history(self):
        self.write(".pip_sequence.json", [
            {"sequence": 1, "action": "install", "installed": [{"package": "six", "version": "1.17.0"}]},
            {"sequence": 2, "action": "uninstall", "uninstalled_requested": ["six"]},
        ])
        self.assertEqual(self.pseq("replay"), 0)
        self.install.assert_called_once_with("pip", ["six==1.17.0"])

    def test_failures_exit_nonzero(self):
        self.write("custom.json", self.export)
        self.write("bad.json", "{")
        self.assertEqual(self.pseq("replay"), 1) # No history
        self.assertEqual(self.pseq("replay", "--from-export", "missing.json"), 1)
        self.assertEqual(self.pseq("replay", "--from-export", "bad.json"), 1)
        self.assertEqual(self.pseq("replay", "--from-export", "custom.json", "--start", "9"), 1)
        self.install.return_value = False
        self.assertEqual(self.pseq("replay", "--from-export", "custom.json"), 1)


if __name__ == "__main__":
    unittest.main()
