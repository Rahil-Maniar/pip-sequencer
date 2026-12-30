"""Tests of the commands. Run all tests with: python -m unittest discover tests"""
import os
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
