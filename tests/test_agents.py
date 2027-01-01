"""Tests of the Claude Code and Codex integration."""
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from helpers import PseqTestCase, write
from pip_sequencer.agents import _shell_command, find_package_commands, split_commands
from pip_sequencer.environment import venv_python


class ParsingTest(unittest.TestCase):
    def test_split_commands(self):
        for text, expected in {
            "a 'b c' \"d \\\"e\\\"\" f\\ g": [["a", "b c", 'd "e"', "f g"]],
            "a && b; c | d\ne": [["a"], ["b"], ["c"], ["d"], ["e"]],
            "a 2>&1 b > log.txt c": [["a", "b", "c"]],
            "a \\\n b": [["a", "b"]],
            "a &>out": [["a"]],
            "it's broken": [["it" + "s", "broken"]],
        }.items():
            with self.subTest(text=text):
                actual = split_commands(text)
                self.assertEqual([[w.replace("'", "") for w in c] for c in actual], expected)
        self.assertEqual(split_commands(r"& C:\x\pip.exe install a", powershell=True), [[r"C:\x\pip.exe", "install", "a"]])

    def test_find_package_commands(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = os.path.realpath(tmp.name)
        python = venv_python(os.path.join(cwd, ".venv"))
        bin_dir = "Scripts" if os.name == "nt" else "bin"
        with mock.patch.dict(os.environ):
            os.environ.pop("VIRTUAL_ENV", None)
            for text, requested in {
                f".venv/{bin_dir}/pip install one two": ["one", "two"],
                f".venv/{bin_dir}/python -m pip install -q one 2>&1 | tail -3": ["one"],
                f"source .venv/{bin_dir}/activate && pip install one > log.txt": ["one"],
                f"cd sub; ../.venv/{bin_dir}/pip3 install one": ["one"],
                "uv pip install --python .venv/" + ("Scripts/python.exe" if os.name == "nt" else "bin/python") + " one": ["one"],
                "uv add 'one>=1'": ["one"],
                "TOKEN=secret uv sync": [],
            }.items():
                with self.subTest(text=text):
                    (command,) = find_package_commands(text, cwd)
                    self.assertEqual(command["python"], python)
                    self.assertEqual(command["requested"], requested)
                    self.assertNotIn("secret", str(command))
            for text in ("echo pip install one", "git commit -m 'pip install one'", "pip list", "pip install --dry-run one",
                         "uv run pytest", "uv pip list", "uv python install 3.12", "uv tool install one", "python -m pytest"):
                with self.subTest(text=text):
                    self.assertEqual(find_package_commands(text, cwd), [])


class AgentTestCase(PseqTestCase):
    def hook(self, name, agent="claude", cwd=None, **event):
        """Calls the hook like an agent does, and returns what it tells the agent."""
        event.update(hook_event_name=name, cwd=cwd or self.dir)
        stdin = mock.Mock(buffer=io.BytesIO(json.dumps(event).encode("utf-8")))
        with mock.patch("sys.stdin", stdin):
            output = self.pseq("hook", agent)
        log = os.path.join(".pseq", "hook-errors.log")
        if os.path.exists(log):
            with open(log, encoding="utf-8") as f:
                self.fail(f.read())
        return output


class ClaudeHookTest(AgentTestCase):
    def agent_runs(self, args, suffix=""):
        """Simulates Claude Code running pip, piped through suffix."""
        call = {"tool_name": "Bash", "tool_use_id": "toolu_1",
                "tool_input": {"command": f'"{self.python}" -m pip {args}{suffix}'.replace("\\", "/")}}
        self.assertEqual(self.hook("PreToolUse", **call), "")
        result = subprocess.run([self.python, "-m", "pip", *args.split()], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        output = result.stdout.decode("utf-8", "replace")
        if result.returncode and not suffix:
            self.assertEqual(self.hook("PostToolUseFailure", error=f"Exit code 1\n{output}", **call), "")
        else:
            self.assertEqual(self.hook("PostToolUse", tool_response={"stdout": output, "stderr": ""}, **call), "")

    def test_records_and_undoes_agent_changes(self):
        self.agent_runs("install app==1.0")
        self.agent_runs("install app==1.0") # Changes nothing
        self.agent_runs("uninstall -y app")
        install, uninstall = self.history()
        self.assertEqual((install["action"], install["source"]), ("install", "claude-code"))
        self.assertEqual(install["installed"], [{"package": "app", "version": "1.0"}])
        self.assertEqual(install["changes"]["added"], {"app": "1.0", "lib": "1.0"})
        self.assertEqual((uninstall["action"], uninstall["uninstalled_requested"]), ("uninstall", ["app"]))
        self.assertEqual([f for f in os.listdir(".pseq") if f.startswith("pending")], [])

        self.pseq_json("rollback")
        self.assertEqual(self.installed(), {"app": "1.0", "lib": "1.0"})
        self.pseq_json("rollback")
        self.assertEqual(self.installed(), {})

    def test_failures_are_reported_to_the_next_session(self):
        self.assertNotIn("failed", self.hook("SessionStart", source="startup"))
        self.agent_runs("install missing")
        self.agent_runs("install absent", suffix=" | tail -5") # The pipe hides the exit code
        self.assertEqual([e["action"] for e in self.history()], ["install_failed"] * 2)
        context = self.hook("SessionStart", source="startup")
        self.assertIn("- missing: ", context)
        self.assertIn("- absent: ", context)

    def test_unrelated_failure_is_not_recorded(self):
        self.pip("install", "lib")
        call = {"tool_name": "Bash", "tool_use_id": "t", "tool_input": {
            "command": f'"{self.python}" -m pip install lib && pytest'.replace("\\", "/")}}
        self.hook("PreToolUse", **call)
        self.hook("PostToolUseFailure", error="Exit code 1\n1 failed", **call)
        self.assertFalse(os.path.exists(".pip_sequence.json"))

    def test_environment_created_by_the_command(self):
        call = {"tool_name": "Bash", "tool_use_id": "t", "tool_input": {"command": "uv sync"}}
        self.hook("PreToolUse", **call)
        shutil.copytree(self.venv, ".venv", symlinks=True)
        self.hook("PostToolUse", tool_response={"stdout": ""}, **call)
        self.assertEqual(self.history()[0]["action"], "install")

    def test_ignores_other_commands_and_bad_input(self):
        self.hook("PreToolUse", tool_name="Bash", tool_use_id="t", tool_input={"command": "ls"})
        self.assertEqual(os.listdir("."), [])
        with mock.patch("sys.stdin", mock.Mock(buffer=io.BytesIO(b"nonsense"))):
            self.pseq("hook", "claude")


class CodexHookTest(AgentTestCase):
    def setUp(self):
        super().setUp()
        self.pseq("init", "codex")
        os.mkdir("sub")
        # Left over if Codex was started by Claude Code
        env = mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": os.path.join(self.dir, "sub")})
        env.start()
        self.addCleanup(env.stop)

    def codex_runs(self, args):
        """Simulates Codex running pip in a session that was started in a subdirectory."""
        # On Windows, Codex uses PowerShell, even though it says Bash
        command = f"& '{self.python}' -m pip {args}" if os.name == "nt" else f"'{self.python}' -m pip {args}"
        call = {"cwd": os.path.join(self.dir, "sub"), "tool_name": "Bash", "tool_use_id": "exec-1", "tool_input": {"command": command}}
        self.assertEqual(self.hook("PreToolUse", "codex", **call), "")
        output = self.pip(*args.split(), check=False)
        # There is no exit code, and no separate event for failures
        self.assertEqual(self.hook("PostToolUse", "codex", tool_response=output, **call), "")

    def test_records_undoes_and_reports(self):
        self.codex_runs("install app==1.0")
        self.codex_runs("install missing")
        install, failure = self.history()
        self.assertEqual((install["action"], install["source"]), ("install", "codex"))
        self.assertEqual(install["changes"]["added"], {"app": "1.0", "lib": "1.0"})
        self.assertEqual((failure["action"], failure["requested"]), ("install_failed", ["missing"]))
        context = self.hook("SessionStart", "codex", cwd=os.path.join(self.dir, "sub"), source="startup")
        self.assertIn("rollback", context)
        self.assertIn("- missing: ", context)
        self.assertEqual(os.listdir("sub"), [])
        self.pseq_json("rollback")
        self.assertEqual(self.installed(), {})


class CodexInitTest(PseqTestCase):
    def read(self):
        with open(os.path.join(".codex", "hooks.json"), encoding="utf-8") as f:
            return json.load(f)

    def test_keeps_other_hooks(self):
        other = {"description": "x", "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "mine"}]}]}}
        os.mkdir(".codex")
        write(".codex/hooks.json", other)
        self.assertIn("/hooks", self.pseq("init", "codex"))
        hooks = self.read()
        self.assertEqual(hooks["description"], "x")
        self.assertEqual({event: len(groups) for event, groups in hooks["hooks"].items()},
                         {"SessionStart": 1, "PreToolUse": 2, "PostToolUse": 1})
        self.pseq("init", "codex") # Again
        self.assertEqual(self.read(), hooks)
        self.pseq("init", "codex", "--shared") # Replaces them, because the file is the same
        self.assertEqual(self.read()["hooks"]["PostToolUse"][0]["hooks"][0]["command"], "pseq hook codex")
        self.pseq("init", "codex", "--remove")
        self.assertEqual(self.read(), other)

    def test_command_works_in_the_shell(self):
        name = "it's here"
        os.mkdir(name)
        write(os.path.join(name, "run.cmd" if os.name == "nt" else "run"), "echo %1 %2" if os.name == "nt" else "#!/bin/sh\necho $1 $2\n")
        path = os.path.join(self.dir, name, "run.cmd" if os.name == "nt" else "run")
        os.chmod(path, 0o755)
        shell = ["powershell", "-NoProfile", "-Command"] if os.name == "nt" else ["sh", "-c"]
        output = subprocess.check_output(shell + [_shell_command([path, "hook", "codex"])]).decode()
        self.assertEqual(output.strip().splitlines()[-1], "hook codex")


class ClaudeInitTest(PseqTestCase):
    def read(self, name="settings.local.json"):
        with open(os.path.join(".claude", name), encoding="utf-8") as f:
            return json.load(f)

    def test_keeps_other_settings(self):
        other = {"model": "x", "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "mine"}]}]}}
        os.mkdir(".claude")
        write(".claude/settings.local.json", other)
        self.pseq("init", "claude")
        settings = self.read()
        self.assertEqual(settings["model"], "x")
        self.assertEqual(len(settings["hooks"]["PreToolUse"]), 2)
        self.assertEqual(set(settings["hooks"]), {"SessionStart", "PreToolUse", "PostToolUse", "PostToolUseFailure"})
        self.pseq("init", "claude") # Again
        self.assertEqual(self.read(), settings)
        self.pseq("init", "claude", "--remove")
        self.assertEqual(self.read(), other)

    def test_shared_settings_work_on_other_machines(self):
        self.pseq("init", "claude", "--shared")
        hook = self.read("settings.json")["hooks"]["PreToolUse"][0]["hooks"][0]
        self.assertEqual((hook["command"], hook["args"]), ("pseq", ["hook", "claude"]))

    def test_invalid_settings_are_kept(self):
        os.mkdir(".claude")
        write(".claude/settings.local.json", "{oops")
        self.pseq("init", "claude", expect=1)
        with open(".claude/settings.local.json", encoding="utf-8") as f:
            self.assertEqual(f.read(), "{oops")


if __name__ == "__main__":
    unittest.main()
