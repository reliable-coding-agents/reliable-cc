"""Tests for the portable hook launchers declared in ``hooks/hooks.json``.

The hooks are Python scripts, but the hosts start them through a shell:
Claude Code runs ``command`` under ``sh``/Git Bash, and Codex runs
``commandWindows`` on Windows under the user's PowerShell or ``cmd``. A bare
``python3`` there resolves to the Microsoft Store placeholder, which exits
9009 and surfaced as a failed hook after every turn. These tests run the exact
``hooks.json`` command strings, the way each host launches them, against a
sealed ``PATH`` of fake interpreters so the discovery order is observable.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
HOOKS_JSON = ROOT / "hooks" / "hooks.json"
REAL_PYTHON = pathlib.Path(sys.executable).resolve()
PY_SHIM = (
    "import subprocess, sys\n"
    "arguments = sys.argv[1:]\n"
    "if not arguments or arguments[0] != '-3':\n"
    "    raise SystemExit(2)\n"
    "raise SystemExit(subprocess.call([sys.executable, *arguments[1:]]))\n"
)
IS_WINDOWS = os.name == "nt"
SH = shutil.which("sh")
POWERSHELL = shutil.which("powershell") if IS_WINDOWS else None
COMSPEC = os.environ.get("COMSPEC", "cmd.exe") if IS_WINDOWS else None
SYSTEM_ROOT = os.environ.get("SYSTEMROOT", r"C:\Windows")
CODEX_POWERSHELL_EPILOGUE = (
    "; if ($?) { exit 0 } if ($LASTEXITCODE) { exit $LASTEXITCODE } exit 1"
)
NON_ASCII_DIRECTORY = "작업 공간"
HOOK_TIMEOUT_SECONDS = 60
MISSING_INTERPRETER_TEXT = "Python 3.10"


def _hook_commands() -> dict[str, dict[str, str]]:
    """Map each hooks.json event to its command fields.

    Returns
    -------
    dict
        Maps an event name such as ``Stop`` to its ``command`` and
        ``commandWindows`` strings.

    Raises
    ------
    AssertionError
        If an event does not declare exactly one command hook.
    """
    events = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))["hooks"]
    commands = {}
    for event, groups in events.items():
        handlers = [hook for group in groups for hook in group["hooks"]]
        if len(handlers) != 1 or handlers[0].get("type") != "command":
            raise AssertionError(f"{event} must declare exactly one command hook")
        commands[event] = handlers[0]
    return commands


def _expand(command: str) -> str:
    """Substitute the plugin root the way both hosts do before launching.

    Parameters
    ----------
    command : str
        A ``hooks.json`` command string containing ``${CLAUDE_PLUGIN_ROOT}``.

    Returns
    -------
    str
        The command with the placeholder replaced textually.
    """
    if "${CLAUDE_PLUGIN_ROOT}" not in command:
        raise AssertionError("hook commands must locate scripts via the plugin root")
    return command.replace("${CLAUDE_PLUGIN_ROOT}", str(ROOT))


class FakeBin:
    """A directory of fake interpreters that log every invocation."""

    def __init__(self, directory: pathlib.Path) -> None:
        """Create the directory and the shared invocation log.

        Parameters
        ----------
        directory : pathlib.Path
            Empty directory that becomes the only interpreter source on PATH.
        """
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)
        self.log = directory / "calls.log"
        self.log.write_text("", encoding="utf-8")
        self.py_shim = directory / "py_shim.py"
        self.py_shim.write_text(PY_SHIM, encoding="utf-8")

    def _write(self, name: str, posix_body: str, windows_body: str) -> None:
        if not name:
            raise ValueError("a fake interpreter needs a name")
        posix = self.directory / name
        posix.write_text("#!/bin/sh\n" + posix_body, encoding="utf-8", newline="\n")
        posix.chmod(0o755)
        if IS_WINDOWS:
            script = self.directory / f"{name}.cmd"
            script.write_text("@echo off\r\n" + windows_body, encoding="utf-8", newline="")

    def _logged(self, name: str) -> tuple[str, str]:
        if not name:
            raise ValueError("a logged fake needs a name")
        return (
            f"printf '%s %s\\n' '{name}' \"$*\" >> '{self.log.as_posix()}'\n",
            f'echo {name} %* >> "{self.log}"\r\n',
        )

    def store_stub(self, name: str) -> None:
        """Mimic the Microsoft Store app-execution alias for ``name``.

        Parameters
        ----------
        name : str
            Command name such as ``python3``.
        """
        posix_log, windows_log = self._logged(name)
        message = "Python was not found; run without arguments to install from the Microsoft Store"
        self._write(
            name,
            f"{posix_log}echo '{message}' >&2\nexit 9009\n",
            f"{windows_log}echo {message} 1>&2\r\nexit /b 9009\r\n",
        )

    def old_python(self, name: str) -> None:
        """Install an interpreter that fails the 3.10 version probe.

        Parameters
        ----------
        name : str
            Command name such as ``python3``.
        """
        posix_log, windows_log = self._logged(name)
        self._write(name, f"{posix_log}exit 1\n", f"{windows_log}exit /b 1\r\n")

    def real_python(self, name: str) -> None:
        """Forward ``name`` to the interpreter running this test suite.

        Parameters
        ----------
        name : str
            Command name such as ``python3`` or ``python``.
        """
        posix_log, windows_log = self._logged(name)
        self._write(
            name,
            f"{posix_log}exec '{REAL_PYTHON.as_posix()}' \"$@\"\n",
            f'{windows_log}"{REAL_PYTHON}" %*\r\nexit /b %ERRORLEVEL%\r\n',
        )

    def py_launcher(self) -> None:
        """Install a ``py`` launcher that only accepts the ``-3`` selector."""
        posix_log, windows_log = self._logged("py")
        shim = self.py_shim
        self._write(
            "py",
            f"{posix_log}exec '{REAL_PYTHON.as_posix()}' '{shim.as_posix()}' \"$@\"\n",
            f'{windows_log}"{REAL_PYTHON}" "{shim}" %*\r\nexit /b %ERRORLEVEL%\r\n',
        )

    def uv(self, finds: bool) -> None:
        """Install a ``uv`` whose ``python find`` reports the real interpreter.

        Parameters
        ----------
        finds : bool
            Whether ``uv python find`` succeeds or reports no interpreter.
        """
        posix_log, windows_log = self._logged("uv")
        found = REAL_PYTHON if finds else None
        posix_result = f"echo '{found}'\nexit 0\n" if found else "exit 2\n"
        windows_result = f"echo {found}\r\nexit /b 0\r\n" if found else "exit /b 2\r\n"
        self._write(
            "uv",
            posix_log + 'if [ "$1 $2" != "python find" ]; then exit 3; fi\n' + posix_result,
            windows_log + 'if not "%1 %2"=="python find" exit /b 3\r\n' + windows_result,
        )

    def reset(self) -> None:
        """Forget earlier invocations so a subtest sees only its own calls."""
        self.log.write_text("", encoding="utf-8")

    def calls(self) -> list[str]:
        """Return the logged invocations in order.

        Returns
        -------
        list of str
            One ``name arguments`` line per fake interpreter call.
        """
        return self.log.read_text(encoding="utf-8").splitlines()

    def hook_runner(self) -> str | None:
        """Name the fake that executed a hook script, if any did.

        Returns
        -------
        str or None
            The fake's command name, or ``None`` when no fake ran a hook.
        """
        runners = [line.split(" ", 1)[0] for line in self.calls()
                   if "session_start.py" in line or "stop_quality_gate.py" in line]
        return runners[0] if runners else None


class LauncherCase(unittest.TestCase):
    """Shared fixtures: a sealed PATH and the host launch styles."""

    def setUp(self) -> None:
        """Create a temporary fake-interpreter directory."""
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.workspace = pathlib.Path(self._directory.name)
        self.fakes = FakeBin(self.workspace / "bin")

    mode: str | None = "auto"

    def _environment(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        paths = [str(self.fakes.directory)]
        if IS_WINDOWS:
            paths += [str(pathlib.Path(SYSTEM_ROOT) / "System32"),
                      str(pathlib.Path(SYSTEM_ROOT) / "System32" / "WindowsPowerShell" / "v1.0")]
        keep = {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "HOME",
                "USERPROFILE", "LANG", "LC_ALL"}
        environment = {key: value for key, value in os.environ.items() if key.upper() in keep}
        environment["PATH"] = os.pathsep.join(paths)
        environment["CLAUDE_PLUGIN_ROOT"] = str(ROOT)
        if self.mode is not None:
            environment["RELIABLE_CC_MODE"] = self.mode
        environment.update(extra or {})
        return environment

    def _launch(
        self,
        style: str,
        event: str,
        payload: bytes,
        extra: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        hook = _hook_commands()[event]
        if style == "sh":
            # The sealed PATH must not expose a system bin directory (it would
            # also expose a real python3), so name the shell by absolute path.
            command = _expand(hook["command"])
            self.assertTrue(command.startswith("sh "), command)
            command = f'"{pathlib.Path(str(SH)).as_posix()}" {command[3:]}'
            arguments: list[str] | str = [str(SH), "-c", command]
        elif style == "codex-powershell":
            command = _expand(hook["commandWindows"]) + CODEX_POWERSHELL_EPILOGUE
            arguments = [str(POWERSHELL), "-NoProfile", "-Command", command]
        elif style == "codex-cmd":
            arguments = f'"{COMSPEC}" /c "{_expand(hook["commandWindows"])}"'
        else:
            raise ValueError(f"unknown launch style {style!r}")
        return subprocess.run(
            arguments,
            input=payload,
            capture_output=True,
            cwd=self.workspace,
            env=self._environment(extra),
            timeout=HOOK_TIMEOUT_SECONDS,
            check=False,
        )

    def _styles(self) -> tuple[str, ...]:
        styles = ("sh",) if SH else ()
        if POWERSHELL:
            styles += ("codex-powershell", "codex-cmd")
        if not styles:
            self.skipTest("no host shell available to run the hook commands")
        return styles

    def _session_context(self, result: subprocess.CompletedProcess[bytes]) -> str:
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        payload = json.loads(result.stdout.decode("utf-8"))
        return payload["hookSpecificOutput"]["additionalContext"]


class HooksJsonContractTests(unittest.TestCase):
    """The declared commands must never depend on a bare interpreter name."""

    def test_every_hook_runs_through_both_launchers(self) -> None:
        commands = _hook_commands()
        self.assertEqual(set(commands), {"SessionStart", "Stop"})
        expected = {"SessionStart": "session_start", "Stop": "stop_quality_gate"}
        for event, name in expected.items():
            hook = commands[event]
            self.assertEqual(
                hook["command"],
                f'sh "${{CLAUDE_PLUGIN_ROOT}}/hooks/run-hook.sh" {name}',
            )
            self.assertEqual(
                hook["commandWindows"],
                "powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass "
                f'-File "${{CLAUDE_PLUGIN_ROOT}}/hooks/run-hook.ps1" {name}',
            )
            self.assertTrue((ROOT / "hooks" / f"{name}.py").is_file())

    def test_no_hook_command_names_an_interpreter_directly(self) -> None:
        text = HOOKS_JSON.read_text(encoding="utf-8")
        self.assertNotIn("python3", text)
        self.assertNotIn("python ", text)

    def test_shell_launcher_keeps_unix_line_endings(self) -> None:
        attributes = (ROOT / ".gitattributes").read_text(encoding="utf-8")
        self.assertIn("*.sh text eol=lf", attributes)
        self.assertNotIn(b"\r", (ROOT / "hooks" / "run-hook.sh").read_bytes())

    def test_launchers_know_exactly_the_shipped_hooks(self) -> None:
        shell = (ROOT / "hooks" / "run-hook.sh").read_text(encoding="utf-8")
        powershell = (ROOT / "hooks" / "run-hook.ps1").read_text(encoding="utf-8")
        self.assertIn("session_start|stop_quality_gate)", shell)
        self.assertIn("'session_start', 'stop_quality_gate'", powershell)


class ManualModeTests(LauncherCase):
    """Only explicit opt-in may start the automatic checks."""

    def test_manual_mode_skips_even_interpreter_discovery(self) -> None:
        """Check both registered events with a missing or non-auto mode."""
        self.fakes.store_stub("python3")
        for style in self._styles():
            for event in ("SessionStart", "Stop"):
                self._check_manual_event(style, event)

    def _check_manual_event(self, style: str, event: str) -> None:
        for mode in (None, "manual", "invalid"):
            with self.subTest(style=style, event=event, mode=mode):
                self.mode = mode
                result = self._launch(style, event, b"{}")
                self.assertEqual(result.returncode, 0)
                self.assertEqual((result.stdout, result.stderr), (b"", b""))
                self.assertEqual(self.fakes.calls(), [])

    def test_skills_require_explicit_invocation(self) -> None:
        """Check both host policies for each packaged skill."""
        skills = list((ROOT / "skills").glob("*/SKILL.md"))
        self.assertTrue(skills)
        for skill in skills:
            with self.subTest(skill=skill.parent.name):
                header = skill.read_text(encoding="utf-8").split("---", 2)[1]
                self.assertIn("disable-model-invocation: true", header.splitlines())
                metadata = skill.parent / "agents" / "openai.yaml"
                self.assertIn("policy:\n  allow_implicit_invocation: false",
                              metadata.read_text(encoding="utf-8"))


class InterpreterDiscoveryTests(LauncherCase):
    """Each host launch style must find a working Python the same way."""

    def test_store_stubs_are_skipped_in_favor_of_uv(self) -> None:
        self.fakes.store_stub("python3")
        self.fakes.store_stub("python")
        self.fakes.uv(finds=True)
        for style in self._styles():
            with self.subTest(style=style):
                result = self._launch(style, "SessionStart", b"{}")
                self.assertIn("RELIABLE_CC_POLICY", self._session_context(result))
                self.assertNotIn(b"Microsoft Store", result.stdout)

    def test_python3_is_used_when_it_works(self) -> None:
        self.fakes.real_python("python3")
        self.fakes.real_python("python")
        for style in self._styles():
            with self.subTest(style=style):
                self.fakes.reset()
                self._session_context(self._launch(style, "SessionStart", b"{}"))
                self.assertEqual(self.fakes.hook_runner(), "python3")

    def test_an_interpreter_older_than_3_10_is_skipped(self) -> None:
        self.fakes.old_python("python3")
        self.fakes.real_python("python")
        for style in self._styles():
            with self.subTest(style=style):
                self.fakes.reset()
                self._session_context(self._launch(style, "SessionStart", b"{}"))
                self.assertEqual(self.fakes.hook_runner(), "python")
                self.assertTrue(any(line.startswith("python3 ") for line in self.fakes.calls()))

    def test_the_py_launcher_is_tried_with_the_python_3_selector(self) -> None:
        self.fakes.store_stub("python3")
        self.fakes.store_stub("python")
        self.fakes.py_launcher()
        for style in self._styles():
            with self.subTest(style=style):
                self.fakes.reset()
                self._session_context(self._launch(style, "SessionStart", b"{}"))
                self.assertEqual(self.fakes.hook_runner(), "py")
                runner_line = next(line for line in self.fakes.calls()
                                   if "session_start.py" in line)
                self.assertTrue(runner_line.startswith("py -3 "), runner_line)

    def test_explicit_interpreter_override_wins(self) -> None:
        self.fakes.real_python("python3")
        override = {"RELIABLE_CC_INTERPRETER": str(REAL_PYTHON)}
        for style in self._styles():
            with self.subTest(style=style):
                self.fakes.reset()
                self._session_context(self._launch(style, "SessionStart", b"{}", override))
                self.assertIsNone(self.fakes.hook_runner())

    def test_a_broken_override_falls_back_to_discovery(self) -> None:
        self.fakes.real_python("python3")
        missing = str(self.workspace / "no-such-python")
        override = {"RELIABLE_CC_INTERPRETER": missing}
        for style in self._styles():
            with self.subTest(style=style):
                self.fakes.reset()
                self._session_context(self._launch(style, "SessionStart", b"{}", override))
                self.assertEqual(self.fakes.hook_runner(), "python3")


class MissingInterpreterTests(LauncherCase):
    """Without any Python the hooks must stay quiet instead of failing."""

    def _assert_fails_open(self) -> None:
        for style in self._styles():
            with self.subTest(style=style, event="SessionStart"):
                started = self._launch(style, "SessionStart", b"{}")
                self.assertEqual(started.returncode, 0, started.stderr)
                message = json.loads(started.stdout.decode("utf-8"))["systemMessage"]
                self.assertIn(MISSING_INTERPRETER_TEXT, message)
                self.assertIn("RELIABLE_CC_INTERPRETER", message)
            with self.subTest(style=style, event="Stop"):
                stopped = self._launch(style, "Stop", b'{"stop_hook_active": false}')
                self.assertEqual(stopped.returncode, 0, stopped.stderr)
                self.assertEqual(stopped.stdout.strip(), b"")

    def test_only_store_stubs_fail_open(self) -> None:
        self.fakes.store_stub("python3")
        self.fakes.store_stub("python")
        self._assert_fails_open()

    def test_uv_without_a_managed_python_fails_open(self) -> None:
        self.fakes.store_stub("python3")
        self.fakes.uv(finds=False)
        self._assert_fails_open()

    def test_empty_path_fails_open(self) -> None:
        self._assert_fails_open()


class StreamFidelityTests(LauncherCase):
    """The launcher must pass the host payload and the decision through intact."""

    def test_stop_payload_and_decision_round_trip_non_ascii_paths(self) -> None:
        self.fakes.real_python("python3")
        repository = self.workspace / NON_ASCII_DIRECTORY
        repository.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repository, check=True)
        (repository / "모듈.c").write_text(
            "int f(int n) {\n    if (n <= 0) { goto done; }\n    return n;\n"
            "done:\n    return 0;\n}\n",
            encoding="utf-8",
        )
        payload = json.dumps(
            {"cwd": str(repository), "stop_hook_active": False}, ensure_ascii=False
        ).encode("utf-8")
        git = shutil.which("git")
        self.assertIsNotNone(git)
        extra = {"PATH": os.pathsep.join([str(self.fakes.directory),
                                          str(pathlib.Path(str(git)).parent),
                                          self._environment()["PATH"]])}
        for style in self._styles():
            with self.subTest(style=style):
                result = self._launch(style, "Stop", payload, extra)
                self.assertEqual(result.returncode, 0, result.stderr)
                decision = json.loads(result.stdout.decode("utf-8"))
                self.assertEqual(decision["decision"], "block")
                self.assertIn("POT01", decision["reason"])
                self.assertIn("모듈.c", decision["reason"])

    def test_a_failing_hook_exit_code_is_not_masked(self) -> None:
        failing = self.fakes.directory / "failing"
        self.fakes._write(
            "failing",
            'case "$1" in -c) exec \'' + REAL_PYTHON.as_posix() + '\' "$@";; esac\nexit 7\n',
            'if "%1"=="-c" (\r\n"' + str(REAL_PYTHON) + '" %*\r\nexit /b %ERRORLEVEL%\r\n)\r\n'
            "exit /b 7\r\n",
        )
        target = f"{failing}.cmd" if IS_WINDOWS else str(failing)
        for style in self._styles():
            with self.subTest(style=style):
                interpreter = str(failing) if style == "sh" else target
                result = self._launch(style, "SessionStart", b"{}",
                                      {"RELIABLE_CC_INTERPRETER": interpreter})
                self.assertEqual(result.returncode, 7, result.stderr)

    def test_unknown_hook_names_are_rejected_without_running_python(self) -> None:
        self.fakes.real_python("python3")
        launchers = []
        if SH:
            launchers.append([str(SH), str(ROOT / "hooks" / "run-hook.sh"), "../evil"])
        if POWERSHELL:
            launchers.append([str(POWERSHELL), "-NoProfile", "-ExecutionPolicy", "Bypass",
                              "-File", str(ROOT / "hooks" / "run-hook.ps1"), "../evil"])
        if not launchers:
            self.skipTest("no host shell available")
        for arguments in launchers:
            with self.subTest(launcher=arguments[0]):
                result = subprocess.run(arguments, input=b"{}", capture_output=True,
                                        env=self._environment(),
                                        timeout=HOOK_TIMEOUT_SECONDS, check=False)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stdout.strip(), b"")
                self.assertIn(b"unknown hook", result.stderr)
                self.assertEqual(self.fakes.calls(), [])


if __name__ == "__main__":
    unittest.main()
