"""Tests of the commands. Run all tests with: python -m unittest discover tests"""
import json
import os
import shlex
import shutil
import subprocess
import sys
import unittest
from unittest import mock

from helpers import PseqTestCase, write
from pip_sequencer import environment
from pip_sequencer.packages import parse_requested_names


class ImportTest(unittest.TestCase):
    def test_works_without_pkg_resources(self):
        code = "import sys; sys.modules['pkg_resources'] = None; import pip_sequencer.cli"
        subprocess.run([sys.executable, "-c", code], check=True)


class RequestedNamesTest(PseqTestCase):
    def test_skips_options_and_keeps_order(self):
        args = ["Zope.Interface>=5", "-i", "https://example.test", "--upgrade", "a_b[x]==1", "zope-interface"]
        self.assertEqual(parse_requested_names(args), ["zope-interface", "a-b"])

    def test_requirements_file_syntax(self):
        os.mkdir("sub")
        write("sub/nested.txt", "nested\n-r ../r.txt\n")
        write("r.txt", "\ufeff# comment\none==1.0 \\\n    --hash=sha256:abc\n"
                       "-r sub/nested.txt\n--no-binary :all:\ntwo # note\n"
                       "three; python_version < '3'\nfour @ https://example.test/four.zip#egg=four\n")
        for args in (["-r", "r.txt"], ["-rr.txt"], ["--requirement=r.txt"]):
            with self.subTest(args=args):
                self.assertEqual(parse_requested_names(args), ["one", "nested", "two", "four"])
        self.assertEqual(parse_requested_names(["-r", "../r.txt"], os.path.abspath("sub")), ["one", "nested", "two", "four"])


class RecordTest(PseqTestCase):
    def test_install(self):
        result = self.pseq_json("install", "app==1.0", "--reason", "for the demo", "--", "--no-cache-dir")
        entry = self.history()[0]
        self.assertEqual(entry["command"], ["app==1.0", "--no-cache-dir"])
        self.assertEqual(entry["reason"], "for the demo")
        self.assertEqual(entry["installed"], [{"package": "app", "version": "1.0"}])
        self.assertEqual(entry["changes"]["added"], {"app": "1.0", "lib": "1.0"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["sequence"], 1)

    def test_requirements_file(self):
        write("r.txt", "lib\n")
        self.pseq_json("pip", "install", "-r", "r.txt")
        self.assertEqual(self.history()[0]["installed"], [{"package": "lib", "version": "1.0"}])

    def test_failed_install(self):
        result = self.pseq_json("install", "missing", "-i", "https://user:secret@example.test", expect=1)
        self.assertFalse(result["ok"])
        self.assertIn("missing", result["error"])
        entry = self.history()[0]
        self.assertEqual((entry["action"], entry["requested"]), ("install_failed", ["missing"]))
        self.assertNotIn("secret", str(entry))
        self.assertEqual(self.pseq_json("status")["failures"][0]["package"], "missing")

    def test_uninstall(self):
        self.pip("install", "lib")
        self.pseq_json("uninstall", "lib", "-y")
        self.assertEqual(self.installed(), {})
        self.assertEqual(self.history()[0]["uninstalled_requested"], ["lib"])

    def test_history_explains_itself(self):
        # As written by versions before 0.8
        write(".pip_sequence.json", [{"sequence": 1, "action": "install", "command": ["old"], "installed": []}])
        self.assertEqual(self.pseq_json("install", "lib")["sequence"], 2)
        self.pseq_json("uninstall", "lib")
        with open(".pip_sequence.json", encoding="utf-8") as f:
            entries = json.load(f)
        self.assertIn("pseq rollback", entries[0]["about"])
        self.assertEqual([e["sequence"] for e in entries], [0, 1, 2, 3])
        self.assertEqual([e["sequence"] for e in self.pseq_json("status")["recent"]], [1, 2, 3])

    def test_says_how_to_undo_only_if_something_changed(self):
        self.assertIn("pseq rollback", self.pseq("install", "lib", "--python", self.venv))
        self.assertNotIn("pseq rollback", self.pseq("install", "lib", "--python", self.venv))

    def test_undo_hint_is_for_the_same_environment_and_file(self):
        def hint(output, start):
            line = next(line for line in output.splitlines() if start in line)
            return shlex.split(line.split("run: pseq ")[1].split(" (add")[0])

        # As if pseq would use another environment by default
        with mock.patch.object(environment, "_is_tool_environment", lambda: True):
            undo = hint(self.pseq("-f", "my history.json", "install", "lib", "--python", self.venv), "To undo")
            reverse = hint(self.pseq(*undo), "To reverse")
            self.assertEqual(self.installed(), {})
            self.pseq(*reverse)
            self.assertEqual(self.installed(), {"lib": "1.0"})
            with mock.patch.dict(os.environ, {"VIRTUAL_ENV": self.venv}):
                self.assertEqual(hint(self.pseq("install", "one"), "To undo"), ["rollback"])

    def test_unreadable_history_is_kept(self):
        write(".pip_sequence.json", "[broken")
        self.assertIn("Could not read", self.pseq_json("install", "lib", expect=1)["error"])
        self.assertEqual(self.installed(), {})
        with open(".pip_sequence.json", encoding="utf-8") as f:
            self.assertEqual(f.read(), "[broken")

    def test_usage(self):
        self.pseq("install", expect=2)
        self.pseq("install", "lib", "--reason", expect=2)
        self.pseq("install", "--help")
        self.assertIn("not found", self.pseq("status", "--python", "nowhere", "--json", expect=1))


class RollbackTest(PseqTestCase):
    def test_undoes_changes_one_by_one(self):
        self.pseq_json("install", "lib")
        self.pseq_json("install", "app==1.0")
        self.pseq_json("install", "app==2.0")
        self.pseq_json("rollback")
        self.assertEqual(self.installed(), {"lib": "1.0", "app": "1.0"})
        self.pseq_json("rollback")
        self.assertEqual(self.installed(), {"lib": "1.0"})

        # New changes after a rollback must not lead back to undone states
        self.pseq_json("install", "one")
        self.pseq_json("rollback")
        self.assertEqual(self.installed(), {"lib": "1.0"})
        self.pseq_json("rollback")
        self.assertEqual(self.installed(), {})
        self.assertIn("Nothing to undo", self.pseq_json("rollback", expect=1)["error"])

    def test_restores_removed_packages_and_can_be_reversed(self):
        self.pip("install", "app==1.0")
        self.pseq_json("uninstall", "app", "lib")
        result = self.pseq_json("rollback")
        self.assertEqual(self.installed(), {"lib": "1.0", "app": "1.0"})
        self.pseq_json("rollback", str(result["undo_checkpoint"]))
        self.assertEqual(self.installed(), {})

    def test_named_checkpoint_sees_changes_made_without_pseq(self):
        self.pseq_json("checkpoint", "clean")
        self.pip("install", "app")
        plan = self.pseq_json("rollback", "clean", "--dry-run")
        self.assertEqual(sorted(plan["remove"]), ["app", "lib"])
        self.assertEqual(self.installed(), {"lib": "1.0", "app": "2.0"})
        self.pseq_json("rollback", "clean")
        self.assertEqual(self.installed(), {})
        self.pseq_json("checkpoint", "clean", expect=1)
        self.pseq_json("rollback", "unknown", expect=1)

    def test_packages_that_share_files(self):
        self.pip("install", "one")
        self.pseq_json("uninstall", "one")
        self.pseq_json("install", "two")
        self.pseq_json("rollback", "1")
        output = subprocess.check_output([self.python, "-c", "import shared; print(shared.owner)"])
        self.assertEqual(output.strip(), b"one")

    def test_changes_nothing_if_a_package_is_unavailable(self):
        self.pip("install", "app==1.0")
        self.pseq_json("install", "app==2.0", "one")
        with mock.patch.dict(os.environ, {"PIP_FIND_LINKS": self.dir}):
            result = self.pseq_json("rollback", expect=1)
        if "Not restored" not in result["error"]: # pip before 22.2 can't check first
            self.assertIn("before changing anything", result["error"])
            self.assertEqual(self.installed(), {"lib": "1.0", "app": "2.0", "one": "1.0"})
        self.pseq_json("rollback", "--", "--find-links", self.wheels)
        self.assertEqual(self.installed(), {"lib": "1.0", "app": "1.0"})

    def test_stops_a_check_that_takes_too_long(self):
        self.pip("install", "app==1.0")
        self.pseq_json("install", "app==2.0")
        with mock.patch.dict(os.environ, {"PSEQ_CHECK_TIMEOUT": "0.01"}):
            self.assertIn("didn't finish", self.pseq_json("rollback", expect=1)["error"])
        self.assertEqual(self.installed(), {"lib": "1.0", "app": "2.0"})

    def test_works_when_pip_is_sandboxed(self):
        with mock.patch.object(environment, "_is_sandboxed", lambda python: True):
            self.pseq_json("install", "app==1.0")
            self.pseq_json("install", "app==2.0")
            self.pseq_json("rollback")
            self.assertEqual(self.installed(), {"lib": "1.0", "app": "1.0"})
            self.assertIn("missing", self.pseq_json("install", "missing", expect=1)["error"])

    def test_sandbox_fix_reaches_the_processes_that_pip_starts(self):
        # Like pip's isolated builds, which replace PYTHONPATH and have a sitecustomize of their own
        os.mkdir("build")
        write("build/sitecustomize.py", "import builtins; builtins.build_ran = True")
        write("child.py", "import os, tempfile; print(build_ran, os.mkdir.__name__, tempfile.TMP_MAX)")
        write("parent.py", "import os, subprocess, sys; "
                           "subprocess.run([sys.executable, 'child.py'], env=dict(os.environ, PYTHONPATH='build'), check=True)")
        output = subprocess.check_output(
            [self.python, "parent.py"], env=dict(os.environ, PYTHONPATH=environment._SANDBOX_FIX_DIR))
        self.assertEqual(output.split(), [b"True", b"_mkdir", b"100"])

    @unittest.skipUnless(os.name == "nt", "pip only hangs on Windows")
    def test_detects_a_sandbox(self):
        environment._is_sandboxed.cache_clear()
        self.addCleanup(environment._is_sandboxed.cache_clear)
        self.assertFalse(environment._is_sandboxed(self.python))
        environment._is_sandboxed.cache_clear()
        os.mkdir("locked")
        user = subprocess.check_output(["whoami"]).decode().strip()
        subprocess.run(["icacls", "locked", "/deny", user + ":(WD)"], check=True, stdout=subprocess.DEVNULL)
        self.addCleanup(subprocess.run, ["icacls", os.path.abspath("locked"), "/remove:d", user], stdout=subprocess.DEVNULL)
        with mock.patch.dict(os.environ, {"PIP_CACHE_DIR": os.path.abspath("locked")}):
            self.assertTrue(environment._is_sandboxed(self.python))

    def test_restores_packages_from_files(self):
        self.pip("install", os.path.join(self.wheels, "lib-1.0-py3-none-any.whl"))
        before = environment.snapshot(self.python)
        self.pseq_json("uninstall", "lib")
        self.pseq_json("rollback")
        self.assertEqual(environment.snapshot(self.python), before)

    @unittest.skipUnless(shutil.which("uv"), "needs uv")
    def test_uv(self):
        self.pseq_json("uv", "install", "app==1.0")
        self.pseq_json("uv", "uninstall", "app", "-y")
        self.assertEqual(self.installed(), {"lib": "1.0"})
        self.pseq_json("uv", "rollback")
        self.assertEqual(self.installed(), {"lib": "1.0", "app": "1.0"})
        self.pseq_json("uv", "rollback")
        self.assertEqual(self.installed(), {})


class ReplayTest(PseqTestCase):
    def test_export_and_replay(self):
        self.pseq_json("install", "lib", "one")
        self.pseq_json("install", "app==1.0")
        self.pseq_json("install", "app==2.0")
        self.pseq_json("uninstall", "one")
        self.pseq_json("export", "-o", "custom.json")
        self.pip("uninstall", "-y", "app", "lib")
        result = self.pseq_json("replay", "--from-export", "custom.json")
        self.assertEqual(result["steps"], [1, 2])
        self.assertEqual(self.installed(), {"lib": "1.0", "app": "2.0"}) # The version at the time of export

    def test_history(self):
        self.pseq_json("install", "lib")
        self.pseq_json("uninstall", "lib")
        self.assertEqual(self.pseq_json("replay")["steps"], [1])
        self.assertEqual(self.installed(), {"lib": "1.0"})

    def test_failures_exit_nonzero(self):
        write("custom.json", [{"sequence": 2, "packages": [{"package": "lib", "version": "9"}]}])
        write("bad.json", "{")
        self.pseq_json("replay", expect=1) # No history
        self.pseq_json("export", expect=1)
        self.pseq_json("replay", "--from-export", "missing.json", expect=1)
        self.pseq_json("replay", "--from-export", "bad.json", expect=1)
        self.pseq_json("replay", "--from-export", "custom.json", "--start", "9", expect=1)
        self.assertEqual(self.pseq_json("replay", "--from-export", "custom.json", expect=1)["failed_step"], 2)


class ResolvePythonTest(PseqTestCase):
    def test_uv_uses_the_project_environment(self):
        python = environment.venv_python(os.path.join(self.dir, ".venv"))
        os.makedirs(os.path.dirname(python))
        write(python, "")
        os.mkdir("sub")
        os.chdir("sub")
        self.assertEqual(environment.resolve_python("uv"), python)
        os.chdir(self.dir)
        with mock.patch.dict(os.environ, {"VIRTUAL_ENV": self.venv}):
            self.assertEqual(environment.resolve_python("uv"), self.python)

    def test_isolated_tool_installs_use_the_project_environment(self):
        os.mkdir("tool")
        write(os.path.join("tool", "uv-receipt.toml"), "")
        with mock.patch.object(sys, "prefix", os.path.abspath("tool")):
            with self.assertRaises(environment.PseqError):
                environment.resolve_python("pip")
            python = environment.venv_python(os.path.join(self.dir, ".venv"))
            os.makedirs(os.path.dirname(python))
            write(python, "")
            self.assertEqual(environment.resolve_python("pip"), python)

    def test_uv_never_falls_back_to_a_global_environment(self):
        with mock.patch.object(sys, "prefix", sys.base_prefix), self.assertRaises(environment.PseqError):
            environment.resolve_python("uv")


if __name__ == "__main__":
    unittest.main()
